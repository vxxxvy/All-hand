"""The external side-effect ledger: a run chain never does the same external action twice.

A run that stops (restart, deploy, crash, kill -9, quota) is continued by another run (web "continue", the
auto-resumer, a Telegram relaunch). Its tasks that had not passed review run again, and their agents call the same
tools again. For reads that is harmless. For an external action (a message, a payment, an external write, filing an
owner approval) it is not: the email request is filed twice and, approved twice, sent twice.

Rule: before a guarded tool runs (side effect `message`, `money` or `write_external`), its intent is recorded under
key = sha256(chain | task | tool | n): the n-th call of this tool by this task, where `chain` is the first run of the
resume chain (every continuation shares it, and keeps the plan's task ids). The key is the action's place, not its
wording: a resumed agent rewrites the same email in other words, and that is still the same email. The input hash
is stored beside it, with one hash per input field (`in_fields`: hashes only, never values). Then:
- no row: record `started`, run it, record the outcome (`done` with its answer, `failed`, or `unknown`).
- `done` with the same input: the recorded answer is returned and nothing runs again (status "replayed").
- `done` with a different input (other recipient, amount, destination, or only other wording): it is NOT run again,
  and the recorded answer is NOT presented as the result of this call: status "replay_conflict". The answer is shown
  as the earlier action's, with the input fields that changed (material ones, such as recipient, amount or
  destination, named first), and the slot is marked for the owner's review (`review`, set once, durable).
- `failed` (the tool answered with a refusal/error: nothing was done): it may run again.
- `started` by a process that is gone, or `unknown` (timeout, exception, crash mid-call: it may or may not have
  happened): it is NOT run again. The agent is told the outcome is unknown and must report it for the owner to
  check. Never guess "it probably did not happen".
- once a slot of (chain, task, tool) is under review (a conflict or an unknown outcome), every later call of that
  tool by that task in the chain is held (status "held"): a resumed agent cannot reach the action through the next
  slot by calling it again. Nothing retries a reviewed slot automatically; only the owner decides.
- the ledger cannot be written: the action does not run (fail closed).

Storage: public.run_effects (migration 006) through PostgREST when configured and present, else a SQLite file next
to the vault on the data volume. Outside a run (CHAIN unset: ad-hoc calls) there is
nothing to guard. Approved mail.send requests set their own chain (admin.mail_request_chain, keyed by the request id)
and run inside a slot; ACTIVE names that slot so admin.gmail_send can refuse any send outside the ledger.
"""
from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import os
import re
import secrets
import socket
import sqlite3
import threading
import time

import httpx

from . import egress

from . import store as sb

GUARDED = ("message", "money", "write_external")
CHAIN: contextvars.ContextVar[str] = contextvars.ContextVar("agos_chain", default="")
SLOTS: contextvars.ContextVar[dict | None] = contextvars.ContextVar("agos_effect_slots", default=None)
_SLOT_LOCK = threading.Lock()
# The guarded slot that is running right now: (ledger key, tool name), set by tool_contract.run only after
# begin() said "run" (the intent is recorded) and only for the duration of that call. A send path that requires the
# ledger (admin.gmail_send) checks it, so no message leaves outside a recorded effect.
ACTIVE: contextvars.ContextVar[tuple[str, str] | None] = contextvars.ContextVar("agos_effect_active", default=None)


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
STATE = {"backend": None, "reason": "", "checked_at": 0.0, "replayed": 0, "in_doubt": 0, "conflicts": 0, "held": 0,
         "recorded": 0, "errors": 0}
COUNTERS = ("recorded", "replayed", "in_doubt", "conflicts", "held", "errors")
JSON_COLS = ("in_fields", "review")
# Input fields whose change makes it another action, not another wording: who receives it, how much, where it goes,
# what it targets. Matched on any segment of the field path (`payment.amount`, `to`, `chat_id`, ...). A tool may name
# more in `material_fields`. Any change still stops the replay; this only orders and labels what the owner sees.
MATERIAL = re.compile(
    r"^(to|cc|bcc|recipients?|receiver|email|phone|mobile|number|msisdn|chat(_?id)?|user(_?id)?|account|iban|"
    r"wallet|card|payee|beneficiary|amount|value|price|total|sum|fee|currency|quantity|qty|destination|dest|target|"
    r"url|uri|endpoint|host|path|file(name)?|repo|branch|bucket|table|channel|address|method|id|ids)$", re.I)
FIELD_DEPTH = 4
PROBE_TTL = 60.0
SCAN_PAGE = 1000  # rows asked per page by key_inventory (PostgREST db-max-rows may return fewer)


class LedgerUnavailable(RuntimeError):
    pass


def key(chain: str, task: str, tool: str, n: int) -> str:
    return hashlib.sha256(f"{chain}|{task}|{tool}|{n}".encode()).hexdigest()


# ------------------------------------------------------------------ keyed input hashes
# The ledger compares inputs by hash and never stores their values. A plain hash of a low-entropy value (an amount, a
# currency, a phone number) can be found by trying the candidates, so the ledger's hashes are HMAC-SHA256 under a
# durable secret key: without the key, a leaked ledger row does not let anyone test a guess.
# Key: derived from AGOS_BYOK_KEK (the vault's key, app/vault.subkey, own HKDF info) when it is set; else a random key
# in a 0600 file next to the vault (created once, atomically). KEY_ID (a hash of the key, not the key) is stored with
# the field hashes: if the key changes, hashes are not comparable and a different input is reported with unknown
# fields. Either way the direction is safe: a changed key can only turn a replay into a conflict, never the reverse.
MAC_INFO = b"agos-effects-hmac-v1"
KEY_FIELD = "__key"
_MAC: dict = {}


def mac_key_path() -> str:
    return os.path.join(os.path.dirname(sqlite_path()), "run_effects.hmac.key")


def _mac_key() -> tuple[bytes, str]:
    from . import ports  # noqa: PLC0415  the key authority is injected; absent: KeyAuthorityError (no ledger)
    kek = os.environ.get("AGOS_BYOK_KEK", "")
    if ports.key_authority().external():
        # The effects domain key from the keyring (data authority); the KEK is not used. It is fetched on every call,
        # never kept here: key_authority.domain_key applies the closure gate, reads the keyring entry, and caches the
        # unwrap for at most DOMAIN_CACHE_S, bound to the wrapped value. A process-lifetime copy here bypassed all
        # three (independent review of PR #504, F2).
        from . import ports  # noqa: PLC0415  the vault is injected (app/vault.py installs it)
        try:
            k = ports.vault().subkey(MAC_INFO)
        except ports.VaultError as e:  # authority unreachable or gate closed: no ledger rather than an unkeyed one
            raise LedgerUnavailable("effects hmac key unavailable") from e
        return k, hashlib.sha256(b"agos-effects-key-id|" + k).hexdigest()[:12]
    else:
        src = "kek:" + hashlib.sha256(kek.encode()).hexdigest()[:12] if len(kek) >= 32 else "file:" + mac_key_path()
    if _MAC.get("src") != src:
        if src.startswith("kek:"):
            from . import ports  # noqa: PLC0415
            try:
                k = ports.vault().subkey(MAC_INFO)
            except ports.VaultError as e:  # authority unreachable: no ledger rather than an unkeyed one
                raise LedgerUnavailable("effects hmac key unavailable") from e
        else:
            k = _key_file(mac_key_path())
        _MAC.update(src=src, key=k, id=hashlib.sha256(b"agos-effects-key-id|" + k).hexdigest()[:12])
    return _MAC["key"], _MAC["id"]


def _key_file(path: str) -> bytes:
    try:
        with open(path, "rb") as f:
            k = f.read()
        if len(k) >= 32:
            return k
    except FileNotFoundError:
        pass
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    k = secrets.token_bytes(32)
    try:  # O_EXCL: two processes starting together end up with one key
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(k)
            f.flush()
            os.fsync(f.fileno())
        return k
    except FileExistsError:
        with open(path, "rb") as f:
            k = f.read()
        if len(k) < 32:
            raise LedgerUnavailable("effects hmac key file is damaged")
        return k


def mac(x) -> str:
    import hmac  # noqa: PLC0415
    try:
        s = x if isinstance(x, str) else json.dumps(x, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                                                     default=str)
    except (TypeError, ValueError):
        s = str(x)
    return hmac.new(_mac_key()[0], s.encode("utf-8", "replace"), hashlib.sha256).hexdigest()[:32]


def fields(args, prefix: str = "", depth: int = 0) -> dict:
    """{field path: keyed hash} of an input (nested objects to FIELD_DEPTH, lists and scalars hashed whole), with the
    id of the key under KEY_FIELD."""
    out = _fields(args, prefix, depth)
    if not prefix:
        out[KEY_FIELD] = _mac_key()[1]
    return out


def _fields(args, prefix: str, depth: int) -> dict:
    if isinstance(args, dict) and depth < FIELD_DEPTH:
        out: dict = {}
        for k, v in args.items():
            out.update(_fields(v, f"{prefix}.{k}" if prefix else str(k), depth + 1))
        return out or {prefix or "": mac(args)}
    return {prefix or "": mac(args)}


def material(spec, path: str) -> bool:
    if path in (getattr(spec, "material_fields", None) or ()):
        return True
    return any(MATERIAL.match(seg) for seg in re.split(r"[.\[\]]+", path) if seg)


def diff(spec, old: dict | None, new: dict | None) -> dict:
    """Which input fields differ between the recorded action and this call (names only, no values)."""
    if not old or not new or old.get(KEY_FIELD) != new.get(KEY_FIELD):
        # recorded before per-field hashes, or under another key: the input differs, which fields is not known
        return {"changed": ["?"], "material": ["?"], "known": False}
    old, new = {k: v for k, v in old.items() if k != KEY_FIELD}, {k: v for k, v in new.items() if k != KEY_FIELD}
    changed = sorted(k for k in set(old) | set(new) if old.get(k) != new.get(k))
    return {"changed": changed, "material": [k for k in changed if material(spec, k)], "known": True}


async def unfiled_reviews(limit: int = 100) -> list[dict]:
    """Slots marked for review whose owner's request is not recorded on them yet (the process stopped, or the
    request could not be filed, between the mark and the request)."""
    return await (await backend()).unfiled(limit)


async def note_review(k: str, req: str) -> bool:
    """Record on the slot's review mark which AGOS Request carries it (set once)."""
    return await (await backend()).note_review(k, req)


def guarded(spec) -> bool:
    return bool(CHAIN.get()) and getattr(spec, "side_effect", "") in GUARDED


def _iso(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def _iso_us(t: float) -> str:  # ordered to the microsecond: the order of the guard's decisions
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + f".{int(t % 1 * 1e6):06d}Z"


BEGIN_HOOK = None  # tests only: called inside the SQLite critical section with its decision


# ------------------------------------------------------------------ backends
def sqlite_path() -> str:
    return os.environ.get("AGOS_EFFECTS_PATH") or os.path.join(
        os.path.dirname(os.environ.get("AGOS_VAULT_PATH", "/data/vault/vault.json")), "run_effects.sqlite3")


class SqliteLedger:
    name = "sqlite"
    DDL = ("create table if not exists run_effects (key text primary key, chain text not null, run_id text not null, "
           "task text, tool text not null, side_effect text not null, status text not null, holder text not null "
           "default '', in_sha text, in_fields text, review text, result text, attempts int not null default 1, "
           "created_at text not null, updated_at text not null)")
    ADDED = ("in_fields", "review")  # columns a ledger file written by an earlier version lacks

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
                    have = {r[1] for r in c.execute("pragma table_info(run_effects)")}
                    for col in self.ADDED:
                        if col not in have:
                            c.execute(f"alter table run_effects add column {col} text")
                    out = fn(c)
                    c.commit()
                    return out
                finally:
                    c.close()
        return asyncio.to_thread(go)

    @staticmethod
    def _enc(row: dict) -> list:
        return [json.dumps(v, ensure_ascii=False, sort_keys=True) if k in JSON_COLS and v is not None else v
                for k, v in row.items()]

    @staticmethod
    def _dec(r) -> dict:
        d = dict(r)
        for col in JSON_COLS:
            if isinstance(d.get(col), str):
                try:
                    d[col] = json.loads(d[col])
                except ValueError:
                    d[col] = None
        return d

    async def insert(self, row: dict) -> bool:
        cols = ",".join(row)
        return await self._do(lambda c: c.execute(
            f"insert or ignore into run_effects ({cols}) values ({','.join('?' * len(row))})",
            self._enc(row)).rowcount == 1)

    async def get(self, k: str) -> dict | None:
        def fn(c):
            r = c.execute("select * from run_effects where key = ?", (k,)).fetchone()
            return self._dec(r) if r else None
        return await self._do(fn)

    async def update(self, k: str, expect: str | None, changes: dict, unset: str = "") -> bool:
        """`expect`: only if the status is still that; `unset`: only if that column is still null (set once)."""
        sets = ",".join(f"{c} = ?" for c in changes)
        where, args = "key = ?", [*self._enc(changes), k]
        if expect:
            where, args = where + " and status = ?", args + [expect]
        if unset:
            assert unset in JSON_COLS
            where += f" and {unset} is null"
        return await self._do(lambda c: c.execute(f"update run_effects set {sets} where {where}", args).rowcount == 1)

    async def begin(self, p: dict) -> dict:
        """The guard's decision in one write transaction (BEGIN IMMEDIATE: SQLite's single writer lock, across
        threads and processes): the same steps, in the same order, as public.run_effects_begin (migration 006)."""
        def go():
            with self._lock:
                os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
                c = sqlite3.connect(self.path, timeout=30, isolation_level=None)
                try:
                    c.row_factory = sqlite3.Row
                    c.execute("pragma journal_mode=wal")
                    c.execute("pragma synchronous=full")
                    c.execute("pragma busy_timeout=30000")
                    c.execute(self.DDL)
                    have = {r[1] for r in c.execute("pragma table_info(run_effects)")}
                    for col in self.ADDED:
                        if col not in have:
                            c.execute(f"alter table run_effects add column {col} text")
                    c.execute("begin immediate")
                    try:
                        out = self._decide(c, p)
                        if BEGIN_HOOK:  # tests: stop inside the critical section
                            BEGIN_HOOK(out)
                        c.execute("commit")
                        return out
                    except BaseException:
                        c.execute("rollback")
                        raise
                finally:
                    c.close()
        return await asyncio.to_thread(go)

    def _decide(self, c, p: dict) -> dict:
        k, t = p["key"], _iso_us(time.time())
        other = c.execute("select * from run_effects where chain = ? and coalesce(task, '') = ? and tool = ? and "
                          "review is not null and key <> ? order by created_at limit 1",
                          (p["chain"], p.get("task") or "", p["tool"], k)).fetchone()
        if other:
            return {"state": "held", "row": self._dec(other)}
        row = {"key": k, "chain": p["chain"], "run_id": p["run_id"], "task": p.get("task"), "tool": p["tool"],
               "side_effect": p["side_effect"], "status": "started", "holder": p["holder"], "in_sha": p["in_sha"],
               "in_fields": p.get("in_fields"), "attempts": 1, "created_at": t, "updated_at": t}
        if c.execute(f"insert or ignore into run_effects ({','.join(row)}) values ({','.join('?' * len(row))})",
                     self._enc(row)).rowcount == 1:
            return {"state": "run", "at": t}
        old = self._dec(c.execute("select * from run_effects where key = ?", (k,)).fetchone())
        if old["status"] == "done" and old.get("in_sha") == p["in_sha"] and not old.get("review"):
            return {"state": "done", "row": old}
        if old["status"] == "failed":
            c.execute("update run_effects set status = 'started', holder = ?, run_id = ?, in_sha = ?, in_fields = ?, "
                      "attempts = attempts + 1, updated_at = ? where key = ?",
                      (p["holder"], p["run_id"], p["in_sha"], self._enc({"in_fields": p.get("in_fields")})[0], t, k))
            return {"state": "run", "at": t}
        if old["status"] == "started" and old.get("holder") != p["holder"]:
            c.execute("update run_effects set status = 'unknown', updated_at = ? where key = ?", (t, k))
            old["status"] = "unknown"
        first = not old.get("review")
        mark = old.get("review") or {"kind": "replay_conflict" if old["status"] == "done" else "in_doubt", "at": t,
                                     "run_id": p["run_id"], "in_sha": p["in_sha"], "in_fields": p.get("in_fields")}
        if first:
            c.execute("update run_effects set review = ?, updated_at = ? where key = ?",
                      (json.dumps(mark, sort_keys=True), t, k))
        return {"state": "conflict" if old["status"] == "done" else "in_doubt", "row": old, "first": first,
                "review": mark}

    async def chain(self, chain: str) -> list[dict]:
        return await self._do(lambda c: [self._dec(r) for r in c.execute(
            "select * from run_effects where chain = ? order by created_at", (chain,)).fetchall()])

    async def unfiled(self, limit: int = 100) -> list[dict]:
        return await self._do(lambda c: [self._dec(r) for r in c.execute(
            "select * from run_effects where review is not null and json_extract(review, '$.req') is null "
            "order by created_at limit ?", (limit,)).fetchall()])

    async def note_review(self, k: str, req: str) -> bool:
        return await self._do(lambda c: c.execute(
            "update run_effects set review = json_set(review, '$.req', ?) where key = ? and review is not null "
            "and json_extract(review, '$.req') is null", (req, k)).rowcount == 1)


class PostgrestLedger:
    name = "postgres"

    def _h(self, prefer: str = "return=representation") -> dict:
        return {"apikey": sb.KEY, "Authorization": f"Bearer {sb.KEY}", "Content-Type": "application/json",
                "Prefer": prefer}

    async def _req(self, method: str, params: dict | None = None, json_body=None, prefer: str = "return=representation"):
        async with egress.infra_client(timeout=10) as c:
            r = await c.request(method, f"{sb.URL}/rest/v1/run_effects", params=params, json=json_body,
                                headers=self._h(prefer))
        if r.status_code >= 300:
            raise LedgerUnavailable(f"run_effects {method}: {r.status_code} {r.text[:200]}")
        return r

    async def probe(self) -> tuple[bool, str]:
        try:
            async with egress.infra_client(timeout=10) as c:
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

    async def update(self, k: str, expect: str | None, changes: dict, unset: str = "") -> bool:
        params = {"key": f"eq.{k}"}
        if expect:
            params["status"] = f"eq.{expect}"
        if unset:
            assert unset in JSON_COLS
            params[unset] = "is.null"
        return bool((await self._req("PATCH", params, changes)).json())

    async def begin(self, p: dict) -> dict:
        """public.run_effects_begin (migration 006): one transaction under an advisory lock on (chain, task, tool)."""
        async with egress.infra_client(timeout=30) as c:
            r = await c.post(f"{sb.URL}/rest/v1/rpc/run_effects_begin", json={"p": p}, headers=self._h())
        if r.status_code >= 300:
            raise LedgerUnavailable(f"run_effects_begin: {r.status_code} {r.text[:200]}")
        return r.json()

    async def chain(self, chain: str) -> list[dict]:
        return (await self._req("GET", {"chain": f"eq.{chain}", "select": "*", "order": "created_at"})).json()

    async def unfiled(self, limit: int = 100) -> list[dict]:
        return (await self._req("GET", {"review": "not.is.null", "review->>req": "is.null", "select": "*",
                                        "order": "created_at", "limit": str(limit)})).json()

    async def note_review(self, k: str, req: str) -> bool:
        row = await self.get(k)
        if not row or not row.get("review") or row["review"].get("req"):
            return False
        return bool((await self._req("PATCH", {"key": f"eq.{k}", "review->>req": "is.null"},
                                     {"review": {**row["review"], "req": req}})).json())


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
    STATE.update(backend=None, reason="", checked_at=0.0, **{k: 0 for k in COUNTERS})


# ------------------------------------------------------------------ the guard
async def begin(spec, in_sha: str, run_id: str, task: str, n: int = 1, args=None) -> dict:
    """What to do with the n-th call (1-based) of a guarded tool by this task in this run chain:
    {"state": "run", "key"}: go ahead, then call finish().
    {"state": "done", "result"}: replay; the same input already acted, its recorded answer stands for this call.
    {"state": "conflict", "row", "diff", "first"}: this slot already acted with another input. Do not run; the
        recorded answer is the earlier action's, not this call's. `first`: this call marked the slot for review (file
        the owner's review once).
    {"state": "in_doubt", "row", "diff", "first"}: started before and the outcome is unknown. Do not run.
    {"state": "held", "row"}: another slot of this tool and task is under review. Do not run.
    Raises LedgerUnavailable: do not run.

    The decision is one atomic step per (chain, task, tool) in the backend (public.run_effects_begin / one SQLite
    write transaction): checking that no slot is under review, registering this slot and marking a slot for review
    cannot interleave with another call of the same tool by the same task in the chain.
    `in_sha` is the input hash of the usage log; the ledger keeps its own keyed hash (mac) of the input."""
    chain = CHAIN.get()
    k = key(chain, task or "", spec.name, n)
    b = await backend()
    new_fields = fields(args) if args is not None else None
    lin = mac(args) if args is not None else in_sha
    p = {"key": k, "chain": chain[:64], "run_id": (run_id or chain)[:64], "task": (task or "")[:64],
         "tool": spec.name[:200], "side_effect": spec.side_effect, "holder": HOLDER, "in_sha": lin,
         "in_fields": new_fields}
    out = await b.begin(p)
    st = out.get("state")
    if st == "run":
        return {"state": "run", "key": k}
    old = out.get("row") or {}
    for col in JSON_COLS:  # PostgREST returns jsonb parsed; a SQLite row is decoded by its backend
        if isinstance(old.get(col), str):
            try:
                old[col] = json.loads(old[col])
            except ValueError:
                old[col] = None
    if st == "done":
        STATE["replayed"] += 1
        return {"state": "done", "key": k, "result": old.get("result") or ""}
    if st == "held":
        STATE["held"] += 1
        return {"state": "held", "key": k, "row": old}
    if st not in ("conflict", "in_doubt"):
        raise LedgerUnavailable(f"unexpected ledger decision {st!r}")
    STATE["conflicts" if st == "conflict" else "in_doubt"] += 1
    d = diff(spec, old.get("in_fields"), new_fields) if old.get("in_sha") != lin else \
        {"changed": [], "material": [], "known": True}
    return {"state": st, "key": k, "row": old, "diff": d, "first": bool(out.get("first")),
            "review": out.get("review") or {}}


async def finish(k: str, status: str, text: str) -> None:
    """status from tool_contract: ok/pending -> done; an answered error -> failed; timeout/exception -> unknown."""
    final = {"ok": "done", "pending": "done", "error": "failed", "invalid_output": "failed"}.get(status, "unknown")
    b = await backend()
    await b.update(k, None, {"status": final, "result": (text or "")[:RESULT_MAX], "updated_at": _iso(time.time())})
    STATE["recorded"] += 1


async def reconcile_done(k: str, text: str) -> bool:
    """Owner reconciliation of an unknown outcome (admin.reconcile_request): proof found afterwards (for mail: the one
    verified sent message by its Message-ID) turns the row into done with that receipt. Only from unknown or started:
    a done or failed row is never rewritten. Nothing runs again. Returns whether the row changed."""
    b = await backend()
    ch = {"status": "done", "result": (text or "")[:RESULT_MAX], "updated_at": _iso(time.time())}
    return await b.update(k, "unknown", ch) or await b.update(k, "started", ch)


async def row(k: str) -> dict | None:
    return await (await backend()).get(k)


async def chain_effects(chain: str) -> list[dict]:
    return await (await backend()).chain(chain)


def health() -> dict:
    return {"backend": STATE["backend"] or "unchecked", "reason": STATE["reason"],
            **{k: STATE[k] for k in COUNTERS}}


# ------------------------------------------------------------------ key inventory (app/key_migration.py)
# The input-MAC key is not a ciphertext: rows are not "re-encrypted". Its id (KEY_FIELD in in_fields) tells which
# key computed a row's hashes. After the move to the external domain key, a row hashed under the legacy KEK-derived
# key can no longer be compared: the same input would be reported as a replay_conflict (status done) or stay
# in_doubt (started/unknown). The direction is safe (never a false replay) but these rows need the owner's
# decision, so they are counted here, never hidden, and they block closing the window until acknowledged/settled.
def _key_id(k: bytes | None) -> str | None:
    return hashlib.sha256(b"agos-effects-key-id|" + k).hexdigest()[:12] if k else None


def _row_key(row: dict) -> str | None:
    f = row.get("in_fields")
    if isinstance(f, str):
        try:
            f = json.loads(f)
        except ValueError:
            return None
    return (f or {}).get(KEY_FIELD) if isinstance(f, dict) else None


def classify_rows(rows: list[dict]) -> dict:
    from . import ports  # noqa: PLC0415
    ka = ports.key_authority()
    cur = _key_id(ka.domain_key(MAC_INFO, create=False)) if ka.external() else None
    old = _key_id(ka.legacy_subkey(MAC_INFO))
    out = {"rows": 0, "current": 0, "legacy_failed": 0, "legacy_done_replay_conflict": [],
           "legacy_needs_settlement": [], "other_key": 0, "no_key": 0}
    for r in rows:
        out["rows"] += 1
        kid = _row_key(r)
        if kid is None:
            out["no_key"] += 1  # written before per-field hashes existed: never comparable, already in_doubt
            continue
        if cur is not None and kid == cur:
            out["current"] += 1
            continue
        if old is not None and kid != old:
            out["other_key"] += 1  # e.g. the random file key of an instance without KEK: unrelated to the KEK
            continue
        # legacy (or, with the window closed, not provably anything else: counted as legacy, fail closed)
        if r.get("status") == "failed":
            out["legacy_failed"] += 1  # re-run allowed regardless of the key: no decision needed
        elif r.get("status") == "done" and not r.get("review"):
            out["legacy_done_replay_conflict"].append(r["key"])
        else:
            out["legacy_needs_settlement"].append(r["key"])
    return out


async def key_inventory() -> dict:
    """Read-only: the Postgres ledger through PostgREST (GET only) when configured, read with a proof of
    completeness (key_authority.pgrest_scan: keyset pages, Content-Range counts; anything short of proven is
    "incomplete", a blocker), and an in-memory image of the SQLite ledger file when it exists. No DDL, no file, no
    row is written."""
    from . import ports  # noqa: PLC0415
    key_authority = ports.key_authority()  # injected (app/key_authority.py); absent: KeyAuthorityError
    rows, out = [], {}
    if sb.enabled():
        async def req(params, prefer):
            return await _PG._req("GET", params, prefer=prefer)

        async def fingerprint():
            async with egress.infra_client(timeout=key_authority.fp_timeout()) as c:
                return await c.get(f"{sb.URL}/rest/v1/rpc/agos_scan_fingerprint", headers=_PG._h(),
                                   params={"p_table": "run_effects"})
        try:
            got, out["postgres_read"] = await key_authority.pgrest_scan(req, "key,status,in_fields,review",
                                                                        pk="key", page=SCAN_PAGE,
                                                                        fingerprint=fingerprint, table="run_effects")
            rows += got
            out["postgres"] = "ok"
        except key_authority.IncompleteRead as e:
            out["postgres"] = "incomplete"  # fails closed: a blocker; the rows of a partial read are not counted
            out["postgres_error"] = f"incomplete_read: {e}"
        except (LedgerUnavailable, httpx.HTTPError) as e:
            # review F1: a 404/"table not found" is never "nothing to inventory" while the store is enabled: a
            # blocker like any other failure (no substring guess on the error text)
            out["postgres"] = "error"
            out["postgres_error"] = type(e).__name__
    c, why = key_authority.sqlite_image(sqlite_path())
    out["sqlite"] = why
    if c is not None:
        try:
            c.row_factory = sqlite3.Row
            have = {r[1] for r in c.execute("pragma table_info(run_effects)")}
            cols = ["key", "status"] + [x for x in ("in_fields", "review") if x in have]
            if have:
                rows += [dict(r) for r in c.execute(f"select {', '.join(cols)} from run_effects")]
        except sqlite3.DatabaseError:
            out["sqlite"] = "unreadable"
        finally:
            c.close()
    out.update(classify_rows(rows))
    return out
