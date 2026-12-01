"""The external side-effect ledger: a run chain never does the same external action twice.

A run that stops (restart, deploy, crash, kill -9, quota) is continued by another run (web "continue", the
auto-resumer, a Telegram relaunch). Its tasks that had not passed review run again, and their agents call the same
tools again. For reads that is harmless. For an external action (a message, a payment, an external write, filing an
owner approval) it is not: the email request is filed twice and, approved twice, sent twice.

Rule: before a guarded tool runs (side effect `message`, `money` or `write_external`), its intent is recorded under
key = sha256(chain | task | tool | n): the n-th call of this tool by this task, where `chain` is the first run of the
resume chain (every continuation shares it, and keeps the plan's task ids). The key is the action's place, not its
wording: a resumed agent rewrites the same email in other words, and that is still the same email. The input hash
is stored beside it; a replay for a different input says so. Then:
- no row: record `started`, run it, record the outcome (`done` with its answer, `failed`, or `unknown`).
- `done`: the recorded answer is returned and nothing runs again (status "replayed" in the usage log).
- `failed` (the tool answered with a refusal/error: nothing was done): it may run again.
- `started` by a process that is gone, or `unknown` (timeout, exception, crash mid-call: it may or may not have
  happened): it is NOT run again. The agent is told the outcome is unknown and must report it for the owner to
  check. Never guess "it probably did not happen".
- the ledger cannot be written: the action does not run (fail closed).

Storage: public.run_effects (migration 006) through PostgREST when configured and present, else a SQLite file next
to the vault on the data volume. Outside a run (CHAIN unset: approvals executed by the owner, ad-hoc calls) there is
nothing to guard: approvals are already claimed once by app/approvals.py.
"""
from __future__ import annotations

import asyncio
import contextvars
import hashlib
import os
import secrets
import socket
import sqlite3
import threading
import time

import httpx

from . import store as sb

GUARDED = ("message", "money", "write_external")
CHAIN: contextvars.ContextVar[str] = contextvars.ContextVar("agos_chain", default="")
SLOTS: contextvars.ContextVar[dict | None] = contextvars.ContextVar("agos_effect_slots", default=None)
_SLOT_LOCK = threading.Lock()


def start(chain: str) -> None:
    """At the start of every launch of a run (fresh, resumed or relaunched): its guarded calls are numbered from 1
    again, so they line up with the calls of the earlier attempts of the same chain."""
    CHAIN.set(chain)
    SLOTS.set({})


def next_slot(task: str, tool: str) -> int:
    slots = SLOTS.get()
    if slots is None:
        slots = {}
        SLOTS.set(slots)
    with _SLOT_LOCK:
        slots[(task, tool)] = slots.get((task, tool), 0) + 1
        return slots[(task, tool)]
HOLDER = f"{socket.gethostname()}:{os.getpid()}:{secrets.token_hex(4)}"
RESULT_MAX = 8000
STATE = {"backend": None, "reason": "", "checked_at": 0.0, "replayed": 0, "in_doubt": 0, "recorded": 0, "errors": 0}
PROBE_TTL = 60.0


class LedgerUnavailable(RuntimeError):
    pass


def key(chain: str, task: str, tool: str, n: int) -> str:
    return hashlib.sha256(f"{chain}|{task}|{tool}|{n}".encode()).hexdigest()


def guarded(spec) -> bool:
    return bool(CHAIN.get()) and getattr(spec, "side_effect", "") in GUARDED


def _iso(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


# ------------------------------------------------------------------ backends
def sqlite_path() -> str:
    return os.environ.get("AGOS_EFFECTS_PATH") or os.path.join(
        os.path.dirname(os.environ.get("AGOS_VAULT_PATH", "/data/vault/vault.json")), "run_effects.sqlite3")


class SqliteLedger:
    name = "sqlite"
    DDL = ("create table if not exists run_effects (key text primary key, chain text not null, run_id text not null, "
           "task text, tool text not null, side_effect text not null, status text not null, holder text not null "
           "default '', in_sha text, result text, attempts int not null default 1, created_at text not null, updated_at text not null)")

    def __init__(self, path: str):
        self.path, self._lock = path, threading.Lock()

    def _do(self, fn):
        def go():
            with self._lock:
                os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
                c = sqlite3.connect(self.path, timeout=10)
                try:
                    c.row_factory = sqlite3.Row
                    c.execute("pragma journal_mode=wal")
                    c.execute("pragma synchronous=full")  # a recorded intent survives a power cut
                    c.execute(self.DDL)
                    out = fn(c)
                    c.commit()
                    return out
                finally:
                    c.close()
        return asyncio.to_thread(go)

    async def insert(self, row: dict) -> bool:
        cols = ",".join(row)
        return await self._do(lambda c: c.execute(
            f"insert or ignore into run_effects ({cols}) values ({','.join('?' * len(row))})",
            list(row.values())).rowcount == 1)

    async def get(self, k: str) -> dict | None:
        def fn(c):
            r = c.execute("select * from run_effects where key = ?", (k,)).fetchone()
            return dict(r) if r else None
        return await self._do(fn)

    async def update(self, k: str, expect: str | None, changes: dict) -> bool:
        sets = ",".join(f"{c} = ?" for c in changes)
        where, args = "key = ?", [*changes.values(), k]
        if expect:
            where, args = where + " and status = ?", args + [expect]
        return await self._do(lambda c: c.execute(f"update run_effects set {sets} where {where}", args).rowcount == 1)

    async def chain(self, chain: str) -> list[dict]:
        return await self._do(lambda c: [dict(r) for r in c.execute(
            "select * from run_effects where chain = ? order by created_at", (chain,)).fetchall()])


class PostgrestLedger:
    name = "postgres"

    def _h(self, prefer: str = "return=representation") -> dict:
        return {"apikey": sb.KEY, "Authorization": f"Bearer {sb.KEY}", "Content-Type": "application/json",
                "Prefer": prefer}

    async def _req(self, method: str, params: dict | None = None, json_body=None, prefer: str = "return=representation"):
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.request(method, f"{sb.URL}/rest/v1/run_effects", params=params, json=json_body,
                                headers=self._h(prefer))
        if r.status_code >= 300:
            raise LedgerUnavailable(f"run_effects {method}: {r.status_code} {r.text[:200]}")
        return r

    async def probe(self) -> tuple[bool, str]:
        try:
            async with httpx.AsyncClient(timeout=10) as c:
                r = await c.get(f"{sb.URL}/rest/v1/run_effects", params={"select": "key", "limit": "1"},
                                headers=self._h())
        except httpx.HTTPError as e:
            return False, f"unreachable: {type(e).__name__}"
        if r.status_code == 200:
            return True, ""
        if r.status_code == 404 or "42P01" in r.text or "PGRST205" in r.text:
            return False, "migration_006_not_applied"
        return False, f"http_{r.status_code}"

    async def insert(self, row: dict) -> bool:
        r = await self._req("POST", {"on_conflict": "key"}, row, prefer="resolution=ignore-duplicates,return=representation")
        return bool(r.json())

    async def get(self, k: str) -> dict | None:
        rows = (await self._req("GET", {"key": f"eq.{k}", "select": "*"})).json()
        return rows[0] if rows else None

    async def update(self, k: str, expect: str | None, changes: dict) -> bool:
        params = {"key": f"eq.{k}"}
        if expect:
            params["status"] = f"eq.{expect}"
        return bool((await self._req("PATCH", params, changes)).json())

    async def chain(self, chain: str) -> list[dict]:
        return (await self._req("GET", {"chain": f"eq.{chain}", "select": "*", "order": "created_at"})).json()


_PG, _SQLITE = PostgrestLedger(), None


async def backend():
    """Postgres when configured and migrated (re-checked every PROBE_TTL), else the SQLite file."""
    global _SQLITE
    if sb.enabled():
        now = time.time()
        if STATE["backend"] != "postgres" or now - STATE["checked_at"] > PROBE_TTL:
            ok, why = await _PG.probe()
            STATE.update(checked_at=now, reason=why)
            if ok:
                STATE["backend"] = "postgres"
                return _PG
            if why != "migration_006_not_applied":  # the database is configured but not answering: fail closed
                STATE["backend"] = None
                raise LedgerUnavailable(why)
        elif STATE["backend"] == "postgres":
            return _PG
    if _SQLITE is None or _SQLITE.path != sqlite_path():
        _SQLITE = SqliteLedger(sqlite_path())
    STATE["backend"] = "sqlite"
    return _SQLITE


def reset() -> None:
    global _SQLITE
    _SQLITE = None
    STATE.update(backend=None, reason="", checked_at=0.0, replayed=0, in_doubt=0, recorded=0, errors=0)


# ------------------------------------------------------------------ the guard
async def begin(spec, in_sha: str, run_id: str, task: str, n: int = 1) -> dict:
    """{"state": "run", "key"} (go ahead, then call finish) | {"state": "done", "result", "same_input"} (replay) |
    {"state": "in_doubt", "row"} (do not run). Raises LedgerUnavailable: do not run.
    `n`: this is the n-th call of the tool by this task in this run (1-based)."""
    chain = CHAIN.get()
    k = key(chain, task or "", spec.name, n)
    b = await backend()
    t = _iso(time.time())
    row = {"key": k, "chain": chain[:64], "run_id": (run_id or chain)[:64], "task": (task or "")[:64],
           "tool": spec.name[:200], "side_effect": spec.side_effect, "status": "started", "holder": HOLDER,
           "in_sha": in_sha, "result": None, "attempts": 1, "created_at": t, "updated_at": t}
    for _ in range(3):
        if await b.insert(row):
            return {"state": "run", "key": k}
        old = await b.get(k)
        if old is None:
            continue
        if old["status"] == "done":
            STATE["replayed"] += 1
            return {"state": "done", "key": k, "result": old.get("result") or "",
                    "same_input": old.get("in_sha") == in_sha}
        if old["status"] == "failed":  # it answered "no" last time: nothing was done, it may run again
            if await b.update(k, "failed", {"status": "started", "holder": HOLDER, "run_id": row["run_id"],
                                            "in_sha": in_sha, "attempts": int(old.get("attempts") or 1) + 1, "updated_at": t}):
                return {"state": "run", "key": k}
            continue
        if old["status"] == "started" and old.get("holder") != HOLDER:
            # started by a process that is no longer the one asking: it died mid-call, or another live process is
            # running it right now. Either way the outcome is not known here; never run it a second time.
            await b.update(k, "started", {"status": "unknown", "updated_at": t})
        STATE["in_doubt"] += 1
        return {"state": "in_doubt", "key": k, "row": old}
    raise LedgerUnavailable("ledger row kept changing")


async def finish(k: str, status: str, text: str) -> None:
    """status from tool_contract: ok/pending -> done; an answered error -> failed; timeout/exception -> unknown."""
    final = {"ok": "done", "pending": "done", "error": "failed", "invalid_output": "failed"}.get(status, "unknown")
    b = await backend()
    await b.update(k, None, {"status": final, "result": (text or "")[:RESULT_MAX], "updated_at": _iso(time.time())})
    STATE["recorded"] += 1


async def chain_effects(chain: str) -> list[dict]:
    return await (await backend()).chain(chain)


def health() -> dict:
    return {"backend": STATE["backend"] or "unchecked", "reason": STATE["reason"],
            **{k: STATE[k] for k in ("recorded", "replayed", "in_doubt", "errors")}}
