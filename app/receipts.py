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


def _last_line(path: str) -> dict | None:
    import os  # noqa: PLC0415
    if not os.path.exists(path):
        return None
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        end = f.tell()
        pos, buf = end, b""
        while pos > 0:
            step = min(4096, pos)
            pos -= step
            f.seek(pos)
            buf = f.read(step) + buf
            lines = [x for x in buf.split(b"\n") if x.strip()]
            if len(lines) > 1 or (pos == 0 and lines):
                return json.loads(lines[-1].decode("utf-8"))
    return None


class SystemLedger:
    """The durable ledger of tool calls outside a run: one JSON line per receipt, the same hash chain as Ledger.
    Append under an exclusive file lock (several processes share the data volume), re-reading the head each time, so
    the chain never forks; the line is fsync'd before the receipt counts. Any failure raises ReceiptNotPersisted."""

    run_id = SYSTEM_RUN_ID

    def __init__(self, path: str):
        self.path = path

    def add(self, kind, tool, ok, input=None, output=None, facts=None, task=None, agent=None, *, excerpt=True):
        import fcntl  # noqa: PLC0415
        import os  # noqa: PLC0415
        try:
            with _SYS_LOCK:
                fd = os.open(self.path, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX)
                    last = _last_line(self.path)
                    if last is not None and digest(last) != last.get("hash"):
                        raise LedgerBroken(f"system receipt chain broken at seq {last.get('seq')}")
                    seq, prev = (int(last["seq"]) + 1, last["hash"]) if last else (1, GENESIS)
                    rec = build(seq, SYSTEM_RUN_ID, prev, kind, tool, ok, input, output, facts, task, agent,
                                excerpt=excerpt)
                    os.write(fd, (json.dumps(rec, ensure_ascii=False) + "\n").encode("utf-8"))
                    os.fsync(fd)
                finally:
                    os.close(fd)
        except Exception as e:  # noqa: BLE001  unwritable, full, broken chain: the receipt does not exist
            raise ReceiptNotPersisted(f"{type(e).__name__}: {e}"[:200]) from e
        return MappingProxyType(dict(rec))

    def all(self) -> list[dict]:
        import os  # noqa: PLC0415
        if not os.path.exists(self.path):
            return []
        with open(self.path, encoding="utf-8") as f:
            return [json.loads(x) for x in f if x.strip()]

    def verify(self) -> tuple[bool, int | None]:
        try:
            Ledger(SYSTEM_RUN_ID, self.all())
        except LedgerBroken as e:
            return False, int(str(e).rsplit(" ", 1)[-1]) if str(e)[-1:].isdigit() else 1
        return True, None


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
