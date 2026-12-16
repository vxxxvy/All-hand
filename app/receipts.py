"""Receipt Ledger: tamper-evident proof of what really happened in a run (docs/architecture/VERIFICATION_CHAIN.md).

A receipt is written by the system around every tool call, never by an agent. Receipts are hash-chained:
hash = sha256(prev_hash + canonical JSON of the receipt body). There is no update or delete; editing a stored
receipt breaks the chain, which verify() reports and the Inspector General refuses.

Protection level, stated exactly: the plain chain is UNKEYED SHA-256. It detects an edit made without recomputing
the chain (an accidental or partial change, a bad copy). It does NOT stop someone who can write the store and
recompute every hash afterwards. A ledger created with `mac_key` (the operations journal, app/operations.py) also
carries mac = HMAC-SHA256(mac_key, run_id | hash) on every receipt; the key is derived from AGOS_BYOK_KEK and never
stored with the receipts, so rebuilding the chain after an edit is detected unless the attacker also has the KEK.
Run ledgers (runs.data.receipts) are not keyed yet: changing them would change every stored run.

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


def digest(rec: dict) -> str:
    return _sha(rec.get("prev", "") + _canon({k: rec.get(k) for k in _BODY}))


class LedgerBroken(Exception):
    pass


class ReceiptNotPersisted(Exception):
    """A receipt could not be written durably. The call it describes must not be reported as a success."""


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
            if self._mac_key and not self._mac_key.verify(self._msg(rec["hash"]), str(rec.get("mac") or "")):
                return False, k  # the chain was rebuilt (or a receipt added) without the key
            prev = rec["hash"]
        return True, None

    def _msg(self, h: str) -> bytes:
        return f"agos-receipt|{self.run_id}|{h}".encode()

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


def _read_chain(path: str, run_id: str) -> list[dict]:
    """Every receipt of a JSONL ledger file, the FULL chain verified (seq, prev link and hash of every line, not only
    the last one). An unreadable line or any broken link raises LedgerBroken: an older record edited in place is
    found here, before anything is appended after it."""
    import os  # noqa: PLC0415
    if not os.path.exists(path):
        return []
    items: list[dict] = []
    with open(path, "rb") as f:
        for n, raw in enumerate(f, 1):
            if not raw.strip():
                continue
            try:
                rec = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as e:
                raise LedgerBroken(f"receipt chain broken at seq {len(items) + 1}") from e
            if not isinstance(rec, dict):
                raise LedgerBroken(f"receipt chain broken at seq {len(items) + 1}")
            items.append(rec)
    Ledger(run_id, items)  # raises LedgerBroken at the first receipt that does not verify
    return items


def _fsync_dir(path: str) -> None:
    import os  # noqa: PLC0415
    fd = os.open(os.path.dirname(path) or ".", os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _durable_append(path: str, run_id: str, make, *, lock) -> dict:
    """Append one receipt to the JSONL ledger at `path`, durably: under the process lock and an exclusive file lock
    (several processes share the data volume), the full stored chain is verified first, then `make(items)` builds the
    receipt from the verified chain, the line is written and fsync'd (file and, when created, its directory). Only
    then does the receipt exist. Any failure raises ReceiptNotPersisted and nothing counts."""
    import fcntl  # noqa: PLC0415
    import os  # noqa: PLC0415
    try:
        with lock:
            created = not os.path.exists(path)
            fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                items = _read_chain(path, run_id)  # the whole chain, every time: tampering stops the append
                rec = make(items)
                data = (json.dumps(rec, ensure_ascii=False) + "\n").encode("utf-8")
                if os.write(fd, data) != len(data):
                    raise OSError("short write")
                os.fsync(fd)
            finally:
                os.close(fd)
            if created:
                _fsync_dir(path)
    except Exception as e:  # noqa: BLE001  unwritable, full, broken chain: the receipt does not exist
        raise ReceiptNotPersisted(f"{type(e).__name__}: {e}"[:200]) from e
    return rec


class SystemLedger:
    """The durable ledger of tool calls outside a run: one JSON line per receipt, the same hash chain as Ledger.
    Every append verifies the FULL stored chain first (an older record edited in place stops it), re-reads the head
    under an exclusive file lock, so the chain never forks, and fsyncs the line before the receipt counts. Any
    failure raises ReceiptNotPersisted."""

    run_id = SYSTEM_RUN_ID

    def __init__(self, path: str):
        self.path = path

    def add(self, kind, tool, ok, input=None, output=None, facts=None, task=None, agent=None, *, excerpt=True):
        def make(items):
            seq, prev = (int(items[-1]["seq"]) + 1, items[-1]["hash"]) if items else (1, GENESIS)
            return build(seq, SYSTEM_RUN_ID, prev, kind, tool, ok, input, output, facts, task, agent, excerpt=excerpt)
        return MappingProxyType(dict(_durable_append(self.path, SYSTEM_RUN_ID, make, lock=_SYS_LOCK)))

    def all(self) -> list[dict]:
        import os  # noqa: PLC0415
        if not os.path.exists(self.path):
            return []
        with open(self.path, encoding="utf-8") as f:
            return [json.loads(x) for x in f if x.strip()]

    def verify(self) -> tuple[bool, int | None]:
        try:
            _read_chain(self.path, SYSTEM_RUN_ID)
        except LedgerBroken as e:
            return False, int(str(e).rsplit(" ", 1)[-1]) if str(e)[-1:].isdigit() else 1
        return True, None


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
    stored chain verifies in full and `rec` extends exactly its head (same seq + 1, same prev), so what is on disk and
    what the run holds in memory can never diverge silently."""

    def __init__(self, run_id: str, path: str | None = None):
        self.run_id = run_id
        self.path = path or run_journal_path(run_id)

    def load(self) -> list[dict]:
        return _read_chain(self.path, self.run_id)

    def append(self, rec: dict) -> None:
        import os  # noqa: PLC0415
        os.makedirs(os.path.dirname(self.path), mode=0o700, exist_ok=True)

        def make(items):
            head, seq = (items[-1]["hash"], int(items[-1]["seq"])) if items else (GENESIS, 0)
            if rec.get("prev") != head or rec.get("seq") != seq + 1:
                raise LedgerBroken(f"receipt journal head is seq {seq}, not the run ledger's (seq {rec.get('seq')})")
            return dict(rec)
        _durable_append(self.path, self.run_id, make, lock=_RUN_LOCK)

    def seed(self, stored: list) -> None:
        """A run stored before its journal existed: its verified receipts are written to the journal first."""
        for rec in stored or []:
            self.append(dict(rec))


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
    Ledger(run_id, stored)  # the stored copy verifies too
    n = min(len(items), len(stored))
    if [r.get("hash") for r in items[:n]] != [r.get("hash") for r in stored[:n]]:
        raise LedgerBroken(f"receipt journal and stored receipts disagree at seq {next((k for k in range(n) if items[k].get('hash') != stored[k].get('hash')), n) + 1}")
    if len(stored) > len(items):
        for rec in stored[len(items):]:
            j.append(rec)
        items = stored
    led = Ledger(run_id, items, sink=j.append)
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
