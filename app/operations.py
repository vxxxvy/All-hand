"""Durable operations journal (سجل العمليات الدائم): the one store for owner-facing operations that are not a run's
tool call: browser hand-offs to the owner, OTP challenges, account registrations, generated tools.

Why one store: each of those flows waits for the owner (minutes, hours), survives restarts, and must never repeat a
side effect when it is picked up again. Agents are ephemeral; this state is not (rule 6).

An operation = one row: id, kind, owner, run_id, title, status, data (JSON), resume point, created/updated, an
idempotency key (unique), and a hash-chained receipt ledger (app/receipts.py, the same Ledger a run uses). Steps are
rows of their own: (op, step) is unique, and a step moves started -> done | failed | unknown exactly like a guarded
tool call in app/effects.py:
- done: the recorded result is returned, the step does not run again (replay after a restart).
- failed: nothing happened (the step said so); it may run again.
- started by a process that is gone, or unknown: it is NOT run again; the operation goes to `in_doubt` for the owner.

Transitions are declared per kind (TRANSITIONS); anything else is refused. A terminal success (`active`, `promoted`,
`resumed`, `consumed`, `done`) is refused without a receipt that names a deterministic evidence check (rule 1 + 3:
no receipt, no claim; the API answering 200 is not evidence).

Storage: SQLite (WAL) next to the vault on the data volume (AGOS_OPERATIONS_PATH). No production migration needed.
Values that are secret (an OTP code) are never put in `data` in clear: callers seal them (seal()/unseal()).
"""
from __future__ import annotations

import base64
import contextlib
import json
import os
import secrets
import sqlite3
import threading
import time

from . import receipts, vault

KEY_INFO = b"agos-operations-v1"
_LOCK = threading.Lock()

# kind -> {status: allowed next statuses}
TRANSITIONS: dict[str, dict[str, tuple[str, ...]]] = {
    "handoff": {"waiting_owner": ("owner_done", "expired", "cancelled", "failed", "session_lost"),
                "owner_done": ("resumed", "expired", "cancelled", "failed", "session_lost"),
                "resumed": ("closed",), "expired": ("closed",), "cancelled": ("closed",), "failed": ("closed",),
                "session_lost": ("closed",), "closed": ()},
    "otp": {"waiting": ("received", "expired", "cancelled"), "received": ("consumed", "expired", "cancelled"),
            "consumed": (), "expired": (), "cancelled": ()},
    "registration": {"pending": ("awaiting_owner", "failed", "revoked"),
                     "awaiting_owner": ("active", "failed", "revoked", "in_doubt"),
                     "in_doubt": ("active", "failed", "revoked"),
                     "active": ("revoked",), "failed": ("pending",), "revoked": ()},
    "toolsmith": {"draft": ("tested", "rejected"), "tested": ("awaiting_approval", "draft", "rejected"),
                  "awaiting_approval": ("promoted", "rejected", "draft"),
                  "promoted": ("revoked", "draft"), "rejected": ("draft",), "revoked": ()},
}
# a status that claims success: refused without an evidence receipt
SUCCESS = {"handoff": ("resumed",), "otp": ("consumed",), "registration": ("active",), "toolsmith": ("promoted",)}


class OpError(Exception):
    pass


def path() -> str:
    return os.environ.get("AGOS_OPERATIONS_PATH") or os.path.join(os.path.dirname(vault.path()), "operations.sqlite3")


_CONN: dict[str, sqlite3.Connection] = {}


def _db() -> sqlite3.Connection:
    p = path()
    c = _CONN.get(p)
    if c is None:
        os.makedirs(os.path.dirname(p) or ".", mode=0o700, exist_ok=True)
        c = sqlite3.connect(p, timeout=30, isolation_level=None, check_same_thread=False)
        c.execute("pragma journal_mode=wal")
        c.execute("pragma busy_timeout=30000")
        c.executescript("""
            create table if not exists ops (
              id text primary key, kind text not null, owner text not null default '', run_id text not null default '',
              title text not null default '', status text not null, data text not null default '{}',
              resume_point text not null default '', idem text unique, receipts text not null default '[]',
              created real not null, updated real not null);
            create index if not exists ops_kind_status on ops(kind, status);
            create index if not exists ops_run on ops(run_id);
            create table if not exists op_steps (
              op_id text not null, step text not null, status text not null, holder text not null default '',
              result text not null default '', started real not null, finished real, primary key (op_id, step));
        """)
        try:
            os.chmod(p, 0o600)
        except OSError:
            pass
        _CONN[p] = c
    return c


def reset() -> None:
    """Tests: forget the open connections (each test has its own file)."""
    for c in _CONN.values():
        with contextlib.suppress(Exception):
            c.close()
    _CONN.clear()


@contextlib.contextmanager
def _tx():
    with _LOCK:
        c = _db()
        c.execute("begin immediate")
        try:
            yield c
        except BaseException:
            c.execute("rollback")
            raise
        else:
            c.execute("commit")


def _row(r) -> dict | None:
    if not r:
        return None
    keys = ("id", "kind", "owner", "run_id", "title", "status", "data", "resume_point", "idem", "receipts",
            "created", "updated")
    d = dict(zip(keys, r))
    d["data"] = json.loads(d["data"] or "{}")
    d["receipts"] = json.loads(d["receipts"] or "[]")
    return d


_COLS = "id, kind, owner, run_id, title, status, data, resume_point, idem, receipts, created, updated"


def public(op: dict) -> dict:
    """What an API, a log or a message may show: never sealed values, never the raw data of secret kinds."""
    data = {k: v for k, v in (op.get("data") or {}).items() if not k.startswith("sealed") and k not in ("token_sha",)}
    led = receipts.Ledger(op["id"], op.get("receipts") or [])
    return {"id": op["id"], "kind": op["kind"], "run_id": op["run_id"], "title": op["title"], "status": op["status"],
            "resume_point": op["resume_point"], "created": int(op["created"]), "updated": int(op["updated"]),
            "data": data, "receipts": led.summary()}


# ------------------------------------------------------------------ create / read
def create(kind: str, title: str, data: dict | None = None, *, owner: str = "", run_id: str = "",
           status: str | None = None, idem: str | None = None) -> dict:
    """Idempotent on `idem`: the same key returns the existing operation (with `duplicate=True`)."""
    if kind not in TRANSITIONS:
        raise OpError("bad_kind")
    status = status or next(iter(TRANSITIONS[kind]))
    if status not in TRANSITIONS[kind]:
        raise OpError("bad_status")
    now = time.time()
    oid = "op_" + secrets.token_hex(8)
    with _tx() as c:
        if idem:
            got = _row(c.execute(f"select {_COLS} from ops where idem = ?", (idem,)).fetchone())
            if got:
                return {**got, "duplicate": True}
        led = receipts.Ledger(oid)
        led.add("op.created", kind, True, input={"title": title, "status": status}, facts={"kind": kind})
        c.execute(f"insert into ops ({_COLS}) values (?,?,?,?,?,?,?,?,?,?,?,?)",
                  (oid, kind, owner[:64], run_id[:64], " ".join(str(title).split())[:200], status,
                   json.dumps(data or {}, ensure_ascii=False), "", idem, json.dumps(led.export()), now, now))
    return get(oid)


def get(op_id: str) -> dict | None:
    with _LOCK:
        return _row(_db().execute(f"select {_COLS} from ops where id = ?", (op_id,)).fetchone())


def find(kind: str, *, status: str | tuple | None = None, run_id: str | None = None, **match) -> list[dict]:
    q, a = f"select {_COLS} from ops where kind = ?", [kind]
    if status:
        sts = (status,) if isinstance(status, str) else tuple(status)
        q += " and status in (" + ",".join("?" * len(sts)) + ")"
        a += list(sts)
    if run_id is not None:
        q += " and run_id = ?"
        a.append(run_id)
    with _LOCK:
        rows = [_row(r) for r in _db().execute(q + " order by created desc limit 500", a).fetchall()]
    return [r for r in rows if all(r["data"].get(k) == v for k, v in match.items())]


# ------------------------------------------------------------------ change
def transition(op_id: str, to: str, *, reason: str = "", data: dict | None = None, evidence: dict | None = None,
               resume_point: str | None = None, expect: str | tuple | None = None) -> dict:
    """Move an operation; append a receipt. A success status needs `evidence` = {"check": <deterministic check name>,
    "ok": True, ...}. `expect`: the status it must be in now (compare-and-set), else OpError("conflict")."""
    with _tx() as c:
        op = _row(c.execute(f"select {_COLS} from ops where id = ?", (op_id,)).fetchone())
        if not op:
            raise OpError("not_found")
        if expect is not None and op["status"] not in ((expect,) if isinstance(expect, str) else tuple(expect)):
            raise OpError("conflict")
        if op["status"] == to:
            return op  # idempotent: already there (a replay after a restart)
        if to not in TRANSITIONS[op["kind"]].get(op["status"], ()):
            raise OpError(f"bad_transition:{op['status']}->{to}")
        if to in SUCCESS.get(op["kind"], ()):
            if not (isinstance(evidence, dict) and evidence.get("ok") is True and evidence.get("check")):
                raise OpError("no_evidence")  # no receipt, no claim
        new = {**op["data"], **(data or {})}
        led = receipts.Ledger(op_id, op["receipts"])
        led.add("op.transition", op["kind"], True, input={"from": op["status"], "to": to, "reason": reason[:200]},
                output=evidence or {}, facts={"from": op["status"], "to": to,
                                              **({"evidence": evidence.get("check")} if evidence else {})})
        rp = op["resume_point"] if resume_point is None else resume_point
        c.execute("update ops set status = ?, data = ?, resume_point = ?, receipts = ?, updated = ? where id = ?",
                  (to, json.dumps(new, ensure_ascii=False), rp[:200], json.dumps(led.export()), time.time(), op_id))
    return get(op_id)


def update_data(op_id: str, data: dict, *, note: str = "", resume_point: str | None = None) -> dict:
    """Merge fields into the operation's data (a value None removes nothing: it is stored as null). The receipt
    names the fields, never their values."""
    with _tx() as c:
        op = _row(c.execute(f"select {_COLS} from ops where id = ?", (op_id,)).fetchone())
        if not op:
            raise OpError("not_found")
        new = {**op["data"], **data}
        led = receipts.Ledger(op_id, op["receipts"])
        led.add("op.data", op["kind"], True, input={"fields": sorted(data)}, facts={"note": note[:120]})
        rp = op["resume_point"] if resume_point is None else resume_point
        c.execute("update ops set data = ?, resume_point = ?, receipts = ?, updated = ? where id = ?",
                  (json.dumps(new, ensure_ascii=False), rp[:200], json.dumps(led.export()), time.time(), op_id))
    return get(op_id)


def receipt(op_id: str, kind: str, ok: bool, input=None, output=None, facts: dict | None = None) -> dict:
    with _tx() as c:
        op = _row(c.execute(f"select {_COLS} from ops where id = ?", (op_id,)).fetchone())
        if not op:
            raise OpError("not_found")
        led = receipts.Ledger(op_id, op["receipts"])
        rec = dict(led.add(kind, op["kind"], ok, input=input, output=output, facts=facts))
        c.execute("update ops set receipts = ?, updated = ? where id = ?", (json.dumps(led.export()), time.time(), op_id))
    return rec


def verify(op_id: str) -> tuple[bool, int | None]:
    op = get(op_id)
    if not op:
        raise OpError("not_found")
    try:
        return receipts.Ledger(op_id, op["receipts"]).verify()
    except receipts.LedgerBroken as e:
        return False, int(str(e).rsplit(" ", 1)[-1])


# ------------------------------------------------------------------ idempotent steps
HOLDER = f"{os.uname().nodename}:{os.getpid()}:{secrets.token_hex(4)}"


async def step(op_id: str, name: str, fn, *, retry_failed: bool = True):
    """Run `fn()` (async, returns a JSON-able result) at most once for (op, step). See the module docstring."""
    now = time.time()
    with _tx() as c:
        r = c.execute("select status, holder, result from op_steps where op_id = ? and step = ?", (op_id, name)).fetchone()
        if r:
            st, holder, res = r
            if st == "done":
                return {"replayed": True, "result": json.loads(res or "null")}
            if st == "failed" and retry_failed:
                c.execute("update op_steps set status='started', holder=?, started=?, finished=null where op_id=? and step=?",
                          (HOLDER, now, op_id, name))
            else:  # started elsewhere / unknown: whether it happened is unknown -> never repeated
                raise OpError("in_doubt")
        else:
            c.execute("insert into op_steps (op_id, step, status, holder, started) values (?,?,?,?,?)",
                      (op_id, name, "started", HOLDER, now))
    try:
        out = await fn()
    except OpStepFailed as e:  # the step says nothing happened: it may run again
        _finish_step(op_id, name, "failed", {"error": str(e)[:300]})
        raise
    except BaseException:
        _finish_step(op_id, name, "unknown", None)
        raise
    _finish_step(op_id, name, "done", out)
    return {"replayed": False, "result": out}


class OpStepFailed(Exception):
    """Raised by a step that is certain nothing external happened."""


def _finish_step(op_id: str, name: str, status: str, result) -> None:
    with _tx() as c:
        c.execute("update op_steps set status=?, result=?, finished=? where op_id=? and step=?",
                  (status, json.dumps(result, ensure_ascii=False, default=str), time.time(), op_id, name))


def steps(op_id: str) -> list[dict]:
    with _LOCK:
        rows = _db().execute("select step, status, started, finished from op_steps where op_id = ? order by started",
                             (op_id,)).fetchall()
    return [{"step": s, "status": st, "started": int(a), "finished": int(b) if b else None} for s, st, a, b in rows]


# ------------------------------------------------------------------ sealing (secret values inside an operation)
def seal(op_id: str, value: str) -> str:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    nonce = os.urandom(12)
    ct = AESGCM(vault.subkey(KEY_INFO)).encrypt(nonce, value.encode(), b"agos-op:" + op_id.encode())
    return base64.b64encode(nonce + ct).decode()


def unseal(op_id: str, blob: str) -> str:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    raw = base64.b64decode(blob)
    try:
        return AESGCM(vault.subkey(KEY_INFO)).decrypt(raw[:12], raw[12:], b"agos-op:" + op_id.encode()).decode()
    except InvalidTag as e:
        raise OpError("seal_mismatch") from e


def status() -> dict:
    try:
        with _LOCK:
            rows = _db().execute("select kind, status, count(*) from ops group by kind, status").fetchall()
        out: dict = {}
        for k, s, n in rows:
            out.setdefault(k, {})[s] = n
        return {"enabled": True, "counts": out}
    except (sqlite3.Error, OSError) as e:
        return {"enabled": False, "error": type(e).__name__}


# ------------------------------------------------------------------ periodic sweep (app/main.py lifespan)
EXPIRY_WARN_S = 86_400


async def sweep_all(now: float | None = None) -> dict:
    """Expire hand-offs and OTP challenges past their time, finish hand-offs the owner completed before a restart,
    and tell the owner once about vault secrets and browser sessions that expire within a day. Never raises."""
    out = {"handoffs": 0, "otp": 0, "notices": 0, "errors": []}
    now = now or time.time()
    try:
        from . import browser_sessions
        out["handoffs"] = await browser_sessions.sweep_handoffs()
    except Exception as e:  # noqa: BLE001
        out["errors"].append(f"handoffs:{type(e).__name__}")
    try:
        from . import mail_otp
        out["otp"] = mail_otp.sweep()
    except Exception as e:  # noqa: BLE001
        out["errors"].append(f"otp:{type(e).__name__}")
    try:
        from . import telegram
        for e in vault.expiring(EXPIRY_WARN_S, now):
            day = time.strftime("%Y-%m-%d", time.gmtime(e["expires"]))
            word = "انتهت صلاحية" if e["expired"] else "تنتهي صلاحية"
            if telegram.notify_event(f"{word} السر {e['name']} في الخزنة ({day}). دوّره أو ألغه من الإعدادات.",
                                     idem=f"vault:{e['name']}:{e['version']}:{e['expires']}"):
                out["notices"] += 1
        from . import browser_sessions
        for m in browser_sessions.listing():
            exp = m.get("expires") or 0
            if m.get("status") == "active" and exp and exp - now <= EXPIRY_WARN_S:
                if telegram.notify_event(f"تنتهي صلاحية جلسة المتصفح «{m.get('label', '')[:60]}» خلال يوم.",
                                         idem=f"bsession:{m['id']}:{exp}"):
                    out["notices"] += 1
    except Exception as e:  # noqa: BLE001
        out["errors"].append(f"notices:{type(e).__name__}")
    return out
