"""Persistent Telegram state: what the owner's chat is waiting for, outside the life of any process or agent.

Why: app/telegram.py kept pairing codes, seen update ids, pending conversations, agent questions and run watchers in
process memory. A restart lost all of it: a redelivered update could start the same task twice, the owner's answer to
a pending question became a new task, and an approval pressed after a restart was dropped. Here every such item is a
row in one table, written before the bot acknowledges anything, and read back after a restart.

Where
- Production: table public.telegram_state in the same Postgres the app already uses for runs and memories, through the
  same PostgREST endpoint (SUPABASE_URL / SUPABASE_SERVICE_KEY, see app/store.py). Created by
  migrations/003_telegram_state.sql (rollback: 003_telegram_state.down.sql).
- No database configured (development, tests), or the table does not exist yet (migration not applied): the same rows
  in a SQLite file next to the vault (AGOS_TG_STATE_PATH, default /data/vault/telegram_state.sqlite3, mode 600). Still
  on disk and transactional; never process memory. /health reports which backend is used and why.
- Database unreachable (network, 5xx): Unavailable is raised. Callers fail closed (the webhook answers 503, so
  Telegram delivers the update again later); nothing is switched to another store in the middle of an outage.

Atomicity: every state change is one conditional statement (INSERT that fails on an existing key, UPDATE ... WHERE
status/rev still match ... RETURNING). Two concurrent answers to one question: exactly one wins.

Secrets: no row holds a secret, password or OTP. A secret handed over with /secret goes to the vault; its pending row
holds only the name. The owner's free-text answers are sealed (AES-256-GCM, key derived from AGOS_BYOK_KEK with its
own HKDF info, the row key bound as associated data) and stored only as ciphertext.

Isolation: every read and write that belongs to a conversation is filtered by the owner (hash) and, where it applies,
the chat id. A row of one owner is never returned to, or changed by, another.

Retention: open rows past their expiry become "expired" (kept). Only dedupe tokens (kind update), consumed pairing
codes and closed pending pointers are deleted after their retention. Agent questions, plan decisions, clarification
decisions and result deliveries are evidence of a run and are never deleted here.
"""
from __future__ import annotations

import asyncio
import base64
import datetime as dt
import hashlib
import json
import os
import secrets
import sqlite3
import threading
import time

import httpx

TABLE = "telegram_state"
KINDS = ("update", "pair", "pending", "ask", "plan", "clarify", "watch")
COLS = ("key", "kind", "owner", "chat_id", "run_id", "status", "payload", "sealed", "rev",
        "created_at", "updated_at", "expires_at")
UPDATE_TTL = 7 * 86400  # Telegram retries an update for at most 24 hours; the dedupe token lives a week
KEEP_CLOSED = 7 * 86400  # closed pending pointers / used pairing codes are deleted after this
EVIDENCE_TTL = 400 * 86400  # rows kept as evidence get a far expiry only so "open" ones end as "expired"
KEY_INFO = b"agos-telegram-state-v1"
OPEN = "open"
TRANSPORT: httpx.AsyncBaseTransport | None = None  # tests only
_STATE = {"backend": None, "reason": None, "last_error": None, "checked_at": 0.0}
_SQL_LOCK = threading.Lock()


class Unavailable(Exception):
    """The durable store cannot be reached right now. Nothing was written."""


class _SchemaMissing(Exception):
    pass


# ------------------------------------------------------------------ time and sealing
def now() -> float:
    return time.time()


def iso(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")


def epoch(v) -> float | None:
    if v in (None, ""):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).replace("Z", "+00:00").replace(" ", "T", 1)
    try:
        d = dt.datetime.fromisoformat(s)
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    return d.timestamp()


def _key() -> bytes:
    from . import vault
    try:
        return vault.subkey(KEY_INFO)
    except vault.VaultError:  # no key: nothing is stored rather than storing an answer in clear
        raise Unavailable("vault_not_configured") from None


def seal(obj, aad: str) -> str:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    nonce = secrets.token_bytes(12)
    ct = AESGCM(_key()).encrypt(nonce, json.dumps(obj, ensure_ascii=False).encode(), aad.encode())
    return "v1:" + base64.b64encode(nonce + ct).decode()


def unseal(token: str | None, aad: str):
    if not token:
        return None
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    raw = base64.b64decode(token.split(":", 1)[1])
    return json.loads(AESGCM(_key()).decrypt(raw[:12], raw[12:], aad.encode()))


def question_hash(question: str, sensitive_name: str | None = None) -> str:
    return hashlib.sha256(f"{sensitive_name or ''}\n{' '.join(question.split())}".encode()).hexdigest()[:24]


# ------------------------------------------------------------------ backends
def sqlite_path() -> str:
    return os.environ.get("AGOS_TG_STATE_PATH") or os.path.join(
        os.path.dirname(os.environ.get("AGOS_VAULT_PATH", "/data/vault/vault.json")), "telegram_state.sqlite3")


SQLITE_DDL = """
create table if not exists telegram_state (
  key text primary key,
  kind text not null,
  owner text not null default '',
  chat_id integer,
  run_id text,
  status text not null,
  payload text not null default '{}',
  sealed text,
  rev text not null,
  created_at text not null,
  updated_at text not null,
  expires_at text
);
create index if not exists telegram_state_kind_status on telegram_state (kind, status);
create index if not exists telegram_state_run on telegram_state (run_id);
create index if not exists telegram_state_expires on telegram_state (expires_at);
"""


def _where(filters: dict) -> tuple[str, list]:
    parts, args = [], []
    for col, v in filters.items():
        if col not in COLS:
            raise ValueError(col)
        if isinstance(v, tuple):
            op, val = v
            if op == "in":
                parts.append(f"{col} in ({','.join('?' * len(val))})")
                args += list(val)
            elif op in ("lt", "gt"):
                parts.append(f"{col} {'<' if op == 'lt' else '>'} ?")
                args.append(val)
            elif op == "is" and val is None:
                parts.append(f"{col} is null")
            else:
                raise ValueError(op)
        else:
            parts.append(f"{col} = ?")
            args.append(v)
    return (" where " + " and ".join(parts)) if parts else "", args


class SQLiteBackend:
    name = "sqlite"

    def __init__(self, path: str):
        self.path = path
        d = os.path.dirname(path) or "."
        os.makedirs(d, mode=0o700, exist_ok=True)
        with self._conn() as c:
            c.executescript(SQLITE_DDL)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

    def _conn(self) -> sqlite3.Connection:
        c = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        c.row_factory = sqlite3.Row
        c.execute("pragma journal_mode=wal")
        c.execute("pragma busy_timeout=10000")
        return c

    @staticmethod
    def _out(r) -> dict:
        d = dict(r)
        d["payload"] = json.loads(d.get("payload") or "{}")
        return d

    @staticmethod
    def _in(row: dict) -> dict:
        out = dict(row)
        if "payload" in out:
            out["payload"] = json.dumps(out["payload"] or {}, ensure_ascii=False)
        return out

    def _run(self, fn):
        def go():
            c = self._conn()
            try:
                c.execute("begin immediate")
                res = fn(c)
                c.execute("commit")
                return res
            except BaseException:
                c.execute("rollback")
                raise
            finally:
                c.close()
        try:
            return go()
        except sqlite3.Error as e:
            raise Unavailable(f"sqlite: {type(e).__name__}") from None

    async def insert(self, row: dict) -> bool:
        r = self._in(row)

        def fn(c):
            cols = ",".join(r)
            cur = c.execute(f"insert into telegram_state ({cols}) values ({','.join('?' * len(r))}) "
                            f"on conflict(key) do nothing", list(r.values()))
            return cur.rowcount == 1
        return await asyncio.to_thread(self._run, fn)

    async def upsert(self, row: dict) -> None:
        r = self._in(row)

        def fn(c):
            cols = ",".join(r)
            sets = ",".join(f"{k}=excluded.{k}" for k in r if k not in ("key", "created_at"))
            c.execute(f"insert into telegram_state ({cols}) values ({','.join('?' * len(r))}) "
                      f"on conflict(key) do update set {sets}", list(r.values()))
        await asyncio.to_thread(self._run, fn)

    async def select(self, filters: dict, limit: int = 200, order: str = "created_at") -> list[dict]:
        w, a = _where(filters)

        def fn(c):
            return [self._out(x) for x in c.execute(
                f"select * from telegram_state{w} order by {order} limit ?", a + [limit]).fetchall()]
        return await asyncio.to_thread(self._run, fn)

    async def update(self, filters: dict, changes: dict) -> list[dict]:
        w, a = _where(filters)
        ch = self._in(changes)

        def fn(c):
            sets = ",".join(f"{k}=?" for k in ch)
            return [self._out(x) for x in c.execute(
                f"update telegram_state set {sets}{w} returning *", list(ch.values()) + a).fetchall()]
        return await asyncio.to_thread(self._run, fn)

    async def delete(self, filters: dict) -> int:
        w, a = _where(filters)
        return await asyncio.to_thread(self._run, lambda c: c.execute(f"delete from telegram_state{w}", a).rowcount)


class PostgRESTBackend:
    """public.telegram_state through PostgREST, the same endpoint and key as app/store.py."""
    name = "postgres"

    def __init__(self, url: str, key: str):
        self.url, self.key = url.rstrip("/"), key

    def _h(self, prefer: str = "return=representation") -> dict:
        return {"apikey": self.key, "Authorization": f"Bearer {self.key}", "Content-Type": "application/json",
                "Prefer": prefer}

    @staticmethod
    def _params(filters: dict) -> dict:
        p = {}
        for col, v in filters.items():
            if col not in COLS:
                raise ValueError(col)
            if isinstance(v, tuple):
                op, val = v
                if op == "in":
                    p[col] = "in.(" + ",".join(f'"{x}"' for x in val) + ")"
                elif op in ("lt", "gt"):
                    p[col] = f"{op}.{val}"
                elif op == "is" and val is None:
                    p[col] = "is.null"
                else:
                    raise ValueError(op)
            elif v is None:
                p[col] = "is.null"
            else:
                p[col] = f"eq.{v}"
        return p

    async def _req(self, method: str, params: dict | None = None, json_body=None, prefer: str = "return=representation"):
        kw = {"transport": TRANSPORT} if TRANSPORT else {}
        try:
            async with httpx.AsyncClient(timeout=10, **kw) as c:
                r = await c.request(method, f"{self.url}/rest/v1/{TABLE}", headers=self._h(prefer), params=params,
                                    json=json_body)
        except httpx.HTTPError as e:
            raise Unavailable(f"postgrest: {type(e).__name__}") from None
        if r.status_code == 404 or (r.status_code >= 400 and _missing_table(r)):
            raise _SchemaMissing()
        if r.status_code >= 500 or r.status_code in (401, 403):
            raise Unavailable(f"postgrest: HTTP {r.status_code}")
        return r

    async def probe(self) -> None:
        await self._req("GET", {"select": "key", "limit": "1"})

    async def insert(self, row: dict) -> bool:
        r = await self._req("POST", json_body=row, prefer="return=minimal")
        if r.status_code == 409:
            return False
        if r.status_code >= 300:
            raise Unavailable(f"postgrest: HTTP {r.status_code}")
        return True

    async def upsert(self, row: dict) -> None:
        r = await self._req("POST", json_body=row, prefer="resolution=merge-duplicates,return=minimal")
        if r.status_code >= 300:
            raise Unavailable(f"postgrest: HTTP {r.status_code}")

    async def select(self, filters: dict, limit: int = 200, order: str = "created_at") -> list[dict]:
        r = await self._req("GET", {**self._params(filters), "select": "*", "order": f"{order}.asc", "limit": str(limit)})
        if r.status_code != 200:
            raise Unavailable(f"postgrest: HTTP {r.status_code}")
        return r.json()

    async def update(self, filters: dict, changes: dict) -> list[dict]:
        if not filters:
            raise ValueError("unfiltered update")
        r = await self._req("PATCH", self._params(filters), json_body=changes)
        if r.status_code != 200:
            raise Unavailable(f"postgrest: HTTP {r.status_code}")
        return r.json()

    async def delete(self, filters: dict) -> int:
        if not filters:
            raise ValueError("unfiltered delete")
        r = await self._req("DELETE", self._params(filters))
        if r.status_code != 200:
            raise Unavailable(f"postgrest: HTTP {r.status_code}")
        return len(r.json())


def _missing_table(r: httpx.Response) -> bool:
    try:
        code = (r.json() or {}).get("code")
    except ValueError:
        return False
    return code in ("PGRST205", "42P01", "PGRST202")


_BACKEND: dict = {}


async def backend():
    """The store for this process. Chosen once (and again after reset()); an outage raises Unavailable and is
    retried on the next call rather than switching stores."""
    b = _BACKEND.get("b")
    if b is not None:
        return b
    from . import store
    if store.enabled():
        pg = PostgRESTBackend(store.URL, store.KEY)
        try:
            await pg.probe()
        except _SchemaMissing:
            b = SQLiteBackend(sqlite_path())
            _STATE.update(backend="sqlite", reason="migration_003_not_applied")
        except Unavailable as e:
            _STATE.update(last_error=str(e), checked_at=now())
            raise
        else:
            b = pg
            _STATE.update(backend="postgres", reason=None)
    else:
        b = SQLiteBackend(sqlite_path())
        _STATE.update(backend="sqlite", reason="no_database_configured")
    _BACKEND["b"] = b
    return b


def reset() -> None:
    """Forget the chosen backend (tests; a process restart does the same)."""
    _BACKEND.clear()
    _STATE.update(backend=None, reason=None, last_error=None, checked_at=0.0)


def health() -> dict:
    return {k: _STATE[k] for k in ("backend", "reason", "last_error")}


async def _call(op: str, *a, **k):
    b = await backend()
    try:
        return await getattr(b, op)(*a, **k)
    except _SchemaMissing:
        _STATE.update(last_error="schema_missing", checked_at=now())
        raise Unavailable("schema_missing") from None
    except Unavailable as e:
        _STATE.update(last_error=str(e), checked_at=now())
        raise


def _row(key: str, kind: str, status: str, *, owner: str = "", chat_id: int | None = None, run_id: str | None = None,
         payload: dict | None = None, sealed: str | None = None, ttl: float | None = None) -> dict:
    t = now()
    return {"key": key, "kind": kind, "owner": owner or "", "chat_id": chat_id, "run_id": run_id, "status": status,
            "payload": payload or {}, "sealed": sealed, "rev": secrets.token_hex(8), "created_at": iso(t),
            "updated_at": iso(t), "expires_at": iso(t + ttl) if ttl else None}


def _changes(status: str | None = None, **kw) -> dict:
    ch = {"rev": secrets.token_hex(8), "updated_at": iso(now())}
    if status:
        ch["status"] = status
    ch.update(kw)
    return ch


def _live(row: dict | None) -> bool:
    exp = epoch((row or {}).get("expires_at"))
    return bool(row) and row.get("status") == OPEN and (exp is None or exp > now())


async def _get(key: str, **eq) -> dict | None:
    rows = await _call("select", {"key": key, **eq}, limit=1)
    return rows[0] if rows else None


# ------------------------------------------------------------------ updates (exactly-once processing of a Telegram update)
async def claim_update(bot: str, update_id: int, kind: str) -> bool:
    """True the first time this update is seen (it is now recorded as being processed); False for a redelivery."""
    return await _call("insert", _row(f"upd:{bot}:{update_id}", "update", "claimed", payload={"kind": kind},
                                      ttl=UPDATE_TTL))


async def mark_update(bot: str, update_id: int, status: str, run_id: str | None = None, expect: tuple | None = None) -> bool:
    f = {"key": f"upd:{bot}:{update_id}"}
    if expect:
        f["status"] = ("in", list(expect))
    ch = _changes(status)
    if run_id:
        ch["run_id"] = run_id
    return bool(await _call("update", f, ch))


async def unfinished_updates(before: float) -> list[dict]:
    """Updates claimed by a process that stopped before finishing them (claimed before `before`)."""
    return await _call("select", {"kind": "update", "status": ("in", ["claimed", "launching"]),
                                  "created_at": ("lt", iso(before))})


# ------------------------------------------------------------------ pairing codes (stored as a hash)
async def put_pair(sha: str, owner: str, memory_space: str | None, ttl: float) -> None:
    await _call("update", {"kind": "pair", "status": OPEN}, _changes("superseded"))
    await _call("upsert", _row(f"pair:{sha}", "pair", OPEN, owner=owner, payload={"memory_space": memory_space}, ttl=ttl))


async def consume_pair(sha: str) -> dict | None:
    """The pairing request for this code if it is still open and not expired; it can be used once."""
    rows = await _call("update", {"key": f"pair:{sha}", "status": OPEN, "expires_at": ("gt", iso(now()))},
                       _changes("consumed"))
    return rows[0] if rows else None


# ------------------------------------------------------------------ pending conversation per chat
def _pkey(chat_id: int) -> str:
    return f"pending:{chat_id}"


async def set_pending(chat_id: int, owner: str, data: dict, ttl: float, answers: dict | None = None) -> str:
    """What the next message in this chat answers. Replaces the previous one. `data` must hold no secret value."""
    k = _pkey(chat_id)
    row = _row(k, "pending", OPEN, owner=owner, chat_id=chat_id, run_id=data.get("run"), payload=data,
               sealed=seal(answers, k) if answers is not None else None, ttl=ttl)
    await _call("upsert", row)
    return row["rev"]


async def get_pending(chat_id: int, owner: str) -> dict | None:
    k = _pkey(chat_id)
    row = await _get(k, owner=owner, chat_id=chat_id)
    if not row or row.get("status") != OPEN:
        return None
    if not _live(row):
        await _call("update", {"key": k, "status": OPEN, "rev": row["rev"]}, _changes("expired"))
        return None
    p = dict(row["payload"] or {})
    p["rev"] = row["rev"]
    p["expires_at"] = epoch(row.get("expires_at"))
    if row.get("sealed"):
        p["answers"] = unseal(row["sealed"], k) or {}
    return p


async def save_pending_answers(chat_id: int, owner: str, rev: str, answers: dict) -> str | None:
    """Store the answers so far, only if nobody changed the pending row since `rev` was read."""
    k = _pkey(chat_id)
    ch = _changes(sealed=seal(answers, k))
    rows = await _call("update", {"key": k, "owner": owner, "status": OPEN, "rev": rev}, ch)
    return rows[0]["rev"] if rows else None


async def close_pending(chat_id: int, owner: str, rev: str | None = None, status: str = "closed") -> bool:
    f = {"key": _pkey(chat_id), "owner": owner, "status": OPEN}
    if rev:
        f["rev"] = rev
    return bool(await _call("update", f, _changes(status)))


async def close_all_pending(status: str) -> int:
    return len(await _call("update", {"kind": "pending", "status": OPEN}, _changes(status)))


# ------------------------------------------------------------------ agent questions (ask_owner)
def _akey(qid: str) -> str:
    return f"ask:{qid}"


async def open_ask(qid: str, run_id: str, owner: str, chat_id: int, question: str, sensitive_name: str | None,
                   ttl: float) -> None:
    ok = await _call("insert", _row(_akey(qid), "ask", OPEN, owner=owner, chat_id=chat_id, run_id=run_id, ttl=ttl,
                                    payload={"question": question[:600], "sensitive_name": sensitive_name,
                                             "qhash": question_hash(question, sensitive_name)}))
    if not ok:
        raise Unavailable("ask id collision")


async def get_ask(qid: str, owner: str) -> dict | None:
    row = await _get(_akey(qid), owner=owner)
    if not row:
        return None
    out = {**row["payload"], "qid": qid, "run": row["run_id"], "status": row["status"], "open": _live(row),
           "chat_id": row.get("chat_id")}
    if row.get("sealed"):
        out["answer"] = (unseal(row["sealed"], _akey(qid)) or {}).get("text")
    return out


async def answer_ask(qid: str, owner: str, text: str | None = None, vault_name: str | None = None,
                     channel: str = "telegram") -> bool:
    """Record the owner's answer. True only if this call closed an open, unexpired question (once)."""
    payload_extra = {"answered_via": channel, "vault_name": vault_name}
    row = await _get(_akey(qid), owner=owner)
    if not _live(row):
        return False
    ch = _changes("answered", payload={**row["payload"], **payload_extra},
                  sealed=seal({"text": text}, _akey(qid)) if text is not None else None)
    rows = await _call("update", {"key": _akey(qid), "owner": owner, "status": OPEN, "rev": row["rev"],
                                  "expires_at": ("gt", iso(now()))}, ch)
    return bool(rows)


async def end_ask(qid: str, status: str) -> bool:
    return bool(await _call("update", {"key": _akey(qid), "status": OPEN}, _changes(status)))


async def saved_answer(run_ids: list[str], owner: str, question: str, sensitive_name: str | None) -> dict | None:
    """An answer the owner already gave to the same question in an earlier run of this lineage (resume)."""
    if not run_ids:
        return None
    qh = question_hash(question, sensitive_name)
    for row in reversed(await _call("select", {"kind": "ask", "owner": owner, "status": "answered",
                                               "run_id": ("in", run_ids)})):
        if (row.get("payload") or {}).get("qhash") == qh:
            p = row["payload"]
            text = (unseal(row["sealed"], row["key"]) or {}).get("text") if row.get("sealed") else None
            return {"qid": row["key"].split(":", 1)[1], "run": row["run_id"], "text": text,
                    "vault_name": p.get("vault_name")}
    return None


async def asks_for_run(run_id: str, owner: str) -> list[dict]:
    return await _call("select", {"kind": "ask", "owner": owner, "run_id": run_id})


# ------------------------------------------------------------------ plan approval and intake clarification decisions
async def open_plan(run_id: str, owner: str, chat_id: int, fingerprint: str) -> None:
    await _call("upsert", _row(f"plan:{run_id}", "plan", OPEN, owner=owner, chat_id=chat_id, run_id=run_id,
                               payload={"fingerprint": fingerprint}, ttl=EVIDENCE_TTL))


async def get_plan(run_id: str, owner: str) -> dict | None:
    row = await _get(f"plan:{run_id}", owner=owner)
    return {**row["payload"], "status": row["status"], "rev": row["rev"]} if row else None


async def decide_plan(run_id: str, owner: str, decision: dict) -> bool:
    row = await _get(f"plan:{run_id}", owner=owner)
    if not row or row["status"] != OPEN:
        return False
    rows = await _call("update", {"key": f"plan:{run_id}", "owner": owner, "status": OPEN, "rev": row["rev"]},
                       _changes("decided", payload={**row["payload"], "decision": decision}))
    return bool(rows)


async def close_plan(run_id: str, status: str, decision: dict | None = None) -> bool:
    row = await _get(f"plan:{run_id}")
    if not row or row["status"] not in (OPEN, "decided"):
        return False
    p = {**row["payload"], **({"decision": decision} if decision else {})}
    return bool(await _call("update", {"key": f"plan:{run_id}", "rev": row["rev"]}, _changes(status, payload=p)))


async def saved_plan_decision(run_ids: list[str], owner: str, fingerprint: str) -> dict | None:
    """A decision the owner made on this same plan (same tasks) in an earlier run of this lineage, not applied yet."""
    if not run_ids:
        return None
    for row in reversed(await _call("select", {"kind": "plan", "owner": owner, "status": "decided",
                                               "run_id": ("in", run_ids)})):
        p = row.get("payload") or {}
        if p.get("fingerprint") == fingerprint and p.get("decision"):
            return {"run": row["run_id"], **p["decision"]}
    return None


async def save_clarify(run_id: str, owner: str, chat_id: int, decision: dict, status: str = "decided") -> None:
    k = f"clarify:{run_id}"
    await _call("upsert", _row(k, "clarify", status, owner=owner, chat_id=chat_id, run_id=run_id,
                               sealed=seal(decision, k), ttl=EVIDENCE_TTL))


async def saved_clarify(run_ids: list[str], owner: str) -> dict | None:
    if not run_ids:
        return None
    for row in reversed(await _call("select", {"kind": "clarify", "owner": owner, "status": "decided",
                                               "run_id": ("in", run_ids)})):
        d = unseal(row.get("sealed"), row["key"])
        if d:
            return {"run": row["run_id"], **d}
    return None


async def mark_applied(kind: str, run_id: str, applied_to: str) -> bool:
    row = await _get(f"{kind}:{run_id}")
    if not row or row["status"] != "decided":
        return False
    return bool(await _call("update", {"key": row["key"], "status": "decided", "rev": row["rev"]},
                            _changes("applied", payload={**(row.get("payload") or {}), "applied_to": applied_to})))


# ------------------------------------------------------------------ result delivery (the durable side of the run watcher)
async def watch(run_id: str, owner: str, chat_id: int, verbose: bool) -> None:
    await _call("insert", _row(f"watch:{run_id}", "watch", "watching", owner=owner, chat_id=chat_id, run_id=run_id,
                               payload={"verbose": verbose}, ttl=EVIDENCE_TTL))


async def claim_delivery(run_id: str, status: str, run_status: str | None = None) -> bool:
    """watching -> status, once. The caller sends the message only if this returns True (no double delivery)."""
    row = await _get(f"watch:{run_id}")
    if not row or row["status"] != "watching":
        return False
    p = {**(row.get("payload") or {}), "run_status": run_status}
    return bool(await _call("update", {"key": f"watch:{run_id}", "status": "watching", "rev": row["rev"]},
                            _changes(status, payload=p)))


async def open_watches() -> list[dict]:
    return await _call("select", {"kind": "watch", "status": "watching"})


async def get_watch(run_id: str) -> dict | None:
    return await _get(f"watch:{run_id}")


# ------------------------------------------------------------------ retention
async def cleanup() -> dict:
    """Open rows past their expiry -> expired (kept). Delete only dedupe tokens and closed pointers past retention."""
    t = iso(now())
    expired = len(await _call("update", {"status": OPEN, "expires_at": ("lt", t)}, _changes("expired")))
    deleted = await _call("delete", {"kind": "update", "expires_at": ("lt", t)})
    old = iso(now() - KEEP_CLOSED)
    deleted += await _call("delete", {"kind": ("in", ["pending", "pair"]), "status": ("in", [
        "closed", "consumed", "superseded", "expired", "answered", "cancelled", "unlinked"]), "updated_at": ("lt", old)})
    return {"expired": expired, "deleted": deleted}
