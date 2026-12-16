"""Receipt Ledger: tamper-evident proof of what really happened in a run (docs/architecture/VERIFICATION_CHAIN.md).

A receipt is written by the system around every tool call, never by an agent. Receipts are hash-chained:
hash = sha256(prev_hash + canonical JSON of the receipt body). There is no update or delete; editing a stored
receipt breaks the chain, which verify() reports and the Inspector General refuses.

Protection level, stated exactly (review 581-H2, docs/architecture/RECEIPTS_STORAGE.md "Integrity"):
- Every durable record (run journals, the system ledger, the operations journal) carries
  mac = HMAC-SHA256(key, run_id | hash), and every sealed segment's seal carries a mac. The key comes from the key
  authority (app/key_authority.integrity, HKDF info `agos-receipts-hmac-v1`; Vault/OpenBao Transit in external mode)
  and is never stored with the receipts. Without a key there is no durable receipt (fail closed). So an edited,
  forged, re-chained or copied-to-another-run record, and a forged seal, are refused unless the attacker holds the key.
- Each journal has a keyed head record (<path>.head.json: count and last hash). Truncating records off the end,
  deleting the journal or rolling back journal and head together to an older pair is detected only when the external
  anchor (app/anchor.py, AGOS_ANCHOR=vault-kv) is on; it is OFF by default, and then a coordinated rollback of both
  files to an older valid state is NOT detected (truncation of the journal alone is).
- This is an integrity MAC, not a signature: anyone holding the key can produce valid records. There is no
  asymmetric signing and no third-party verifiable authenticity.

The ledger is stored inside the run's data (runs.data.receipts), so it survives restarts and a resumed run
continues the same chain.
"""
from __future__ import annotations

import contextvars
import hashlib
import json
import time
from types import MappingProxyType

GENESIS = "0" * 64
EXCERPT = {"fetch_url": 6000, "read_file": 6000, "run_python": 4000, "run_shell": 4000}
DEFAULT_EXCERPT = 2000
INPUT_EXCERPT = 4000

LEDGER: contextvars.ContextVar["Ledger | None"] = contextvars.ContextVar("agos_ledger", default=None)
TASK: contextvars.ContextVar[str | None] = contextvars.ContextVar("agos_task", default=None)
AGENT: contextvars.ContextVar[str | None] = contextvars.ContextVar("agos_agent", default=None)

_BODY = ("seq", "run_id", "task", "agent", "kind", "tool", "ok", "input_sha256", "output_sha256",
         "input", "output", "facts", "at", "prev")


def _sha(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8", "replace")).hexdigest()


def _canon(x) -> str:
    return json.dumps(x, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def _mask(text: str) -> str:
    from .sensitive import mask
    from .vault import redact
    try:
        text = redact(text)  # exact values the vault handled, then patterns (keys, passwords, codes)
        return mask(text)
    except Exception:  # noqa: BLE001  redaction must never lose the receipt itself
        return text


def _text(x) -> str:
    return x if isinstance(x, str) else _canon(x)


def _rec_msg(run_id, h: str) -> bytes:
    """What a receipt's mac signs: the run it belongs to and its chained hash (which covers every body field)."""
    return f"agos-receipt|{run_id}|{h}".encode()


def digest(rec: dict) -> str:
    return _sha(rec.get("prev", "") + _canon({k: rec.get(k) for k in _BODY}))


class LedgerBroken(Exception):
    pass


class ReceiptNotPersisted(Exception):
    """A receipt could not be written durably. The call it describes must not be reported as a success."""


class ReceiptUnanchored(ReceiptNotPersisted):
    """The receipt IS on disk and its head record names it, but the anchor refused that head (conflict, rollback,
    denied): it is kept, not cut back (581-H4), and it is not proof, so the call is still not a success. Messages
    must not say it was not saved (review of 581, non-blocking note)."""


class ReceiptUnavailable(Exception):
    """No ledger can take the receipt of this call (a run without its ledger, an unwritable system ledger): the call
    does not run (fail closed)."""


def build(seq: int, run_id: str, prev: str, kind: str, tool: str | None, ok: bool, input=None, output=None,
          facts: dict | None = None, task: str | None = None, agent: str | None = None, *,
          excerpt: bool = True) -> dict:
    """One receipt body with its hash. excerpt=False keeps the hashes of the full input/output but stores no excerpt
    (the central tool-call receipts: the agent-facing `tool` receipt already carries the masked excerpts)."""
    i_text, o_text = _text(input if input is not None else ""), _text(output if output is not None else "")
    limit = EXCERPT.get(tool or "", DEFAULT_EXCERPT)
    rec = {"seq": seq, "run_id": run_id,
           "task": task if task is not None else TASK.get(), "agent": agent if agent is not None else AGENT.get(),
           "kind": kind, "tool": tool, "ok": bool(ok),
           "input_sha256": _sha(i_text), "output_sha256": _sha(o_text),
           "input": _mask(i_text[:INPUT_EXCERPT]) if excerpt else "",
           "output": _mask(o_text[:limit]) if excerpt else "",
           "facts": json.loads(_canon(facts or {})), "at": round(time.time(), 3), "prev": prev}
    rec["hash"] = digest(rec)
    rec["id"] = f"R{rec['seq']:04d}-{rec['hash'][:8]}"
    return rec


class Ledger:
    """Append-only. add() returns a read-only view; export() returns plain copies for storage."""

    def __init__(self, run_id: str, stored: list | None = None, *, mac_key=None, sink=None):
        """mac_key: None (unkeyed run ledger), raw key bytes (local HMAC), or a signer object with
        mac(msg) -> str and verify(msg, tag) -> bool (app/key_authority.py: the external integrity authority)."""
        self.run_id = run_id
        if isinstance(mac_key, (bytes, bytearray)):
            from .key_authority import LocalIntegrity  # noqa: PLC0415
            mac_key = LocalIntegrity(bytes(mac_key))
        self._mac_key = mac_key
        self._sink = sink  # None: kept in memory and stored with the run (runs.data.receipts); else sink(rec) persists
        self.durable = sink is not None  # every receipt reaches the durable store before it is part of the ledger
        self.journal = None  # the RunJournal behind the sink (run_ledger)
        self._items: list[dict] = []
        for rec in stored or []:
            self._items.append(dict(rec))
        ok, at = self.verify()
        if not ok:
            raise LedgerBroken(f"receipt chain broken at seq {at}")

    def __len__(self) -> int:
        return len(self._items)

    @property
    def head(self) -> str:
        return self._items[-1]["hash"] if self._items else GENESIS

    def add(self, kind: str, tool: str | None, ok: bool, input=None, output=None, facts: dict | None = None,
            task: str | None = None, agent: str | None = None, *, excerpt: bool = True) -> MappingProxyType:
        """Append one receipt. With a `sink` (a durable writer), the receipt is part of the ledger only after the sink
        accepted it: a sink failure raises ReceiptNotPersisted and nothing is appended (no receipt, no claim)."""
        rec = build(len(self._items) + 1, self.run_id, self.head, kind, tool, ok, input, output, facts, task, agent,
                    excerpt=excerpt)
        if self._mac_key:
            rec["mac"] = self._mac(rec["hash"])
        if self._sink is not None:
            try:
                self._sink(dict(rec))
            except Exception as e:  # noqa: BLE001  any failure to persist: the receipt does not exist
                raise ReceiptNotPersisted(f"{type(e).__name__}: {e}"[:200]) from e
        self._items.append(rec)
        return MappingProxyType(dict(rec))

    def verify(self) -> tuple[bool, int | None]:
        """(True, None) when every receipt hashes to its stored hash and links to the previous one."""
        prev = GENESIS
        for k, rec in enumerate(self._items, 1):
            if rec.get("seq") != k or rec.get("prev") != prev or digest(rec) != rec.get("hash"):
                return False, k
            if self._mac_key and not self._mac_key.verify(_rec_msg(rec.get("run_id", self.run_id), rec["hash"]),
                                                          str(rec.get("mac") or "")):
                return False, k  # the chain was rebuilt (or a receipt added) without the key
            prev = rec["hash"]
        return True, None

    def _msg(self, h: str) -> bytes:
        return _rec_msg(self.run_id, h)

    def _mac(self, h: str) -> str:
        return self._mac_key.mac(self._msg(h))

    @property
    def keyed(self) -> bool:
        return bool(self._mac_key)

    def all(self) -> list[MappingProxyType]:
        return [MappingProxyType(dict(r)) for r in self._items]

    def for_task(self, task: str | None) -> list[MappingProxyType]:
        return [MappingProxyType(dict(r)) for r in self._items if r.get("task") == task]

    def export(self) -> list[dict]:
        return [json.loads(_canon(r)) for r in self._items]

    def summary(self) -> dict:
        ok, at = self.verify()
        tools: dict = {}
        for r in self._items:
            key = r.get("tool") or r.get("kind")
            tools[key] = tools.get(key, 0) + 1
        return {"count": len(self._items), "chain_ok": ok, "broken_at": at, "head": self.head[:16],
                "keyed": self.keyed,
                "failed": sum(1 for r in self._items if not r.get("ok")), "by_tool": tools}


def current() -> Ledger | None:
    return LEDGER.get()


def record(kind: str, tool: str | None, ok: bool, input=None, output=None, facts: dict | None = None):
    """The agent loop's evidence receipt (kind `tool`/`gate_refused`, with the post-tool facts the verification chain
    reads), appended to the run's ledger when one is active. It is NOT the proof that a tool ran: that is the central
    `tool_call` receipt tool_contract.run writes for every call (write_call), fail-closed. No ledger here: None."""
    led = LEDGER.get()
    return led.add(kind, tool, ok, input, output, facts) if led is not None else None


# ------------------------------------------------------------------ central tool-call receipts (F2)
# Every call that enters tool_contract.run (builtin, mcp:, gen:; agent, research manager, owner action, approved
# call) gets its receipts here, written by the system, never by an agent:
#   kind "tool_call", facts.phase "start": the intent, written BEFORE a tool that may have an effect runs
#                                          (non-idempotent contract); no start receipt, no execution.
#   kind "tool_call", facts.phase "end":   the outcome, one of OUTCOMES, for every call (refusals included).
# A start without an end (crash, kill -9 mid-call) is in doubt: unfinished() lists it, and nothing re-runs it
# automatically (guarded effects are additionally held by the effects ledger, app/effects.py).
# Inside a run the receipts go to the run's ledger (LEDGER). Outside a run (no run id: ad-hoc and quality calls) and
# for the registry's out-of-run entries (SCOPE set: an owner-approved call, an owner action) they go to the durable
# system ledger (receipts_system.jsonl, hash-chained, fsync'd). A run id with no ledger is refused (fail closed).
OUTCOMES = ("success", "failure", "denial", "timeout", "approval_pending", "in_doubt")
CALL_KIND = "tool_call"
RECEIPT_VERSION = 1
SCOPE: contextvars.ContextVar[str] = contextvars.ContextVar("agos_receipt_scope", default="")
SYSTEM_RUN_ID = "system"
SYSTEM_FILE = "receipts_system.jsonl"
STATE: dict = {"written": 0, "not_persisted": 0, "refused_no_ledger": 0, "last_error": ""}
_SYS_LOCK = __import__("threading").Lock()
_SYS_MEM: list[Ledger] = []  # the test suite's ephemeral system ledger only (tool_contract.ephemeral_log_allowed)


def system_path() -> str:
    import os  # noqa: PLC0415
    from . import tool_registry  # noqa: PLC0415
    return os.path.join(tool_registry._dir(), SYSTEM_FILE)


def _parse_lines(path: str, seq0: int = 1) -> tuple[list[dict], bytes]:
    """The receipts of one JSONL file and its raw bytes. A line that is not a JSON object raises LedgerBroken."""
    with open(path, "rb") as f:
        raw = f.read()
    items: list[dict] = []
    for line in raw.split(b"\n"):
        if not line.strip():
            continue
        try:
            rec = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as e:
            raise LedgerBroken(f"receipt chain broken at seq {seq0 + len(items)}") from e
        if not isinstance(rec, dict):
            raise LedgerBroken(f"receipt chain broken at seq {seq0 + len(items)}")
        items.append(rec)
    return items, raw


def _check_links(items: list[dict], prev: str, seq0: int, signer=None, cache: str = "") -> None:
    """Every receipt links to the one before (prev hash), has the next seq and hashes to its stored hash; else
    LedgerBroken at the first receipt that does not. The same rule as Ledger.verify, from any anchor.
    With `signer` (every durable ledger, review 581-H2) every receipt must also carry a valid mac from the integrity
    authority: a chain rebuilt with recomputed sha256 hashes but without the key does not verify. `cache` (a path):
    the mac of a receipt this process already verified is not asked again while the receipt at that seq still has
    the same hash; the hash chain, checked in full every time, fixes every receipt before it (sha256)."""
    hit = _MAC_OK.get(cache) if cache else None
    for k, rec in enumerate(items):
        seq = seq0 + k
        if rec.get("seq") != seq or rec.get("prev") != prev or digest(rec) != rec.get("hash"):
            raise LedgerBroken(f"receipt chain broken at seq {seq}")
        prev = rec["hash"]
    if signer is None:
        return
    start = 0
    if hit:
        k = hit[0] - seq0
        if 0 <= k < len(items) and items[k]["hash"] == hit[1]:
            start = k + 1
    for k in range(start, len(items)):
        rec = items[k]
        if not signer.verify(_rec_msg(rec.get("run_id"), rec["hash"]), str(rec.get("mac") or "")):
            if cache:
                _MAC_OK.pop(cache, None)
            raise LedgerBroken(f"receipt chain broken at seq {seq0 + k} (mac does not verify: forged or unkeyed)")
    if cache and items:
        _MAC_OK[cache] = (int(items[-1]["seq"]), items[-1]["hash"])


# Verified-checkpoint cache, per process: path -> (file signature, what was verified). A signature is (device, inode,
# size, mtime_ns, ctime_ns): any write, truncate, rename-over or utime() changes the ctime, so a file whose signature
# is unchanged since this process verified (or wrote and verified) it holds the same bytes. A changed signature means
# full re-verification before the next append. The cache never replaces the check; it only skips re-reading bytes
# that provably did not change (docs/architecture/RECEIPTS_STORAGE.md).
# Timestamps are coarse (ext4 takes them from a clock that ticks every few ms; NFS may round to 1 s): an edit made
# within the same tick as the write this process verified could keep the whole signature. So, as git does with its
# index ("racily clean"), a signature is trusted only when its ctime is at least RACY_NS older than the moment it was
# recorded; a racy entry is verified in full again. An edit made later always gets a later ctime.
_VERIFIED: dict[str, tuple[tuple, dict, int]] = {}
_MAC_OK: dict[str, tuple[int, str]] = {}  # path -> (seq, hash) of the last receipt whose mac this process verified
VERIFY_STATS: dict = {"records_last_append": 0, "bytes_last_append": 0}
RACY_NS = 2_000_000_000


def _remember(path: str, info: dict, sig=None) -> None:
    sig = sig if sig is not None else _sig(path)
    if sig is not None:
        _VERIFIED[path] = (sig, info, time.time_ns())


def _trusted(path: str, sig) -> dict | None:
    """What this process verified about `path`, if the file provably did not change since (see above)."""
    hit = _VERIFIED.get(path)
    if not hit or sig is None or hit[0] != sig or hit[2] - sig[4] < RACY_NS:
        return None
    return hit[1]


def _sig(path: str):
    import os  # noqa: PLC0415
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return None
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _count(n_records: int, n_bytes: int) -> None:
    VERIFY_STATS["records_last_append"] += n_records
    VERIFY_STATS["bytes_last_append"] += n_bytes


def _read_chain(path: str, run_id: str = "", *, prev: str = GENESIS, seq0: int = 1, signer=None) -> list[dict]:
    """Every receipt of a JSONL ledger file, the FULL chain verified (seq, prev link and hash of every line, not only
    the last one). An unreadable line or any broken link raises LedgerBroken: an older record edited in place is
    found here, before anything is appended after it."""
    import os  # noqa: PLC0415
    if not os.path.exists(path):
        return []
    items, raw = _parse_lines(path, seq0)
    _count(len(items), len(raw))
    _check_links(items, prev, seq0, signer, path if signer is not None else "")
    return items


def _fsync_dir(path: str) -> None:
    import os  # noqa: PLC0415
    fd = os.open(os.path.dirname(path) or ".", os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


# ------------------------------------------------------------------ keyed integrity, head record, torn writes (581)
# Integrity (581-H2): every receipt of a durable ledger (run journals, the system ledger) carries
#   mac = integrity authority HMAC over "agos-receipt|<run_id>|<hash>"   (key_authority.integrity(RECEIPTS_KEY_INFO))
# and every segment seal carries a mac over its seal_hash. Legacy mode: HMAC-SHA256 under a key derived from
# AGOS_BYOK_KEK (HKDF info below); external mode: Vault/OpenBao Transit. No key: no durable receipt (fail closed).
# Head record (581-H1/H3): next to every durable ledger, <ledger>.head.json = {count, last, seal}: the number of
# receipts and the hash of the last one, sealed with the anchor seal format (app/anchor.py: seq = count + 1, keyed
# mac over the digest of {count, last}). It is written atomically after every append. Deleting receipts from the
# end of a ledger leaves a head that names more receipts than the file holds: refused ("truncated"). Deleting the
# head record of a non-empty ledger: refused. Forging or editing it without the key: refused.
# What the local head CANNOT catch: the ledger AND its head record both put back to an older, validly keyed state
# (a restored backup, or a copy kept by an attacker). That needs a reference outside the volume: with AGOS_ANCHOR=
# vault-kv every head is also advanced in the external monotonic anchor (Vault KV v2, CAS) and checked on every
# read, which refuses that rollback. With AGOS_ANCHOR=off (the default) it is NOT detected; anchor.status() and
# docs/architecture/RECEIPTS_STORAGE.md say so.
# Torn writes (581-M1): a crash in the middle of an append can leave a final line without its newline. That line
# was never acknowledged (a receipt exists only after its full line, fsync and head record). Before the next append
# or load, under the lock, the bytes after the last newline are QUARANTINED, never silently dropped: copied into a
# keyed incident file <ledger>.torn.<ns>.json (offset, size, sha256, bytes), the ledger truncated back to the last
# complete line, and an `incident` receipt written to the system ledger. The head record then decides: the
# complete lines must match it exactly (or be exactly one receipt ahead: a crash after the line's fsync and before
# its head record, rolled forward once; never more).
RECEIPTS_KEY_INFO = b"agos-receipts-hmac-v1"
HEAD_SCHEMA = "agos-receipts-head-v1"
TORN_SCHEMA = "agos-receipts-torn-v1"
SYSTEM_STREAM = "receipts-system"
TORN_KEEP_BYTES = 1 << 20


TEST_KEY_ENV = "AGOS_RECEIPTS_TEST_KEY"


def signer():
    """The integrity signer of durable receipts. ReceiptUnavailable when the authority is not configured or refuses:
    a durable receipt is never written or accepted unsigned."""
    from . import key_authority  # noqa: PLC0415
    try:
        return key_authority.integrity(RECEIPTS_KEY_INFO)
    except key_authority.KeyAuthorityError as e:
        test = _test_signer()
        if test is not None:
            return test
        raise ReceiptUnavailable(f"receipt integrity key unavailable: {e}") from e


def _test_signer():
    """Test suite only (tests/conftest.py): a fixed key for tests that configure no KEK. Honoured only together with
    tool_contract.ephemeral_log_allowed() (explicit flag, inside a pytest process, AGOS_ENV not production), so no
    production setting can reach it; a configured KEK or external authority always wins (above)."""
    import os  # noqa: PLC0415
    from . import key_authority, tool_contract  # noqa: PLC0415
    if os.environ.get(TEST_KEY_ENV) != "1" or not tool_contract.ephemeral_log_allowed():
        return None
    return key_authority.LocalIntegrity(hashlib.sha256(b"agos-receipts-test-key").digest())


def run_stream(run_id: str) -> str:
    """The anchor stream name of a run journal (app/anchor.py STREAM syntax)."""
    return "rr-" + _sha(str(run_id))[:32]


def head_path(path: str) -> str:
    return (path[:-len(".jsonl")] if path.endswith(".jsonl") else path) + ".head.json"


def _head_digest(count: int, last: str) -> str:
    from . import anchor  # noqa: PLC0415
    return anchor.content_digest({"schema": HEAD_SCHEMA, "count": int(count), "last": last})


def _anchored(fn, *a):
    """An anchor call; its refusal is a broken ledger (never a silent pass), its unavailability a refusal too."""
    from . import anchor  # noqa: PLC0415
    try:
        return fn(*a)
    except anchor.AnchorError as e:
        raise LedgerBroken(f"receipt head refused by the anchor: {e}") from e


def _new_head_seal(stream: str, dg: str, prev_seal: dict | None) -> dict:
    """The seal of a head record: the anchor's seal format. With the external anchor on it is the anchor's own seal
    (its integrity key; the anchor verifies it); off, the same fields signed with the receipts signer."""
    from . import anchor  # noqa: PLC0415
    if anchor.enforced():
        return _anchored(anchor.new_seal, stream, dg, prev_seal)
    seq = int(prev_seal["seq"]) + 1 if prev_seal else 1
    prev = prev_seal["head"] if prev_seal else ""
    s = {"schema": anchor.SEAL_SCHEMA, "stream": stream, "env": _env(), "seq": seq, "prev": prev, "digest": dg,
         "head": anchor.head_of(stream, seq, prev, dg)}
    s["mac"] = signer().mac(_head_msg(s))
    return s


def _head_seal_ok(stream: str, seal, dg: str) -> bool:
    from . import anchor  # noqa: PLC0415
    if anchor.enforced():
        return bool(_anchored(anchor.seal_ok, stream, seal, dg))
    if not isinstance(seal, dict) or seal.get("schema") != anchor.SEAL_SCHEMA or seal.get("stream") != stream:
        return False
    seq = seal.get("seq")
    if seal.get("env") != _env() or seal.get("digest") != dg or not isinstance(seq, int) or isinstance(seq, bool):
        return False
    if seal.get("head") != anchor.head_of(stream, seq, str(seal.get("prev") or ""), dg):
        return False
    return signer().verify(_head_msg(seal), str(seal.get("mac") or ""))


def _head_msg(seal: dict) -> bytes:
    from . import key_authority  # noqa: PLC0415
    return b"agos-receipts-head|" + key_authority.canon({k: v for k, v in seal.items() if k != "mac"})


def _env() -> str:
    from . import key_authority  # noqa: PLC0415
    return key_authority.env_name()


def read_head(stream: str, hp: str) -> dict | None:
    """The verified head record {count, last, seal}, or None when there is none (and the anchor, when on, has
    nothing for this stream either). LedgerBroken when it is unreadable, forged, or refused by the anchor."""
    import os  # noqa: PLC0415
    from . import anchor  # noqa: PLC0415
    if not os.path.exists(hp):
        _anchored(anchor.check, stream, None, "")  # the anchor knows a head for this stream: the file was removed
        return None
    try:
        with open(hp, "rb") as f:
            d = json.loads(f.read().decode("utf-8"))
        count, last, seal = int(d["count"]), str(d["last"]), d["seal"]
        if d.get("schema") != HEAD_SCHEMA or d.get("stream") != stream or count < 0:
            raise ValueError("schema")
    except (OSError, ValueError, KeyError, TypeError, UnicodeDecodeError) as e:
        raise LedgerBroken(f"receipt head record of {stream} is unreadable") from e
    dg = _head_digest(count, last)
    if not _head_seal_ok(stream, seal, dg) or seal.get("seq") != count + 1:
        raise LedgerBroken(f"receipt head record of {stream} does not verify (forged or edited)")
    _anchored(anchor.check, stream, seal, dg)
    return {"count": count, "last": last, "seal": seal}


# Anchor errors after the head record is in place that are transient: the head is committed, the anchor stays one
# step behind and the next check() repairs exactly that step (app/anchor.py). Any other refusal is raised.
ANCHOR_TRANSIENT = ("anchor_unavailable", "anchor_bad_response")


def _write_head(stream: str, hp: str, count: int, last: str, prev_seal: dict | None, cs: dict | None = None) -> dict:
    """Write the head record, then advance the anchor. Review 581-H4: once the new head file has replaced the old
    one (`cs["replaced"]`), the receipt it names is committed and must never be cut back (that left a head one
    receipt ahead of the file: a permanent LedgerBroken, and an anchor advanced to a receipt that does not exist).
    So after the replace: a failed directory fsync is counted (a crash then leaves the OLD head, one behind the
    fsync'd line: the designed roll-forward state); an unreachable anchor is counted (the next check repairs one
    step); any other anchor refusal is raised, with the file and head still consistent."""
    from . import anchor  # noqa: PLC0415
    dg = _head_digest(count, last)
    seal = _new_head_seal(stream, dg, prev_seal)
    cs = cs if cs is not None else {}
    _write_atomic(hp, json.dumps({"schema": HEAD_SCHEMA, "stream": stream, "count": int(count), "last": last,
                                  "seal": seal}).encode("utf-8"), cs)
    try:
        anchor.advance(stream, seal)  # off: nothing
    except anchor.AnchorError as e:
        if str(e) not in ANCHOR_TRANSIENT:
            raise LedgerBroken(f"receipt head refused by the anchor: {e}") from e
        STATE["anchor_advance_failed"] = STATE.get("anchor_advance_failed", 0) + 1
        STATE["last_error"] = f"anchor advance {stream}: {e}"[:200]
    return {"count": int(count), "last": last, "seal": seal}


def reconcile(stream: str, hp: str, head: dict | None, items_tail: tuple[int, str, str | None], *,
              repair: bool) -> dict | None:
    """The receipts on disk (count, last hash, prev of the last) against the head record. Exact: fine. Exactly one
    receipt ahead and chained to the head (a crash after the line's fsync, before its head record): rolled forward
    when `repair`, accepted as is otherwise. Fewer receipts than the head names: truncated. Anything else: broken."""
    n, last, prev_of_last = items_tail
    if head is None:
        if n:
            raise LedgerBroken(f"receipt head record of {stream} is missing but the ledger holds {n} receipts")
        return _write_head(stream, hp, 0, GENESIS, None) if repair else None
    if n == head["count"] and last == head["last"]:
        return head
    if n == head["count"] + 1 and prev_of_last == head["last"]:
        if not repair:
            return head
        STATE["head_rolled_forward"] = STATE.get("head_rolled_forward", 0) + 1
        return _write_head(stream, hp, n, last, head["seal"])
    if n < head["count"]:
        raise LedgerBroken(f"receipt ledger {stream} truncated: its head record names {head['count']} receipts, "
                           f"{n} are on disk")
    raise LedgerBroken(f"receipt ledger {stream} does not match its head record ({head['count']} receipts named, "
                       f"{n} on disk)")


def _tail(items: list[dict], head: str = GENESIS, seq: int = 0) -> tuple[int, str, str | None]:
    return (int(items[-1]["seq"]), items[-1]["hash"], items[-1].get("prev")) if items else (seq, head, None)


def _quarantine_torn(path: str, fd: int, sg) -> dict | None:
    """Under the file lock: bytes after the last newline (a torn, never acknowledged append) are copied into a keyed
    incident file, then cut off. Returns what was quarantined (None: nothing torn)."""
    import base64  # noqa: PLC0415
    import hashlib as _h  # noqa: PLC0415
    import os  # noqa: PLC0415
    from . import key_authority  # noqa: PLC0415
    size = os.fstat(fd).st_size
    if not size:
        return None
    last = os.pread(fd, 1, size - 1)
    if last == b"\n":
        return None
    raw = os.pread(fd, size, 0)
    cut = raw.rfind(b"\n") + 1
    tail = raw[cut:]
    info = {"file": os.path.basename(path), "offset": cut, "size": len(tail),
            "sha256": _h.sha256(tail).hexdigest()}
    body = {"schema": TORN_SCHEMA, **info, "at": round(time.time(), 3),
            "bytes_b64": base64.b64encode(tail[:TORN_KEEP_BYTES]).decode(), "kept_bytes": min(len(tail), TORN_KEEP_BYTES)}
    body["mac"] = sg.mac(b"agos-receipts-torn|" + key_authority.canon(body))
    q = f"{path}.torn.{time.time_ns()}.json"
    _write_atomic(q, json.dumps(body).encode("utf-8"))  # the incident record exists before anything is cut
    os.ftruncate(fd, cut)
    os.fsync(fd)
    _VERIFIED.pop(path, None)
    STATE["torn_quarantined"] = STATE.get("torn_quarantined", 0) + 1
    return {**info, "quarantine": os.path.basename(q)}


def _report_torn(info: dict | None) -> None:
    """The incident receipt of a quarantined torn write, in the system ledger (after the ledger's lock is released).
    If it cannot be written the keyed incident file stays the record, and the failure is counted, never hidden."""
    if not info:
        return
    try:
        system_ledger().add("incident", None, False, {"file": info["file"]}, "", {
            "v": RECEIPT_VERSION, "action": "torn_write_quarantined", **info}, excerpt=False)
    except Exception as e:  # noqa: BLE001
        STATE["incident_not_recorded"] = STATE.get("incident_not_recorded", 0) + 1
        STATE["last_error"] = f"incident receipt: {type(e).__name__}: {e}"[:200]


def _durable_append(path: str, make, *, lock, commit=None, after=None, prepare=None) -> dict:
    """Append one receipt to the JSONL file at `path`, durably: under the process lock and an exclusive file lock
    (several processes share the data volume) a torn tail is quarantined, `make()` verifies the stored chain and
    its head record and builds the receipt, the line is written and fsync'd (file and, when created, its
    directory), then `commit(rec)` writes the new head record. Only then does the receipt exist. A short write, or
    a failure before the head record replaced the old one, cuts the file back to where it was (nothing
    half-written stays); after that replace the receipt is committed and never cut back (review 581-H4).
    `after(rec)` (rotation) runs still under the lock; its failure does not undo a committed receipt (counted).
    Any failure before the commit raises ReceiptNotPersisted and nothing counts."""
    import fcntl  # noqa: PLC0415
    import os  # noqa: PLC0415
    VERIFY_STATS.update(records_last_append=0, bytes_last_append=0)
    torn = None
    committed: dict = {}  # the commit state of the receipt being written (`replaced` once its head named it)
    try:
        sg = signer()  # no integrity key: nothing is created or written (fail closed)
        with lock:
            if prepare is not None:  # before the file is opened (a pending segment rename moves it)
                prepare()
            for _ in range(50):
                created = not os.path.exists(path)
                fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
                fcntl.flock(fd, fcntl.LOCK_EX)
                cur = _sig(path)
                if cur is not None and (cur[0], cur[1]) == (os.fstat(fd).st_dev, os.fstat(fd).st_ino):
                    break  # the file locked is still the one at `path` (not a segment sealed meanwhile)
                os.close(fd)
            else:
                raise OSError("the receipt file keeps being replaced")
            try:
                torn = _quarantine_torn(path, fd, sg)
                rec = make()
                data = (json.dumps(rec, ensure_ascii=False) + "\n").encode("utf-8")
                at = os.fstat(fd).st_size
                cs: dict = {}
                committed = cs  # read after the outer except: was the head already replaced?
                try:
                    if os.write(fd, data) != len(data):
                        raise OSError("short write")
                    os.fsync(fd)
                    if created:
                        _fsync_dir(path)
                    if commit is not None:
                        commit(rec, cs)
                except BaseException:
                    _MAC_OK.pop(path, None)
                    if cs.get("replaced"):  # the head already names this receipt: never cut back (581-H4)
                        raise
                    try:  # not committed: the line (or the part of it written) is removed again
                        os.ftruncate(fd, at)
                        os.fsync(fd)
                    except OSError:
                        STATE["rollback_failed"] = STATE.get("rollback_failed", 0) + 1
                    raise
                if after is not None:
                    try:
                        after(rec)
                    except Exception as e:  # noqa: BLE001  the receipt is committed; rotation is retried next time
                        STATE["rotation_failed"] = STATE.get("rotation_failed", 0) + 1
                        STATE["last_error"] = f"rotation: {type(e).__name__}: {e}"[:200]
            finally:
                os.close(fd)
    except Exception as e:  # noqa: BLE001  unwritable, full, broken chain: the receipt does not exist
        _VERIFIED.pop(path, None)
        _report_torn(torn)
        if committed.get("replaced"):  # on disk and named by its head; only the anchor refused it
            raise ReceiptUnanchored(f"stored on disk, not anchored: {type(e).__name__}: {e}"[:200]) from e
        raise ReceiptNotPersisted(f"{type(e).__name__}: {e}"[:200]) from e
    _report_torn(torn)
    return rec


def _write_atomic(path: str, data: bytes, cs: dict | None = None) -> None:
    """tmp file, fsync, rename over, fsync the directory: the file is either the old or the new one, never half.
    With `cs` (a head record): `cs["replaced"]` is set once the rename happened, and a failure of the directory
    fsync after it is counted rather than raised (see _write_head)."""
    import os  # noqa: PLC0415
    tmp = f"{path}.tmp.{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        if os.write(fd, data) != len(data):
            raise OSError("short write")
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)
    if cs is None:
        _fsync_dir(path)
        return
    cs["replaced"] = True
    try:
        _fsync_dir(path)
    except OSError as e:
        STATE["head_dir_fsync_failed"] = STATE.get("head_dir_fsync_failed", 0) + 1
        STATE["last_error"] = f"head dir fsync: {e}"[:200]


# ------------------------------------------------------------------ the system ledger, in segments
# receipts_system.jsonl is the ACTIVE segment. When it holds SEGMENT_RECORDS receipts it is sealed: renamed to
# receipts_system.<NNNNNN>.jsonl (dir fsync'd), and a seal receipts_system.<NNNNNN>.seal.json is written next to it
# (atomic): {segment, first_seq, last_seq, count, prev_head, head, size, sha256, seal_hash}. The chain runs across
# segments unchanged: the first receipt of segment k+1 links to the head of segment k (seq continues), so the
# segments together are exactly one chain. Before every append:
#   - every seal is read and checked (its own hash, contiguous seq, prev_head = head of the previous seal), and every
#     sealed segment is verified in full against its seal (bytes, sha256, every link) once per process ("at open") and
#     again whenever its file signature changes; a missing, extra or edited segment stops the append;
#   - the active segment is verified in full, anchored to the last seal's head (at most SEGMENT_RECORDS receipts).
# So an append costs O(active segment + number of seals), independent of the total history.
SEGMENT_ENV = "AGOS_RECEIPTS_SEGMENT_RECORDS"
DEFAULT_SEGMENT_RECORDS = 5000


def segment_records() -> int:
    import os  # noqa: PLC0415
    try:
        return max(2, int(os.environ.get(SEGMENT_ENV) or DEFAULT_SEGMENT_RECORDS))
    except ValueError:
        return DEFAULT_SEGMENT_RECORDS


def _seal_body(seal: dict) -> dict:
    return {k: seal.get(k) for k in ("v", "segment", "first_seq", "last_seq", "count", "prev_head", "head", "size",
                                     "sha256")}


class SystemLedger:
    """The durable ledger of tool calls outside a run: JSON lines, the same hash chain as Ledger, keyed (every receipt
    and every seal carries the integrity authority's mac), in sealed segments (above), with a keyed head record
    (receipts_system.head.json) that detects truncation. Appends run under an exclusive file lock, re-reading the
    head each time, so the chain never forks; the line is fsync'd and the head record written before the receipt
    counts. Any failure, a broken chain, seal or head included, raises ReceiptNotPersisted.
    Rotation writes the seal of the full active segment FIRST, then renames it: a crash between the two leaves a seal
    whose segment is still the active file, which the next append completes (renames) after checking it against the
    seal. A sealed segment without its seal is refused: a missing seal is never re-created (review 581-H2)."""

    run_id = SYSTEM_RUN_ID
    stream = SYSTEM_STREAM

    def __init__(self, path: str):
        self.path = path
        self.base = path[:-len(".jsonl")] if path.endswith(".jsonl") else path
        self.head_path = head_path(path)

    def segment_path(self, k: int) -> str:
        return f"{self.base}.{k:06d}.jsonl"

    def seal_path(self, k: int) -> str:
        return f"{self.base}.{k:06d}.seal.json"

    def _sealed(self) -> list[int]:
        import os  # noqa: PLC0415
        import re  # noqa: PLC0415
        d, name = os.path.split(self.base)
        pat = re.compile(re.escape(name) + r"\.(\d{6})\.jsonl$")
        try:
            names = os.listdir(d or ".")
        except FileNotFoundError:
            return []
        return sorted(int(m.group(1)) for n in names if (m := pat.match(n)))

    def _seal_of(self, k: int, items: list[dict], raw: bytes, prev_head: str, sg=None) -> dict:
        import hashlib as _h  # noqa: PLC0415
        seal = {"v": 1, "segment": k, "first_seq": int(items[0]["seq"]), "last_seq": int(items[-1]["seq"]),
                "count": len(items), "prev_head": prev_head, "head": items[-1]["hash"], "size": len(raw),
                "sha256": _h.sha256(raw).hexdigest()}
        seal["seal_hash"] = _sha(_canon(_seal_body(seal)))
        if sg is not None:
            seal["mac"] = sg.mac(_seal_msg(seal["seal_hash"]))
        return seal

    def _seal_valid(self, seal, k: int, head: str, seq: int, sg) -> bool:
        return (isinstance(seal, dict) and seal.get("seal_hash") == _sha(_canon(_seal_body(seal)))
                and seal.get("segment") == k and seal.get("prev_head") == head and seal.get("first_seq") == seq + 1
                and seal.get("last_seq") == seq + seal.get("count", -1)
                and sg.verify(_seal_msg(seal["seal_hash"]), str(seal.get("mac") or "")))

    def _load_seal(self, k: int, head: str, seq: int, sg) -> dict:
        try:
            with open(self.seal_path(k), encoding="utf-8") as f:
                seal = json.load(f)
        except (OSError, ValueError) as e:
            raise LedgerBroken(f"system receipt chain broken at seq {seq + 1} (seal of segment {k} unreadable)") from e
        if not self._seal_valid(seal, k, head, seq, sg):
            raise LedgerBroken(f"system receipt chain broken at seq {seq + 1} (seal of segment {k})")
        return seal

    def _anchor(self, *, use_cache: bool = True, repair: bool = True, sg=None) -> tuple[str, int, int, bool]:
        """(head, last seq, segments, pending) of the sealed segments, every seal (mac included) and segment checked.
        pending: a seal was written but its segment is still the active file (crash before the rename); with
        `repair` the rename is completed here (after checking the active file against the seal), else the caller
        must treat the active file as that sealed segment."""
        import os  # noqa: PLC0415
        sg = sg or signer()
        ks = self._sealed()
        if ks and ks != list(range(1, len(ks) + 1)):
            raise LedgerBroken(f"system receipt segments missing or out of order: {ks[:8]}")
        head, seq = GENESIS, 0
        for k in ks:
            seg, sp = self.segment_path(k), self.seal_path(k)
            if not os.path.exists(sp):  # never re-sealed: a seal is written before its segment exists
                raise LedgerBroken(f"system receipt chain broken at seq {seq + 1} (segment {k} has no seal)")
            seal = self._load_seal(k, head, seq, sg)
            sig = _sig(seg)
            hit = _trusted(seg, sig) if use_cache else None
            if not (hit and hit.get("seal_hash") == seal["seal_hash"]):
                if sig is None:
                    raise LedgerBroken(f"system receipt segment {k} is missing")
                items, raw = _parse_lines(seg, seq + 1)
                _count(len(items), len(raw))
                _check_links(items, head, seq + 1, sg, seg)
                if not items or self._seal_of(k, items, raw, head)["seal_hash"] != seal["seal_hash"]:
                    raise LedgerBroken(f"system receipt chain broken at seq {seq + 1} (segment {k} differs from its seal)")
                _remember(seg, {"seal_hash": seal["seal_hash"]}, sig)
            head, seq = seal["head"], seal["last_seq"]
        nxt = len(ks) + 1
        if not os.path.exists(self.seal_path(nxt)):
            return head, seq, len(ks), False
        seal = self._load_seal(nxt, head, seq, sg)  # a seal whose segment is not renamed yet
        if not os.path.exists(self.path):
            raise LedgerBroken(f"system receipt segment {nxt} is missing")
        items, raw = _parse_lines(self.path, seq + 1)
        _count(len(items), len(raw))
        _check_links(items, head, seq + 1, sg, self.path)
        if not items or self._seal_of(nxt, items, raw, head)["seal_hash"] != seal["seal_hash"]:
            raise LedgerBroken(f"system receipt chain broken at seq {seq + 1} (segment {nxt} differs from its seal)")
        if not repair:
            return seal["head"], seal["last_seq"], nxt, True
        seg = self.segment_path(nxt)
        os.rename(self.path, seg)
        _fsync_dir(seg)
        _MAC_OK.pop(self.path, None)
        _remember(seg, {"seal_hash": seal["seal_hash"]})
        STATE["rotation_completed"] = STATE.get("rotation_completed", 0) + 1
        return seal["head"], seal["last_seq"], nxt, False

    def add(self, kind, tool, ok, input=None, output=None, facts=None, task=None, agent=None, *, excerpt=True):
        box: dict = {}

        def make():
            sg = signer()
            head, seq, n, pending = self._anchor(repair=False, sg=sg)
            if pending:  # another process sealed and crashed since prepare(): the next attempt completes it
                raise OSError("a sealed segment is waiting for its rename")
            active = _read_chain(self.path, prev=head, seq0=seq + 1, signer=sg)  # the active segment, in full
            tail = _tail(active, head, seq)
            box.update(n=n, count=len(active) + 1, hd=reconcile(self.stream, self.head_path,
                                                                read_head(self.stream, self.head_path), tail,
                                                                repair=True))
            rec = build(tail[0] + 1, SYSTEM_RUN_ID, tail[1], kind, tool, ok, input, output, facts, task, agent,
                        excerpt=excerpt)
            rec["mac"] = sg.mac(_rec_msg(SYSTEM_RUN_ID, rec["hash"]))
            return rec

        def commit(rec, cs):
            _write_head(self.stream, self.head_path, rec["seq"], rec["hash"], box["hd"]["seal"], cs)

        def after(rec):
            if box["count"] >= segment_records():
                self._rotate(box["n"] + 1)
        return MappingProxyType(dict(_durable_append(self.path, make, lock=_SYS_LOCK, commit=commit, after=after,
                                                     prepare=self._complete_pending)))

    def _complete_pending(self) -> None:
        """A seal written without its rename (crash): checked and completed under the active file's lock."""
        import fcntl  # noqa: PLC0415
        import os  # noqa: PLC0415
        if not os.path.exists(self.seal_path(len(self._sealed()) + 1)) or not os.path.exists(self.path):
            return
        fd = os.open(self.path, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            if os.path.exists(self.path) and os.fstat(fd).st_ino == os.stat(self.path).st_ino:
                self._anchor(repair=True)
        finally:
            os.close(fd)

    def _rotate(self, k: int) -> None:
        """Seal the full active segment as segment k (under the append lock): its seal first, then the rename."""
        import os  # noqa: PLC0415
        sg = signer()
        head, seq, n, _p = self._anchor(sg=sg)
        if n + 1 != k:
            return  # already rotated (a pending rename completed by _anchor)
        items, raw = _parse_lines(self.path, seq + 1)
        _check_links(items, head, seq + 1, sg, self.path)
        seg = self.segment_path(k)
        if os.path.exists(seg) or os.path.exists(self.seal_path(k)):
            raise LedgerBroken(f"system receipt segment {k} already exists")
        seal = self._seal_of(k, items, raw, head, sg)
        _write_atomic(self.seal_path(k), json.dumps(seal).encode("utf-8"))
        os.rename(self.path, seg)
        _fsync_dir(seg)
        _MAC_OK.pop(self.path, None)
        _remember(seg, {"seal_hash": seal["seal_hash"]})

    def all(self) -> list[dict]:
        import os  # noqa: PLC0415
        out: list[dict] = []
        for p in [self.segment_path(k) for k in self._sealed()] + [self.path]:
            if os.path.exists(p):
                with open(p, encoding="utf-8") as f:
                    out += [json.loads(x) for x in f if x.strip()]
        return out

    def verify(self) -> tuple[bool, int | None]:
        """The whole history read and checked now, without writing anything: every segment, seal and mac, the active
        segment, and the head record (truncation), the external anchor too when it is on."""
        try:
            sg = signer()
            head, seq, _n, pending = self._anchor(use_cache=False, repair=False, sg=sg)
            active = [] if pending else _read_chain(self.path, prev=head, seq0=seq + 1, signer=sg)
            tail = _tail(active, head, seq)
            reconcile(self.stream, self.head_path, read_head(self.stream, self.head_path), tail, repair=False)
        except LedgerBroken as e:
            m = __import__("re").search(r"seq (\d+)", str(e))
            if m:
                return False, int(m.group(1))
            m = __import__("re").search(r"names (\d+) receipts, (\d+) are on disk", str(e))
            return False, (int(m.group(2)) + 1) if m else 1
        except (OSError, ValueError, ReceiptUnavailable):
            return False, 1
        return True, None


def _seal_msg(seal_hash: str) -> bytes:
    return f"agos-receipt-seal|{SYSTEM_RUN_ID}|{seal_hash}".encode()


# ------------------------------------------------------------------ the durable journal of a run's receipts
# A run's ledger (runs.data.receipts) is stored with the run only at checkpoints. Its receipts are made durable as
# they are written: every receipt of the run is appended to receipts_runs/<run>.jsonl on the data directory (fsync'd,
# full chain verified first) BEFORE it is part of the ledger in memory (Ledger sink). So the start receipt of a
# non-idempotent call is on disk before the tool runs, and its end receipt is on disk before success is reported;
# both survive a kill -9 and are what a restarted process reads back (Orchestrator: journal first).
RUNS_DIR = "receipts_runs"
_RUN_LOCK = __import__("threading").Lock()


def run_journal_path(run_id: str) -> str:
    import os  # noqa: PLC0415
    import re  # noqa: PLC0415
    from . import tool_registry  # noqa: PLC0415
    rid = str(run_id)
    name = rid if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", rid) else "h_" + _sha(rid)[:40]
    return os.path.join(tool_registry._dir(), RUNS_DIR, name + ".jsonl")


class RunJournal:
    """The durable store of one run's receipts. append(rec) is the Ledger sink: it accepts the receipt only if the
    stored chain verifies in full (every mac included), matches its keyed head record (no receipt removed from the
    end), and `rec` extends exactly its head (same seq + 1, same prev, valid mac), so what is on disk and what the
    run holds in memory can never diverge silently."""

    def __init__(self, run_id: str, path: str | None = None):
        self.run_id = run_id
        self.path = path or run_journal_path(run_id)
        self.head_path = head_path(self.path)
        self.stream = run_stream(run_id)

    def verified(self, *, repair: bool, sg=None) -> list[dict]:
        """The receipts, chain, macs and head record checked (the caller holds the journal's lock)."""
        sg = sg or signer()
        items = _read_chain(self.path, signer=sg)
        reconcile(self.stream, self.head_path, read_head(self.stream, self.head_path), _tail(items), repair=repair)
        return items

    def load(self) -> list[dict]:
        """Under the journal's lock: a torn tail is quarantined (incident), then the verified receipts."""
        import fcntl  # noqa: PLC0415
        import os  # noqa: PLC0415
        torn = None
        with _RUN_LOCK:
            if not os.path.exists(self.path):
                items = self.verified(repair=False)
            else:
                fd = os.open(self.path, os.O_RDWR)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX)
                    sg = signer()
                    torn = _quarantine_torn(self.path, fd, sg)
                    items = self.verified(repair=True, sg=sg)
                finally:
                    os.close(fd)
        _report_torn(torn)
        return items

    def append(self, rec: dict) -> None:
        import os  # noqa: PLC0415
        os.makedirs(os.path.dirname(self.path), mode=0o700, exist_ok=True)
        box: dict = {}

        def make():
            sg = signer()
            items = _read_chain(self.path, signer=sg)
            box["hd"] = reconcile(self.stream, self.head_path, read_head(self.stream, self.head_path), _tail(items),
                                  repair=True)
            seq, head = (int(items[-1]["seq"]), items[-1]["hash"]) if items else (0, GENESIS)
            if rec.get("prev") != head or rec.get("seq") != seq + 1:
                raise LedgerBroken(f"receipt journal head is seq {seq}, not the run ledger's (seq {rec.get('seq')})")
            if digest(rec) != rec.get("hash") or not sg.verify(_rec_msg(rec.get("run_id"), rec["hash"]),
                                                                str(rec.get("mac") or "")):
                raise LedgerBroken(f"receipt seq {rec.get('seq')} is not signed by the integrity authority")
            return dict(rec)

        def commit(r, cs):
            _write_head(self.stream, self.head_path, r["seq"], r["hash"], box["hd"]["seal"], cs)
        _durable_append(self.path, make, lock=_RUN_LOCK, commit=commit)

    def seed(self, stored: list) -> None:
        """A run stored before its journal existed: its verified receipts are written to the journal first."""
        for rec in stored or []:
            self.append(dict(rec))


# ------------------------------------------------------------------ retention of run journals
# A run journal is the durable copy of its receipts while the run can still continue. It is deleted only when ALL
# hold (never by default for a young, live, resumable or unknown run):
#   - retention is on (AGOS_RECEIPTS_RUN_RETENTION_DAYS > 0; default 365 days) and the journal is older than that;
#   - the run is not live in this process and its stored status is terminal (DELETABLE_STATUSES: "done"; every other
#     status can be resumed, app/main.py RESUMABLE, and a resume reads the journal);
#   - the run's stored copy (runs.data.receipts) holds the same chain, receipt for receipt (nothing is lost);
#   - the journal still verifies, and a `retention` receipt naming it (count, head, sha256) is persisted in the system
#     ledger first. No receipt, no deletion.
RETENTION_ENV = "AGOS_RECEIPTS_RUN_RETENTION_DAYS"
DEFAULT_RETENTION_DAYS = 365
DELETABLE_STATUSES = frozenset({"done"})


def retention_days() -> float:
    import os  # noqa: PLC0415
    try:
        return float(os.environ.get(RETENTION_ENV) or DEFAULT_RETENTION_DAYS)
    except ValueError:
        return float(DEFAULT_RETENTION_DAYS)


async def prune_run_journals(status_of, *, live=(), now: float | None = None, days: float | None = None) -> dict:
    """Apply the retention policy above once. status_of(run_id) -> awaitable of (status, stored receipts) or None
    when unknown (store unreachable, no such run): unknown is kept. Returns what was kept and deleted, and why."""
    import fcntl  # noqa: PLC0415
    import hashlib as _h  # noqa: PLC0415
    import os  # noqa: PLC0415
    import re  # noqa: PLC0415
    from . import tool_registry  # noqa: PLC0415
    days = retention_days() if days is None else float(days)
    now = time.time() if now is None else now
    out: dict = {"deleted": [], "kept": {}, "errors": []}
    d = os.path.join(tool_registry._dir(), RUNS_DIR)
    if days <= 0 or not os.path.isdir(d):
        return out
    live = set(live)
    for name in sorted(os.listdir(d)):
        m = re.fullmatch(r"([A-Za-z0-9_-]{1,64})\.jsonl", name)
        if not m or name.startswith("h_"):
            continue
        rid, path = m.group(1), os.path.join(d, name)

        def keep(why, _r=rid):
            out["kept"][_r] = why
        try:
            age = (now - os.stat(path).st_mtime) / 86400
            if age < days:
                keep("young")
                continue
            if rid in live:
                keep("live")
                continue
            info = await status_of(rid)
            if not info:
                keep("unknown")
                continue
            status, stored = info
            if status not in DELETABLE_STATUSES:
                keep(f"status:{status}")
                continue
            with _RUN_LOCK:
                fd = os.open(path, os.O_RDONLY)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX)  # no append can run meanwhile
                    jr = RunJournal(rid, path)
                    items = jr.verified(repair=False)
                    if [r.get("hash") for r in items] != [r.get("hash") for r in (stored or [])]:
                        keep("stored_copy_differs")
                        continue
                    with open(path, "rb") as f:
                        sha = _h.sha256(f.read()).hexdigest()
                    system_ledger().add("retention", None, True, {"run_id": rid}, "", {  # receipted first
                        "v": RECEIPT_VERSION, "action": "delete_run_journal", "run_id": rid, "count": len(items),
                        "head": items[-1]["hash"] if items else GENESIS, "sha256": sha, "status": status,
                        "age_days": round(age, 2), "policy_days": days}, excerpt=False)
                    os.unlink(path)
                    with __import__("contextlib").suppress(FileNotFoundError):
                        os.unlink(jr.head_path)  # its head record goes with it (the deletion is receipted above)
                    _fsync_dir(path)
                    _VERIFIED.pop(path, None)
                    _MAC_OK.pop(path, None)
                    out["deleted"].append(rid)
                finally:
                    os.close(fd)
        except (LedgerBroken, ReceiptNotPersisted, ReceiptUnavailable, OSError) as e:
            keep(f"error:{type(e).__name__}")
            out["errors"].append(f"{rid}: {type(e).__name__}: {str(e)[:120]}")
    return out


def _unavailable_sink(why: str):
    def sink(rec):
        raise ReceiptUnavailable(why)
    return sink


def run_ledger(run_id: str, stored: list | None = None, *, carried_from: str | None = None) -> Ledger:
    """The run's ledger, durable: backed by its RunJournal on the data directory. The journal is the source of truth
    after a restart (it holds what a kill -9 left; runs.data.receipts may be older); a stored copy longer than the
    journal (a run from before the journal) is seeded into it. Raises LedgerBroken when the journal or the stored
    copy does not verify, or when they disagree. With no writable data directory: in memory in the test suite's
    ephemeral mode only; otherwise a ledger whose every append fails (fail closed: no tool that may act runs)."""
    from . import tool_contract, tool_registry  # noqa: PLC0415
    stored = [dict(r) for r in stored or []]
    if not tool_registry.writable():
        if tool_contract.ephemeral_log_allowed():
            return Ledger(run_id, stored)
        led = Ledger(run_id, stored, sink=_unavailable_sink("run receipt journal unavailable: data directory missing "
                                                            "or read-only"))
        led.durable = False
        return led
    try:
        sg = signer()
    except ReceiptUnavailable as e:  # no integrity key: no durable receipt, so nothing that may act runs
        if tool_contract.ephemeral_log_allowed() and not tool_registry.writable():
            return Ledger(run_id, stored)
        led = Ledger(run_id, stored, sink=_unavailable_sink(str(e)))
        led.durable = False
        return led
    j = RunJournal(run_id)
    items = j.load()
    if carried_from and carried_from != run_id and not items:
        # a resumed run continues the chain of the run it resumes: that run's journal holds what its process wrote
        # before it stopped (runs.data.receipts may lack the last receipts of a kill -9)
        prior = RunJournal(carried_from).load()
        k = min(len(prior), len(stored))
        if [r.get("hash") for r in prior[:k]] != [r.get("hash") for r in stored[:k]]:
            raise LedgerBroken(f"prior run journal and stored receipts disagree at seq {k}")
        if len(prior) > len(stored):
            stored = prior
    Ledger(run_id, stored)  # the stored copy verifies too (hash chain)
    n = min(len(items), len(stored))
    if [r.get("hash") for r in items[:n]] != [r.get("hash") for r in stored[:n]]:
        raise LedgerBroken(f"receipt journal and stored receipts disagree at seq {next((k for k in range(n) if items[k].get('hash') != stored[k].get('hash')), n) + 1}")
    if len(stored) > len(items):
        if items:  # a journal is written before its receipt exists: the stored copy can never be ahead of it
            raise LedgerBroken(f"stored receipts (seq {len(stored)}) are ahead of the run's receipt journal "
                               f"(seq {len(items)})")
        legacy = 0
        for rec in stored:
            if "mac" not in rec:  # stored before receipts were keyed (#581): signed now, once, and receipted
                rec["mac"] = sg.mac(_rec_msg(rec.get("run_id"), rec["hash"]))
                legacy += 1
        if legacy:
            system_ledger().add("migration", None, True, {"run_id": run_id}, "", {
                "v": RECEIPT_VERSION, "action": "legacy_receipts_signed", "run_id": run_id, "count": legacy,
                "head": stored[-1]["hash"], "carried_from": carried_from or ""}, excerpt=False)
            STATE["legacy_signed"] = STATE.get("legacy_signed", 0) + legacy
        for rec in stored:
            j.append(rec)
        items = stored
    led = Ledger(run_id, items, sink=j.append, mac_key=sg)
    led.journal = j
    return led


def system_ledger():
    """The out-of-run ledger: durable on the data directory; in memory only in the test suite's ephemeral mode."""
    from . import tool_contract, tool_registry  # noqa: PLC0415
    if tool_registry.writable():
        return SystemLedger(system_path())
    if tool_contract.ephemeral_log_allowed():
        if not _SYS_MEM:
            _SYS_MEM.append(Ledger(SYSTEM_RUN_ID))
        return _SYS_MEM[0]
    raise ReceiptUnavailable("system receipt ledger unavailable: data directory missing or read-only")


TEST_AUTO_LEDGER_ENV = "AGOS_RECEIPTS_TEST_AUTOLEDGER"
_TEST_RUN_LEDGERS: dict[str, Ledger] = {}


def _test_run_ledger(run_id: str) -> Ledger | None:
    """Test suite only (tests/conftest.py): unit tests that set a run id as a counter scope, without an orchestrator
    run, get an in-memory ledger for it. Honoured only together with tool_contract.ephemeral_log_allowed() (the
    explicit flag, inside a pytest process, AGOS_ENV not production), so no production setting can reach it; the
    fail-closed tests (tests/test_central_receipts.py) unset it."""
    import os  # noqa: PLC0415
    from . import tool_contract  # noqa: PLC0415
    if os.environ.get(TEST_AUTO_LEDGER_ENV) != "1" or not tool_contract.ephemeral_log_allowed():
        return None
    if len(_TEST_RUN_LEDGERS) > 5000:
        _TEST_RUN_LEDGERS.clear()
    return _TEST_RUN_LEDGERS.setdefault(run_id, Ledger(run_id))


def ledger_for_call(run_id: str):
    """(ledger, scope) for the receipts of one tool call, or ReceiptUnavailable. Decided before anything runs."""
    led, scope = LEDGER.get(), SCOPE.get()
    if scope:  # the registry's out-of-run entries (approved call, owner action): never a run's ledger left in context
        return system_ledger(), scope
    if led is not None:
        from . import tool_contract  # noqa: PLC0415
        if not getattr(led, "durable", False) and not tool_contract.ephemeral_log_allowed():
            STATE["refused_no_ledger"] += 1  # a ledger only in process memory is no proof: a kill -9 loses it
            raise ReceiptUnavailable("the run's receipt ledger is not durable")
        if run_id and led.run_id != run_id:  # a ledger left over from another run (orchestrator sets, never resets)
            STATE["refused_no_ledger"] += 1
            raise ReceiptUnavailable(f"run {run_id[:24]} is not the run of the active receipt ledger")
        return led, "run"
    if run_id and not scope:  # a run whose ledger is not set: its calls would leave no proof (fail closed)
        auto = _test_run_ledger(run_id)
        if auto is not None:
            return auto, "test_run"
        STATE["refused_no_ledger"] += 1
        raise ReceiptUnavailable(f"run {run_id[:24]} has no receipt ledger")
    return system_ledger(), "adhoc"


def outcome_of(status: str, *, effect_possible: bool = False) -> str:
    """The receipt outcome of a contract status (tool_contract.STATUSES, plus 'cancelled' and 'unrecorded')."""
    if status in ("ok", "replayed"):
        return "success"
    if status == "pending":
        return "approval_pending"
    if status in ("invalid_input", "limit", "refused", "held"):
        return "denial"
    if status in ("in_doubt", "replay_conflict", "unrecorded"):
        return "in_doubt"
    if status == "timeout":
        return "in_doubt" if effect_possible else "timeout"
    if status == "cancelled":
        return "in_doubt" if effect_possible else "failure"
    return "failure"


def write_call(led, phase: str, tool: str, ok: bool, input, output, facts: dict):
    """Append one central tool-call receipt; raises ReceiptNotPersisted when it cannot be kept."""
    try:
        rec = led.add(CALL_KIND, tool, ok, input, output, {"v": RECEIPT_VERSION, "phase": phase, **facts},
                      excerpt=False)
    except ReceiptNotPersisted as e:
        STATE["not_persisted"] += 1
        STATE["last_error"] = str(e)[:200]
        raise
    except Exception as e:  # noqa: BLE001  an in-memory ledger that fails to append: not persisted either
        STATE["not_persisted"] += 1
        STATE["last_error"] = type(e).__name__
        raise ReceiptNotPersisted(type(e).__name__) from e
    STATE["written"] += 1
    return rec


def unfinished(items) -> list[dict]:
    """Reconciliation: tool calls whose start receipt has no end receipt (the process stopped mid-call). Their
    outcome is unknown (in doubt): they must be reconciled (effects ledger, owner review), never re-run blindly."""
    started, ended = {}, set()
    for r in items or []:
        r = dict(r)
        if r.get("kind") != CALL_KIND:
            continue
        f = r.get("facts") or {}
        if f.get("phase") == "start":
            started[f.get("call_id")] = r
        elif f.get("phase") == "end":
            ended.add(f.get("call_id"))
    return [r for cid, r in started.items() if cid not in ended]
