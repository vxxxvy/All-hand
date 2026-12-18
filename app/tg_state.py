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

Inbox (kind update): the whole Telegram update is stored sealed before the webhook answers 200, with a status
received -> processing (leased, attempts counted) -> done | failed. An update whose processing was cut by a crash is
processed again from this copy (no manual resend). Every step it triggers is idempotent on the update key: the task it
starts has a run id derived from that key, the answer it records carries that key, the reply it sends is an outbox row
keyed by it. The sealed copy is erased when the update is done or failed.

Outbox (kind outbox): messages that must arrive (results, answers' receipts, recovery notices) are rows first
(pending -> sending [leased] -> sent | dead), and are marked sent only after Telegram answered ok. Retries with
backoff. Limit, stated plainly: the Bot API has no idempotency key, so a crash after Telegram accepted a message and
before "sent" is written makes it be sent again (at-least-once). It is never marked sent without Telegram's ok.

Watch (kind watch): registered before a Telegram task is launched -> running (claimed by the run itself before it does
anything; a second claim fails, so a run id executes once) -> result_queued -> delivered, or interrupted_notified.

Cutover: when the Postgres table becomes available and a SQLite file from an earlier fallback exists, its rows are
copied into Postgres (existing keys kept), checked, and only then the file is renamed (kept as evidence). If that
fails, the store is Unavailable: SQLite is never silently ignored.

Retention: open rows past their expiry become "expired" (kept). Only finished inbox rows, consumed pairing codes and
closed pending pointers are deleted after their retention. Agent questions, plan decisions, clarification decisions,
deliveries and outbox rows are evidence of a run and are never deleted here.
"""
from __future__ import annotations

import asyncio
import base64
import datetime as dt
import hashlib
import json
import os
import secrets
import signal
import sqlite3
import threading
import time

import httpx

from . import egress

TABLE = "telegram_state"
KINDS = ("update", "pair", "pending", "ask", "plan", "clarify", "watch", "outbox")
COLS = ("key", "kind", "owner", "chat_id", "run_id", "status", "payload", "sealed", "rev", "attempts", "next_at",
        "created_at", "updated_at", "expires_at")
UPDATE_TTL = 7 * 86400  # Telegram retries an update for at most 24 hours; the dedupe token lives a week
KEEP_CLOSED = 7 * 86400  # closed pending pointers / used pairing codes are deleted after this
EVIDENCE_TTL = 400 * 86400  # rows kept as evidence get a far expiry only so "open" ones end as "expired"
KEY_INFO = b"agos-telegram-state-v1"
OPEN = "open"
# Seconds an update, an outbox message or a claimed / executing run is held by the process working on it. A lease is
# taken over only once it has EXPIRED, never because the holder's process id differs from ours: a second instance
# or a rolling restart must not take work from a process that is still alive. A live holder renews its leases
# (every LEASE / 4); a dead one stops renewing and its work is taken over at most LEASE seconds later.
# AGOS_TG_LEASE exists for tests (short leases); production uses the default.
LEASE = float(os.environ.get("AGOS_TG_LEASE") or 60)
MAX_ATTEMPTS = 3  # an update that failed this many times is given up (owner told), never looped on
OUT_MAX_ATTEMPTS = 8  # outbox: retries with backoff, then "dead" (kept, visible in /health)
TRANSPORT: httpx.AsyncBaseTransport | None = None  # tests only
SCAN_PAGE = 1000  # rows asked per page by scan() (PostgREST db-max-rows may return fewer: still read to the end)
_STATE = {"backend": None, "reason": None, "last_error": None, "checked_at": 0.0, "cutover": None}
_SQL_LOCK = threading.Lock()


class Crash(BaseException):
    """Fault injection (tests): the process "dies" at a named point. BaseException, so no handler swallows it."""


ARMED: set = set()  # in-process tests arm points here; a child process uses AGOS_CRASH_AT (real SIGKILL)


_HITS: dict = {}


def crashpoint(name: str) -> None:
    """No-op unless a test armed `name`. AGOS_CRASH_AT=<name> kills the process with SIGKILL at that exact point;
    AGOS_CRASH_AT=<name>#<n> at its n-th passage (e.g. after the second part of a long message)."""
    at = os.environ.get("AGOS_CRASH_AT") or ""
    if at == name:
        os.kill(os.getpid(), signal.SIGKILL)
    if at.startswith(name + "#"):
        _HITS[name] = _HITS.get(name, 0) + 1
        if str(_HITS[name]) == at.split("#", 1)[1]:
            os.kill(os.getpid(), signal.SIGKILL)
    if name in ARMED:
        ARMED.discard(name)
        raise Crash(name)


class Unavailable(Exception):
    """The durable store cannot be reached right now. Nothing was written."""


class _SchemaMissing(Exception):
    pass


# ------------------------------------------------------------------ time and sealing
def now() -> float:
    return time.time()


def iso(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")


def due(v, t: float | None = None) -> bool:
    """A stored time has come. Stored times are rounded to the microsecond (iso), so "now" written and read back
    can be up to 0.5 us later than the float it came from: allow 1 ms."""
    return (epoch(v) or 0) <= (now() if t is None else t) + 0.001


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
    from cryptography.exceptions import InvalidTag
    from . import vault
    raw = base64.b64decode(token.split(":", 1)[1])
    try:  # reading never creates a key (a dry run / a fresh domain writes nothing)
        keys = vault.subkeys(KEY_INFO)
    except vault.VaultError:
        raise Unavailable("vault_not_configured") from None
    for k in keys:  # current key, then the legacy one inside the migration window
        try:
            return json.loads(AESGCM(k).decrypt(raw[:12], raw[12:], aad.encode()))
        except InvalidTag:
            continue
    raise InvalidTag()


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
  attempts integer not null default 0,
  next_at text,
  created_at text not null,
  updated_at text not null,
  expires_at text
);
create index if not exists telegram_state_kind_status on telegram_state (kind, status);
create index if not exists telegram_state_run on telegram_state (run_id);
create index if not exists telegram_state_expires on telegram_state (expires_at);
create index if not exists telegram_state_due on telegram_state (kind, status, next_at);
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
        c = self._conn()
        try:  # closed explicitly: a connection left to the garbage collector checkpoints the WAL at a random time
            have = {r[1] for r in c.execute("pragma table_info(telegram_state)")}
            if have and "attempts" not in have:  # a file written by the first version of this module
                c.execute("alter table telegram_state add column attempts integer not null default 0")
                c.execute("alter table telegram_state add column next_at text")
            c.executescript(SQLITE_DDL)
            c.commit()
        finally:
            c.close()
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

    async def scan(self, select: str = "*") -> tuple[list[dict], dict]:
        """Every row, in one transaction (the count and the rows come from the same snapshot): no limit."""
        def fn(c):
            n = c.execute("select count(*) from telegram_state").fetchone()[0]
            rows = [self._out(x) for x in c.execute("select * from telegram_state order by key").fetchall()]
            return n, rows
        n, rows = await asyncio.to_thread(self._run, fn)
        if len(rows) != n:
            from .key_authority import IncompleteRead
            raise IncompleteRead(f"sqlite: read {len(rows)} rows, {n} counted")
        return rows, {"rows": n, "pages": 1, "complete": True}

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

    def all_rows(self) -> list[dict]:
        def fn(c):
            return [self._out(x) for x in c.execute("select * from telegram_state order by created_at").fetchall()]
        return self._run(fn)

    def retire(self, tag: str) -> list[str]:
        """Move the file (and its WAL) aside after a cutover: kept as evidence, no longer read."""
        c = sqlite3.connect(self.path, timeout=10)
        try:
            c.execute("pragma wal_checkpoint(truncate)")
        finally:
            c.close()
        moved = []
        for suffix in ("", "-wal", "-shm"):
            src = self.path + suffix
            if os.path.exists(src):
                dst = f"{self.path}.{tag}{suffix}"
                os.replace(src, dst)
                moved.append(dst)
        return moved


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
            async with egress.infra_client(timeout=10, **kw) as c:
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

    async def scan(self, select: str = "*") -> tuple[list[dict], dict]:
        """Every row with a proof of completeness (key_authority.pgrest_scan), else IncompleteRead. GET only."""
        from . import key_authority

        async def req(params, prefer):
            return await self._req("GET", params, prefer=prefer)

        async def fingerprint():
            kw = {"transport": TRANSPORT} if TRANSPORT else {}
            try:
                async with egress.infra_client(timeout=key_authority.fp_timeout(), **kw) as c:
                    return await c.get(f"{self.url}/rest/v1/rpc/agos_scan_fingerprint", headers=self._h(),
                                       params={"p_table": TABLE})
            except httpx.HTTPError as e:
                raise Unavailable(f"postgrest: {type(e).__name__}") from None
        return await key_authority.pgrest_scan(req, select, pk="key", page=SCAN_PAGE, fingerprint=fingerprint,
                                               table=TABLE)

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

    async def insert_many(self, rows: list[dict]) -> None:
        """Insert, keeping any row whose key already exists (cutover: idempotent if repeated)."""
        for i in range(0, len(rows), 200):
            r = await self._req("POST", json_body=rows[i:i + 200], prefer="resolution=ignore-duplicates,return=minimal")
            if r.status_code >= 300:
                raise Unavailable(f"postgrest: HTTP {r.status_code}")

    async def keys(self, keys: list[str]) -> set:
        out = set()
        for i in range(0, len(keys), 100):
            out |= {x["key"] for x in await self.select({"key": ("in", keys[i:i + 100])}, limit=100)}
        return out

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


_LOCKS: dict = {}


async def backend():
    """The store for this process. Chosen once (and again after reset()); an outage raises Unavailable and is
    retried on the next call rather than switching stores."""
    b = _BACKEND.get("b")
    if b is not None:
        return b
    loop = asyncio.get_running_loop()
    lock = _LOCKS.get(id(loop))
    if lock is None or _LOCKS.get("loop") is not loop:
        _LOCKS.clear()
        lock = _LOCKS[id(loop)] = asyncio.Lock()
        _LOCKS["loop"] = loop
    async with lock:  # one selection (and one cutover) at a time
        return await _select()


async def _select():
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
            try:  # rows of an earlier SQLite fallback move first; on failure neither store is used (fail closed)
                await _cutover(pg)
            except Exception as e:  # noqa: BLE001
                err = str(e) if isinstance(e, Unavailable) else f"cutover: {type(e).__name__}"
                _STATE.update(last_error=err, checked_at=now(), cutover={"blocked": err, "at": iso(now())})
                raise Unavailable(err) from None
            b = pg
            _STATE.update(backend="postgres", reason=None)
    else:
        b = SQLiteBackend(sqlite_path())
        _STATE.update(backend="sqlite", reason="no_database_configured")
    _BACKEND["b"] = b
    return b


async def _cutover(pg: "PostgRESTBackend") -> None:
    """SQLite -> Postgres. Copy every row of the fallback file (existing Postgres keys win: a repeated cutover after a
    crash changes nothing), verify each key is in Postgres, then rename the file. Any failure raises Unavailable."""
    path = sqlite_path()
    if not os.path.exists(path):
        return
    lite = SQLiteBackend(path)
    try:
        rows = await asyncio.to_thread(lite.all_rows)
    except Unavailable:
        raise
    active = [r for r in rows if r["status"] in ACTIVE.get(r["kind"], ())]
    if rows:
        await pg.insert_many([{k: r.get(k) for k in COLS} for r in rows])
        crashpoint("cutover.after_copy")
        missing = set(r["key"] for r in rows) - await pg.keys([r["key"] for r in rows])
        if missing:
            raise Unavailable(f"cutover: {len(missing)} rows not in postgres")
    tag = "migrated-" + dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    moved = await asyncio.to_thread(lite.retire, tag)
    _STATE["cutover"] = {"rows": len(rows), "active": len(active), "at": iso(now()), "kept_as": moved[:1]}


ACTIVE = {"update": ("received", "processing"), "pending": (OPEN,), "pair": (OPEN,), "ask": (OPEN,),
          "plan": (OPEN, "decided"), "clarify": ("decided",), "watch": ("registered", "running", "result_queued"),
          "outbox": ("pending", "sending")}


def reset() -> None:
    """Forget the chosen backend (tests; a process restart does the same)."""
    _BACKEND.clear()
    _STATE.update(backend=None, reason=None, last_error=None, checked_at=0.0, cutover=None)


def storage_of(path: str) -> dict:
    """Which mount holds `path` (from /proc/self/mountinfo): an overlay/tmpfs root means the file dies with the
    container; a bind mount or volume survives it. Evidence for /health, not a guess."""
    best, path = None, os.path.realpath(os.path.dirname(path) or ".")
    try:
        with open("/proc/self/mountinfo") as f:
            for line in f:
                a, b = line.split(" - ", 1)
                mp, fstype = a.split()[4], b.split()[0]
                if (path == mp or path.startswith(mp.rstrip("/") + "/")) and (best is None or len(mp) > len(best[0])):
                    best = (mp, fstype)
    except (OSError, ValueError, IndexError):
        return {"mount": None, "fstype": None, "persistent": None}
    if not best:
        return {"mount": None, "fstype": None, "persistent": None}
    return {"mount": best[0], "fstype": best[1], "persistent": best[1] not in ("overlay", "tmpfs", "ramfs")}


def health() -> dict:
    out = {k: _STATE[k] for k in ("backend", "reason", "last_error", "cutover")}
    if _STATE["backend"] == "sqlite":
        out["sqlite_storage"] = storage_of(sqlite_path())
    return out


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
         payload: dict | None = None, sealed: str | None = None, ttl: float | None = None,
         next_at: float | None = None) -> dict:
    t = now()
    return {"key": key, "kind": kind, "owner": owner or "", "chat_id": chat_id, "run_id": run_id, "status": status,
            "payload": payload or {}, "sealed": sealed, "rev": secrets.token_hex(8), "attempts": 0,
            "next_at": iso(next_at) if next_at else None, "created_at": iso(t), "updated_at": iso(t),
            "expires_at": iso(t + ttl) if ttl else None}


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


# ------------------------------------------------------------------ inbox: every Telegram update, kept until processed
def ukey(bot: str, update_id: int) -> str:
    return f"upd:{bot}:{update_id}"


async def receive_update(bot: str, update_id: int, kind: str, body: dict) -> bool:
    """Store the update (sealed) before Telegram is told "ok". True the first time; False for a redelivery."""
    k = ukey(bot, update_id)
    return await _call("insert", _row(k, "update", "received", payload={"kind": kind}, sealed=seal(body, k),
                                      ttl=UPDATE_TTL, next_at=now()))


async def get_update(key: str) -> dict | None:
    return await _get(key)


def _expired(row: dict) -> dict:
    """The compare-and-set filter of a takeover: the version read AND a lease that is still expired at write time
    (a renewal in between, by a live holder, makes the takeover match nothing)."""
    if row.get("next_at") is None:  # a row written before leases existed: never leased, so nothing to renew
        return {"key": row["key"], "rev": row["rev"], "next_at": ("is", None)}
    return {"key": row["key"], "rev": row["rev"], "next_at": ("lt", iso(now() + 0.001))}


async def lease_update(key: str, holder: str) -> dict | None:
    """Take the update for processing. Returns {"body", "attempts", "route"} or None (finished, or its lease is held
    and not expired: whoever holds it is taken to be alive, whatever its process id). After MAX_ATTEMPTS:
    {"exhausted": True} (the caller gives it up)."""
    row = await _get(key)
    if not row or row["status"] not in ("received", "processing"):
        return None
    if row["status"] == "processing" and not due(row.get("next_at")):
        return None
    p = dict(row.get("payload") or {})
    if int(row.get("attempts") or 0) >= MAX_ATTEMPTS:
        # given up, but nothing is erased here: the caller queues the owner's notice first, then fail_update()
        return {"exhausted": True, "attempts": row["attempts"], "error": p.get("last_error")}
    ch = _changes("processing", attempts=int(row.get("attempts") or 0) + 1, next_at=iso(now() + LEASE),
                  payload={**p, "holder": holder})
    where = _expired(row) if row["status"] == "processing" else {"key": key, "rev": row["rev"]}
    if not await _call("update", where, ch):
        return None  # another worker took it first, or its holder renewed the lease meanwhile
    return {"body": unseal(row.get("sealed"), key), "attempts": ch["attempts"], "route": p.get("route")}


async def renew_update(key: str, holder: str) -> bool:
    """The holder is alive: its lease on the update is extended. The version is NOT changed (nothing about the update
    changed), so it never makes the holder's own compare-and-set steps fail. False: the lease is no longer ours."""
    row = await _get(key, status="processing")
    if not row or (row.get("payload") or {}).get("holder") != holder:
        return False
    return bool(await _call("update", {"key": key, "status": "processing", "rev": row["rev"]},
                            {"next_at": iso(now() + LEASE), "updated_at": iso(now())}))


async def set_route(key: str, route: dict) -> dict:
    """What this update was found to be (e.g. the answer to question X), decided once. A re-processing of the same
    update follows the recorded route, even if the state it was decided from has changed since."""
    for _ in range(5):
        row = await _get(key)
        if not row:
            raise Unavailable("update row missing")
        p = dict(row.get("payload") or {})
        if "route" in p:
            return p["route"]
        if await _call("update", {"key": key, "rev": row["rev"]}, _changes(payload={**p, "route": route})):
            return route
    raise Unavailable("route: too many concurrent changes")


async def finish_update(key: str, status: str, run_id: str | None = None) -> bool:
    """processing -> done. The sealed copy of the update is erased. (A failure goes through fail_update.)"""
    ch = _changes(status, sealed=None)
    if run_id:
        ch["run_id"] = run_id
    return bool(await _call("update", {"key": key, "status": "processing"}, ch))


async def fail_update(key: str, reason: str) -> bool:
    """received | processing -> failed, with the reason (exception type and code line, never the owner's text).
    Called only after the owner's notice is in the outbox; only then is the sealed copy erased."""
    row = await _get(key)
    if not row or row["status"] not in ("received", "processing"):
        return False
    p = {**(row.get("payload") or {}), "reason": reason[:200]}
    return bool(await _call("update", {"key": key, "rev": row["rev"]}, _changes("failed", sealed=None, payload=p)))


async def note_update(key: str, run_id: str) -> None:
    await _call("update", {"key": key}, _changes(run_id=run_id))


async def release_update(key: str, delay: float, error: str | None = None, refund: bool = False) -> bool:
    """processing -> received, to be taken again after `delay` (a transient failure). The sealed copy is kept;
    `error` (type and code line only) is recorded."""
    row = await _get(key, status="processing")
    if not row:
        return False
    p = {**(row.get("payload") or {}), **({"last_error": error[:200]} if error else {})}
    ch = _changes("received", next_at=iso(now() + delay), payload=p)
    if refund:  # `refund`: the attempt failed for a reason outside the update (the store was down): not counted
        ch["attempts"] = max(0, int(row.get("attempts") or 0) - 1)
    return bool(await _call("update", {"key": key, "rev": row["rev"]}, ch))


async def unfinished_updates() -> list[dict]:
    return await _call("select", {"kind": "update", "status": ("in", ["received", "processing"])}, limit=500)


# ------------------------------------------------------------------ pairing codes (stored as a hash)
async def put_pair(sha: str, owner: str, memory_space: str | None, ttl: float) -> None:
    await _call("update", {"kind": "pair", "status": OPEN}, _changes("superseded"))
    await _call("upsert", _row(f"pair:{sha}", "pair", OPEN, owner=owner, payload={"memory_space": memory_space}, ttl=ttl))


async def consume_pair(sha: str, by: str | None = None) -> dict | None:
    """The pairing request for this code if it is still open and not expired; it can be used once. The same update
    processed again (`by`, after a crash) gets the same answer."""
    k = f"pair:{sha}"
    if by:
        row = await _get(k)
        if row and row["status"] == "consumed" and (row.get("payload") or {}).get("by") == by:
            return row
        if not row or not _live(row):
            return None
        rows = await _call("update", {"key": k, "status": OPEN, "rev": row["rev"], "expires_at": ("gt", iso(now()))},
                           _changes("consumed", payload={**(row.get("payload") or {}), "by": by}))
        return rows[0] if rows else None
    rows = await _call("update", {"key": k, "status": OPEN, "expires_at": ("gt", iso(now()))}, _changes("consumed"))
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
                     channel: str = "telegram", by: str | None = None) -> bool:
    """Record the owner's answer. True only if this call closed an open, unexpired question (once), or if the same
    update (`by`) recorded it before a crash (re-processing is idempotent)."""
    payload_extra = {"answered_via": channel, "vault_name": vault_name, "by": by}
    row = await _get(_akey(qid), owner=owner)
    if row and by and row["status"] == "answered" and (row.get("payload") or {}).get("by") == by:
        return True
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
    """Once per run: a decision already saved on it is never reopened (e.g. a watcher replaying the events)."""
    await _call("insert", _row(f"plan:{run_id}", "plan", OPEN, owner=owner, chat_id=chat_id, run_id=run_id,
                               payload={"fingerprint": fingerprint}, ttl=EVIDENCE_TTL))


async def get_plan(run_id: str, owner: str) -> dict | None:
    row = await _get(f"plan:{run_id}", owner=owner)
    return {**row["payload"], "status": row["status"], "rev": row["rev"]} if row else None


async def decide_plan(run_id: str, owner: str, decision: dict, by: str | None = None) -> bool:
    """open -> decided (the saved decision is the truth; "applied" only after the run saved it). Idempotent for the
    same update (`by`)."""
    row = await _get(f"plan:{run_id}", owner=owner)
    if row and by and row["status"] in ("decided", "applied") and ((row.get("payload") or {}).get("decision") or {}).get("by") == by:
        return True
    if not row or row["status"] != OPEN:
        return False
    decision = {**decision, "by": by}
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
    # "applied" too: a rejected plan whose run stopped after saving the rejection is rejected again, never re-asked
    # into running (and an approved one that was saved is not waiting for approval at all: main.launch)
    for row in reversed(await _call("select", {"kind": "plan", "owner": owner, "status": ("in", ["decided", "applied"]),
                                               "run_id": ("in", run_ids)})):
        p = row.get("payload") or {}
        if p.get("fingerprint") == fingerprint and p.get("decision") and (
                row["status"] == "decided" or p["decision"].get("action") == "reject"):
            return {"run": row["run_id"], **p["decision"]}
    return None


async def save_clarify(run_id: str, owner: str, chat_id: int, decision: dict, status: str = "decided") -> None:
    """Once per run (insert): the same answers processed again after a crash do not reset an applied decision."""
    k = f"clarify:{run_id}"
    await _call("insert", _row(k, "clarify", status, owner=owner, chat_id=chat_id, run_id=run_id,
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


# ------------------------------------------------------------------ watch: which chat waits for which run's result
async def register_watch(run_id: str, owner: str, chat_id: int, verbose: bool, origin: str | None = None,
                         intent: dict | None = None) -> dict:
    """Before a Telegram task is launched: the record recovery needs exists first, with the launch intent (what to
    start: the goal or the run to resume; sealed, the goal is the owner's text). With it, recovery can start the
    same run (same id) if the process dies after the claim and before the run itself was durably saved. Returns the
    row (an existing one is kept, so a re-processed update sees how far the first attempt got)."""
    k = f"watch:{run_id}"
    await _call("insert", _row(k, "watch", "registered", owner=owner, chat_id=chat_id, run_id=run_id,
                               payload={"verbose": verbose, "origin": origin, "intent": bool(intent)},
                               sealed=seal(intent, k) if intent else None, ttl=EVIDENCE_TTL))
    return await _get(k)


def watch_intent(row: dict | None) -> dict | None:
    if not row or not row.get("sealed"):
        return None
    return unseal(row["sealed"], row["key"])


async def start_watch(run_id: str, holder: str = "") -> bool:
    """registered -> running, claimed by the run itself before its first step (holder = the claiming process).
    False: it was started already (by an earlier attempt or process), so this one must not execute."""
    row = await _get(f"watch:{run_id}", status="registered")
    if not row:
        return False
    p = {**(row.get("payload") or {}), "holder": holder, "claimed_at": now()}
    return bool(await _call("update", {"key": row["key"], "status": "registered", "rev": row["rev"]},
                            _changes("running", payload=p, next_at=iso(now() + LEASE))))


def watch_held(row: dict | None, holder: str) -> bool:
    """A running watch whose lease another process holds and has not let expire: that process is alive and its run
    is not ours to relaunch, report as interrupted or deliver."""
    if not row or row.get("status") != "running":
        return False
    return (row.get("payload") or {}).get("holder") != holder and not due(row.get("next_at"))


async def mark_executing(run_id: str, holder: str, saved: bool) -> bool:
    """running -> running + executing, only by the process that holds the claim (compare-and-set). If another
    process took the run over after this one's lease expired, this one must not execute: False."""
    row = await _get(f"watch:{run_id}", status="running")
    p = dict((row or {}).get("payload") or {})
    if not row or p.get("holder") != holder or p.get("executing"):
        return False
    p.update(executing=True, record_saved=bool(saved))
    return bool(await _call("update", {"key": row["key"], "status": "running", "rev": row["rev"]},
                            _changes(payload=p, next_at=iso(now() + LEASE))))


async def touch_watches(run_ids: list[str], holder: str) -> int:
    """Heartbeat: the runs this process is executing keep their watch lease (version unchanged)."""
    n = 0
    for rid in run_ids:
        row = await _get(f"watch:{rid}", status="running")
        if row and (row.get("payload") or {}).get("holder") in (holder, None, ""):
            n += len(await _call("update", {"key": row["key"], "status": "running", "rev": row["rev"]},
                                 {"next_at": iso(now() + LEASE), "updated_at": iso(now())}))
    return n


async def claim_relaunch(row: dict, holder: str) -> int | None:
    """A running watch whose process died before the run was durably saved: this process takes it (compare-and-set
    on the version read, so of two recovering processes one wins). Returns the attempt number, or None."""
    p = dict(row.get("payload") or {})
    own = p.get("holder") == holder  # this very process claimed it and its launch stopped before executing
    if not own and not due(row.get("next_at")):
        return None  # the claiming process may still be alive: its lease has not expired
    n = int(p.get("relaunches") or 0) + 1
    p.update(relaunches=n, holder=holder, claimed_at=now())
    where = {"key": row["key"], "rev": row["rev"]} if own else _expired(row)
    ok = await _call("update", {**where, "status": "running"},
                     _changes(payload=p, next_at=iso(now() + LEASE)))
    return n if ok else None


async def watch(run_id: str, owner: str, chat_id: int, verbose: bool, holder: str = "") -> None:
    """A run not started from Telegram (web, auto-resume): followed from the moment the watcher sees it, by the
    process running it (its lease, renewed by touch_watches)."""
    await _call("insert", _row(f"watch:{run_id}", "watch", "running", owner=owner, chat_id=chat_id, run_id=run_id,
                               payload={"verbose": verbose, "holder": holder}, ttl=EVIDENCE_TTL,
                               next_at=now() + LEASE))


async def set_watch(run_id: str, status: str, expect: tuple, **payload) -> bool:
    row = await _get(f"watch:{run_id}")
    if not row or row["status"] not in expect:
        return False
    p = {**(row.get("payload") or {}), **payload}
    ch = _changes(status, payload=p)
    if status not in ("registered", "running"):
        ch["sealed"] = None  # the launch intent is needed only until the run is started and saved
    return bool(await _call("update", {"key": row["key"], "rev": row["rev"]}, ch))


async def open_watches() -> list[dict]:
    return await _call("select", {"kind": "watch", "status": ("in", ["registered", "running", "result_queued"])},
                       limit=500)


async def get_watch(run_id: str) -> dict | None:
    return await _get(f"watch:{run_id}")


# ------------------------------------------------------------------ outbox: messages that must arrive
def okey(idem: str) -> str:
    return f"out:{idem}"


async def enqueue(idem: str, owner: str, chat_id: int, run_id: str | None, method: str, content: dict) -> bool:
    """A message to send, stored (sealed) before any attempt. Same `idem` twice: one row, one message."""
    k = okey(idem)
    return await _call("insert", _row(k, "outbox", "pending", owner=owner, chat_id=chat_id, run_id=run_id,
                                      payload={"method": method}, sealed=seal(content, k), ttl=EVIDENCE_TTL,
                                      next_at=now()))


async def due_outbox(limit: int = 50) -> list[dict]:
    rows = await _call("select", {"kind": "outbox", "status": ("in", ["pending", "sending"])}, limit=limit)
    t = now()
    return [r for r in rows if due(r.get("next_at"), t)]


async def out_chat(key: str) -> int | None:
    """The recipient chat of an outbox row still to send (pending / sending), else None. Read before the delivery so
    the owner-channel policy (telegram.send_policy) decides on it; the delivery re-checks it on the leased row."""
    row = await _get(key)
    if not row or row["status"] not in ("pending", "sending"):
        return None
    return row.get("chat_id")


async def lease_out(key: str, holder: str = "") -> dict | None:
    """pending (due) or sending with an expired lease (the sender died) -> sending. Returns the content to send."""
    row = await _get(key)
    if not row or row["status"] not in ("pending", "sending") or not due(row.get("next_at")):
        return None
    ch = _changes("sending", attempts=int(row.get("attempts") or 0) + 1, next_at=iso(now() + LEASE),
                  payload={**(row.get("payload") or {}), "holder": holder})
    where = _expired(row) if row["status"] == "sending" else {"key": key, "rev": row["rev"]}
    rows = await _call("update", where, ch)
    if not rows:
        return None
    return {"key": key, "rev": ch["rev"], "chat_id": row["chat_id"], "run_id": row.get("run_id"),
            "method": (row.get("payload") or {}).get("method"), "attempts": ch["attempts"],
            "parts_done": int((row.get("payload") or {}).get("parts_done") or 0),
            "content": unseal(row.get("sealed"), key)}


async def out_part(key: str, rev: str, done: int, message_id) -> str | None:
    """One part of a long message was accepted by Telegram: recorded before the next part is sent, so a retry
    starts after it (never re-sends a confirmed part). Returns the new version, or None (the lease was lost)."""
    row = await _get(key, status="sending", rev=rev)
    if not row:
        return None
    p = dict(row.get("payload") or {})
    p.update(parts_done=done, part_ids=[*(p.get("part_ids") or []), message_id])
    ch = _changes(payload=p, next_at=iso(now() + LEASE))
    return ch["rev"] if await _call("update", {"key": key, "status": "sending", "rev": rev}, ch) else None


async def out_cancel(key: str, rev: str, reason: str) -> bool:
    """sending -> cancelled: a message that must not arrive late (a login code the caller reported as not sent).
    The sealed content is erased."""
    row = await _get(key)
    p = {**((row or {}).get("payload") or {}), "last_error": reason[:200]}
    return bool(await _call("update", {"key": key, "status": "sending", "rev": rev},
                            _changes("cancelled", sealed=None, payload=p)))


async def renew_out(key: str, rev: str, holder: str) -> bool:
    """The sender is alive (a slow upload, a slow Telegram): its lease is extended, version unchanged."""
    row = await _get(key, status="sending", rev=rev)
    if not row or (row.get("payload") or {}).get("holder") != holder:
        return False
    return bool(await _call("update", {"key": key, "status": "sending", "rev": rev},
                            {"next_at": iso(now() + LEASE), "updated_at": iso(now())}))


async def requeue_orphans(holder: str) -> int:
    """Startup: messages whose sender's lease has EXPIRED (it stopped renewing: it is gone) are due again now. A
    message another process is still sending (lease not expired) is left alone, whatever its process id.
    Telegram may or may not have received an orphan: at least once (see app/telegram.py)."""
    n = 0
    for r in await _call("select", {"kind": "outbox", "status": "sending"}, limit=500):
        if due(r.get("next_at")):
            n += len(await _call("update", {**_expired(r), "status": "sending"}, _changes("pending", next_at=iso(now()))))
    return n


async def out_sent(key: str, rev: str, result: dict) -> bool:
    """sending -> sent, only with Telegram's ok in hand. The sealed content is erased."""
    row = await _get(key)
    p = {**((row or {}).get("payload") or {}), **result, "sent_at": now()}
    return bool(await _call("update", {"key": key, "status": "sending", "rev": rev},
                            _changes("sent", sealed=None, payload=p)))


async def out_failed(key: str, rev: str, error: str, attempts: int) -> str | None:
    dead = attempts >= OUT_MAX_ATTEMPTS
    row = await _get(key)
    p = {**((row or {}).get("payload") or {}), "last_error": error[:200]}
    ch = _changes("dead" if dead else "pending", payload=p, next_at=iso(now() + min(300, 2 ** attempts)))
    rows = await _call("update", {"key": key, "status": "sending", "rev": rev}, ch)
    return ch["status"] if rows else None


async def outbox_for_run(run_id: str) -> list[dict]:
    return await _call("select", {"kind": "outbox", "run_id": run_id}, limit=50)


async def outbox_counts() -> dict:
    out = {}
    for st in ("pending", "sending", "dead"):
        out[st] = len(await _call("select", {"kind": "outbox", "status": st}, limit=500))
    return out


# ------------------------------------------------------------------ retention
async def cleanup() -> dict:
    """Open rows past their expiry -> expired (kept). Delete only finished inbox rows and closed pointers past
    retention. Unfinished inbox rows, outbox rows and run evidence are never deleted here."""
    t = iso(now())
    expired = len(await _call("update", {"status": OPEN, "expires_at": ("lt", t)}, _changes("expired")))
    deleted = await _call("delete", {"kind": "update", "status": ("in", ["done", "failed"]), "expires_at": ("lt", t)})
    old = iso(now() - KEEP_CLOSED)
    deleted += await _call("delete", {"kind": ("in", ["pending", "pair"]), "status": ("in", [
        "closed", "consumed", "superseded", "expired", "answered", "cancelled", "unlinked"]), "updated_at": ("lt", old)})
    return {"expired": expired, "deleted": deleted}


# ------------------------------------------------------------------ production probe (owner-run, read/write receipt)
async def probe(url: str | None = None, key: str | None = None) -> dict:
    """Write, read, update and delete one throw-away row with the app's own configuration (or the given endpoint),
    straight on the chosen store, no fallback. Returns a receipt; never contains the key or any stored secret.
    The row is an "update" row in status "probe" with a short expiry, so cleanup() removes it even if a step fails."""
    from . import store
    url, key = url or store.URL, key or store.KEY
    b = PostgRESTBackend(url, key) if (url and key) else SQLiteBackend(sqlite_path())
    k = f"probe:{int(now() * 1000)}"
    out = {"backend": b.name, "key": k, "write": False, "read": False, "update": False, "delete": False,
           "ok": False, "error": None, "at": iso(now())}
    row = {**_row(k, "update", "probe"), "expires_at": iso(now() + 600)}
    try:
        out["write"] = bool(await b.insert(row))
        out["read"] = [r["key"] for r in await b.select({"key": k})] == [k]
        out["update"] = len(await b.update({"key": k, "status": "probe"}, _changes("done"))) == 1
        out["delete"] = await b.delete({"key": k}) == 1
        out["ok"] = all(out[s] for s in ("write", "read", "update", "delete"))
    except (Unavailable, _SchemaMissing) as e:
        out["error"] = f"{type(e).__name__}: {e}"[:200]
    return out


if __name__ == "__main__":  # python -m app.tg_state probe
    import sys
    if sys.argv[1:] != ["probe"]:
        sys.exit("usage: python -m app.tg_state probe")
    r = asyncio.run(probe())
    print(json.dumps(r, ensure_ascii=False))
    sys.exit(0 if r["ok"] else 1)


# ------------------------------------------------------------------ key inventory / migration (app/key_migration.py)
def _opens(token: str, aad: str):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    raw = base64.b64decode(token.split(":", 1)[1])
    return lambda k: AESGCM(k).decrypt(raw[:12], raw[12:], aad.encode()) is not None


def _classify(rows: list[dict], t: float) -> dict:
    """Every sealed row (the AAD of a sealed value is its row key). active: no expiry or not yet expired."""
    from . import key_authority
    out = {"sealed": 0, "current": 0, "legacy_active": 0, "legacy_expired": 0, "unreadable": [], "unclassified": []}
    for r in rows:
        if not r.get("sealed"):
            continue
        out["sealed"] += 1
        cls = key_authority.classify(KEY_INFO, _opens(r["sealed"], r["key"]))
        exp = epoch(r.get("expires_at"))
        if cls == "current":
            out["current"] += 1
        elif cls == "legacy":
            out["legacy_active" if exp is None or exp > t else "legacy_expired"] += 1
        else:
            out[cls].append(r["key"])
    return out


def _image_rows() -> tuple[list[dict], str]:
    from . import key_authority
    c, why = key_authority.sqlite_image(sqlite_path())
    if c is None:
        return [], why
    try:
        c.row_factory = sqlite3.Row
        return [dict(r) for r in c.execute("select key, sealed, expires_at from telegram_state "
                                           "where sealed is not null")], "ok"
    except sqlite3.OperationalError:
        return [], "ok"  # the table was never created
    except sqlite3.DatabaseError:
        return [], "unreadable"
    finally:
        c.close()


async def key_inventory() -> dict:
    """Read-only: Postgres through PostgREST (GET only, no cutover, no probe side effect) when configured, plus an
    in-memory image of the SQLite file when it exists (rows of an earlier fallback a cutover would move).
    Nothing is written."""
    from . import key_authority, store
    t, out = now(), {}
    if store.enabled():
        try:
            rows, read = await PostgRESTBackend(store.URL, store.KEY).scan("key,sealed,expires_at")
            out["postgres"] = {**_classify(rows, t), "read": read}
        except _SchemaMissing:
            # store enabled but the table answers "not found": never "nothing to inventory" (review F1); with
            # migration 007 a proven read needs the table, so this is an incomplete read, a blocker
            out["postgres"] = {"error": "incomplete_read: telegram_state not found (schema missing or a 404)"}
        except key_authority.IncompleteRead as e:
            out["postgres"] = {"error": f"incomplete_read: {e}"}  # fails closed: a blocker, never a count
        except Unavailable as e:
            out["postgres"] = {"error": str(e)}
    rows, why = _image_rows()
    out["sqlite"] = _classify(rows, t) if why == "ok" else why
    return out


async def migrate_keys() -> dict:
    """Window open: every sealed value still under the legacy KEK-derived key (active or expired) is decrypted and
    re-sealed under the current domain key, in the store in use. The rows come from a read proven complete
    (scan(): every page of a PostgREST table, or one SQLite transaction); an incomplete read writes nothing and
    returns "error". Compare-and-set on (key, rev); rev itself is kept
    so an open pending/ask stays valid for its holder. A row changed concurrently is counted as raced and shows up
    in the post-migration inventory. Idempotent."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from . import key_authority
    b = await backend()
    out = {"store": b.name, "resealed": 0, "raced": 0}
    try:
        rows, out["read"] = await b.scan("*")  # the whole table, proven complete, before the first write
    except key_authority.IncompleteRead as e:
        out["error"] = f"incomplete_read: {e}"  # nothing written: a partial read is never a partial migration
        return out
    old = key_authority.legacy_subkey(KEY_INFO)
    for r in rows:
        if not r.get("sealed") or old is None:
            continue
        if key_authority.classify(KEY_INFO, _opens(r["sealed"], r["key"])) != "legacy":
            continue
        raw = base64.b64decode(r["sealed"].split(":", 1)[1])
        val = json.loads(AESGCM(old).decrypt(raw[:12], raw[12:], r["key"].encode()))
        got = await b.update({"key": r["key"], "rev": r["rev"]}, {"sealed": seal(val, r["key"])})
        out["resealed" if got else "raced"] += 1
    return out
