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


class Ledger:
    """Append-only. add() returns a read-only view; export() returns plain copies for storage."""

    def __init__(self, run_id: str, stored: list | None = None, *, mac_key=None):
        """mac_key: None (unkeyed run ledger), raw key bytes (local HMAC), or a signer object with
        mac(msg) -> str and verify(msg, tag) -> bool (app/key_authority.py: the external integrity authority)."""
        self.run_id = run_id
        if isinstance(mac_key, (bytes, bytearray)):
            from .key_authority import LocalIntegrity  # noqa: PLC0415
            mac_key = LocalIntegrity(bytes(mac_key))
        self._mac_key = mac_key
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
            task: str | None = None, agent: str | None = None) -> MappingProxyType:
        i_text, o_text = _text(input if input is not None else ""), _text(output if output is not None else "")
        limit = EXCERPT.get(tool or "", DEFAULT_EXCERPT)
        rec = {"seq": len(self._items) + 1, "run_id": self.run_id,
               "task": task if task is not None else TASK.get(), "agent": agent if agent is not None else AGENT.get(),
               "kind": kind, "tool": tool, "ok": bool(ok),
               "input_sha256": _sha(i_text), "output_sha256": _sha(o_text),
               "input": _mask(i_text[:INPUT_EXCERPT]), "output": _mask(o_text[:limit]),
               "facts": json.loads(_canon(facts or {})), "at": round(time.time(), 3), "prev": self.head}
        rec["hash"] = digest(rec)
        if self._mac_key:
            rec["mac"] = self._mac(rec["hash"])
        rec["id"] = f"R{rec['seq']:04d}-{rec['hash'][:8]}"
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
    """Append to the run's ledger when one is active (no ledger: nothing to record, e.g. unit tests of a tool)."""
    led = LEDGER.get()
    return led.add(kind, tool, ok, input, output, facts) if led is not None else None
