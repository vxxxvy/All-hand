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

Integrity: every receipt carries HMAC-SHA256 with a key derived from AGOS_BYOK_KEK (RECEIPT_KEY_INFO, never written
to this database), and every row carries `seal` = HMAC over (id, kind, owner, run, status, data, resume point,
idem, receipt count, chain head). Someone who can rewrite this file but does not hold the KEK cannot change a status,
rebuild the receipt chain, or drop trailing receipts without verify() failing; a write to a row whose seal does not
match is refused (`tampered`). Without the KEK nothing here is written (fail closed).
Steps and claims are sealed the same way, and each is also recorded in its operation's sealed row (data._steps,
data._claims): editing a step or claim row breaks its seal; deleting one is detected because the sealed operation
still names it. Either way the step is not run again and the claim is not handed out again (`tampered`).
What it does not cover: an attacker with the KEK, or one who deletes or restores the operation row together with
its steps/claims (or the whole file): rollback to an older, validly sealed state needs an anchor outside this host.

Storage: SQLite (WAL) next to the vault on the data volume (AGOS_OPERATIONS_PATH). No production migration needed.
Values that are secret (an OTP code) are never put in `data` in clear: callers seal them (seal()/unseal()).
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import re
import secrets
import sqlite3
import threading
import time

from . import key_authority, receipts, vault

KEY_INFO = b"agos-operations-v1"
RECEIPT_KEY_INFO = b"agos-operations-receipts-hmac-v1"
_LOCK = threading.Lock()

# kind -> {status: allowed next statuses}
TRANSITIONS: dict[str, dict[str, tuple[str, ...]]] = {
    "handoff": {"waiting_owner": ("owner_done", "expired", "cancelled", "failed", "session_lost"),
                "owner_done": ("resumed", "expired", "cancelled", "failed", "session_lost"),
                "resumed": ("closed",), "expired": ("closed",), "cancelled": ("closed",), "failed": ("closed",),
                "session_lost": ("closed",), "closed": ()},
    "otp": {"waiting": ("received", "expired", "cancelled"), "received": ("consumed", "expired", "cancelled"),
            "consumed": (), "expired": (), "cancelled": ()},
    # owner_reported: the owner said the signup is done (a session was captured). That proves nothing about the
    # account; only verify_registration() (an independent read of the service's account page) moves it to active.
    # pending -> in_doubt: a step of the approved signup started and its effect is unknown (never repeated)
    "registration": {"pending": ("awaiting_owner", "failed", "revoked", "in_doubt"),
                     "awaiting_owner": ("owner_reported", "failed", "revoked", "in_doubt"),
                     "in_doubt": ("owner_reported", "failed", "revoked"),
                     "owner_reported": ("active", "failed", "revoked"),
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
              created real not null, updated real not null, seal text not null default '');
            create index if not exists ops_kind_status on ops(kind, status);
            create index if not exists ops_run on ops(run_id);
            create table if not exists op_steps (
              op_id text not null, step text not null, status text not null, holder text not null default '',
              result text not null default '', started real not null, finished real, seal text not null default '',
              primary key (op_id, step));
            create table if not exists op_claims (
              claim text primary key, op_id text not null, at real not null, seal text not null default '');
            create table if not exists op_quarantine (
              op_id text not null, snapshot text not null, at real not null, record text not null,
              seal text not null, primary key (op_id, snapshot));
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
            "created", "updated", "seal")
    d = dict(zip(keys, r))
    d["data"] = json.loads(d["data"] or "{}")
    d["receipts"] = json.loads(d["receipts"] or "[]")
    return d


_COLS = "id, kind, owner, run_id, title, status, data, resume_point, idem, receipts, created, updated, seal"


def _rkey():
    """The integrity signer (app/key_authority.py): local HMAC from the KEK in legacy mode, the external integrity
    authority otherwise. Without one, nothing is written unprotected."""
    try:
        return _Signer(key_authority.integrity(RECEIPT_KEY_INFO))
    except Exception as e:  # noqa: BLE001  no key / authority unreachable: refuse to write unprotected receipts
        raise OpError("no_receipt_key") from e


class _Signer:
    """The integrity signer, with every authority failure reported as OpError("no_receipt_key") (also from inside
    the receipt ledger): an operation is never written or accepted without a verified signature."""

    def __init__(self, inner):
        self._inner = inner
        self._k = getattr(inner, "_k", None)  # legacy local key (tests check it never reaches the database)

    def mac(self, msg: bytes) -> str:
        return _signed(self._inner.mac, msg)

    def verify(self, msg: bytes, tag: str) -> bool:
        return _signed(self._inner.verify, msg, tag)


def _ledger(op_id: str, stored: list | None = None) -> receipts.Ledger:
    return receipts.Ledger(op_id, stored, mac_key=_rkey())


def _row_msg(op: dict) -> bytes:
    recs = op.get("receipts") or []
    body = json.dumps([op["id"], op["kind"], op["owner"], op["run_id"], op["status"], op["data"], op["resume_point"],
                       op.get("idem"), len(recs), recs[-1]["hash"] if recs else receipts.GENESIS],
                      ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return b"agos-op-row|" + body.encode()


def _seal_of(op: dict) -> str:
    return _signed(_rkey().mac, _row_msg(op))


def _sealed(op: dict) -> bool:
    return _signed(_rkey().verify, _row_msg(op), str(op.get("seal") or ""))


def _signed(fn, *a):
    try:
        return fn(*a)
    except key_authority.KeyAuthorityError as e:  # authority down or refusing: fail closed, never "unsealed"
        raise OpError("no_receipt_key") from e


def _locked(c, op_id: str) -> dict:
    """The row inside a write transaction; refused when missing or when its seal does not match (edited outside)."""
    op = _row(c.execute(f"select {_COLS} from ops where id = ?", (op_id,)).fetchone())
    if not op:
        raise OpError("not_found")
    if not _sealed(op):
        raise OpError("tampered")
    return op


def _part_msg(tag: bytes, parts) -> bytes:
    body = json.dumps(list(parts), ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return tag + b"|" + body.encode()


def _mac(tag: bytes, *parts) -> str:
    return _signed(_rkey().mac, _part_msg(tag, parts))


def _mac_ok(seal_, tag: bytes, *parts) -> bool:
    return _signed(_rkey().verify, _part_msg(tag, parts), str(seal_ or ""))


def _reseal(c, op: dict) -> None:
    """Store op["data"] (bookkeeping such as _steps) and re-seal the row; no new receipt."""
    c.execute("update ops set data = ?, updated = ?, seal = ? where id = ?",
              (json.dumps(op["data"], ensure_ascii=False), time.time(), _seal_of(op), op["id"]))


def _put(c, op: dict, led: receipts.Ledger) -> None:
    op = {**op, "receipts": led.export()}
    c.execute("update ops set status = ?, data = ?, resume_point = ?, receipts = ?, updated = ?, seal = ? where id = ?",
              (op["status"], json.dumps(op["data"], ensure_ascii=False), op["resume_point"][:200],
               json.dumps(op["receipts"]), time.time(), _seal_of(op), op["id"]))


def public(op: dict) -> dict:
    """What an API, a log or a message may show: never sealed values, never the raw data of secret kinds."""
    data = {k: v for k, v in (op.get("data") or {}).items()
            if not k.startswith(("sealed", "_")) and k not in ("token_sha",)}
    try:
        summary = _ledger(op["id"], op.get("receipts") or []).summary()
    except (receipts.LedgerBroken, OpError) as e:
        summary = {"count": len(op.get("receipts") or []), "chain_ok": False, "error": str(e)[:80]}
    else:
        if not _sealed(op):
            summary = {**summary, "chain_ok": False, "row_sealed": False}
    return {"id": op["id"], "kind": op["kind"], "run_id": op["run_id"], "title": op["title"], "status": op["status"],
            "resume_point": op["resume_point"], "created": int(op["created"]), "updated": int(op["updated"]),
            "data": data, "receipts": summary}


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
        led = _ledger(oid)
        led.add("op.created", kind, True, input={"title": title, "status": status}, facts={"kind": kind})
        row = {"id": oid, "kind": kind, "owner": owner[:64], "run_id": run_id[:64], "status": status,
               "data": json.loads(json.dumps(data or {}, ensure_ascii=False)), "resume_point": "", "idem": idem,
               "receipts": led.export()}
        c.execute(f"insert into ops ({_COLS}) values (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (oid, kind, owner[:64], run_id[:64], " ".join(str(title).split())[:200], status,
                   json.dumps(data or {}, ensure_ascii=False), "", idem, json.dumps(led.export()), now, now,
                   _seal_of(row)))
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
               resume_point: str | None = None, expect: str | tuple | None = None, claim: str | None = None) -> dict:
    """Move an operation; append a receipt. A success status needs `evidence` = {"check": <deterministic check name>,
    "ok": True, ...}. `expect`: the status it must be in now (compare-and-set), else OpError("conflict").
    `claim`: a value that may belong to one operation only (e.g. the mail an OTP came from). It is inserted into
    op_claims (primary key) in the same transaction as the move: if another operation holds it, nothing changes and
    OpError("claimed") is raised. The reservation and the move commit together or not at all."""
    with _tx() as c:
        op = _locked(c, op_id)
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
        if claim is not None:
            csha = _claim(c, op_id, claim)
            new["_claims"] = sorted(set(op["data"].get("_claims") or []) | {csha})
        led = _ledger(op_id, op["receipts"])
        led.add("op.transition", op["kind"], True, input={"from": op["status"], "to": to, "reason": reason[:200]},
                output=evidence or {}, facts={"from": op["status"], "to": to,
                                              **({"evidence": evidence.get("check")} if evidence else {})})
        rp = op["resume_point"] if resume_point is None else resume_point
        _put(c, {**op, "status": to, "data": json.loads(json.dumps(new, ensure_ascii=False)), "resume_point": rp[:200]},
             led)
    return get(op_id)


def _claim(c, op_id: str, claim: str) -> str:
    """Reserve `claim` for op_id inside the caller's transaction. OpError("claimed") when a validly sealed claim
    exists; OpError("tampered") when the claim row was edited, or deleted while a sealed operation still names it."""
    csha = hashlib.sha256(claim.encode()).hexdigest()
    row = c.execute("select op_id, at, seal from op_claims where claim = ?", (csha,)).fetchone()
    if row:
        holder, at, seal_ = row
        if not _mac_ok(seal_, b"agos-op-claim", csha, holder, at):
            raise OpError("tampered")
        raise OpError("claimed")
    for other in c.execute(f"select {_COLS} from ops where data like ?", (f'%"{csha}"%',)).fetchall():
        o = _row(other)
        if csha in (o["data"].get("_claims") or []):
            raise OpError("tampered")  # its claim row is gone but the sealed operation still holds the claim
    at = time.time()
    try:
        c.execute("insert into op_claims (claim, op_id, at, seal) values (?,?,?,?)",
                  (csha, op_id, at, _mac(b"agos-op-claim", csha, op_id, at)))
    except sqlite3.IntegrityError as e:
        raise OpError("claimed") from e
    return csha


def update_data(op_id: str, data: dict, *, note: str = "", resume_point: str | None = None) -> dict:
    """Merge fields into the operation's data (a value None removes nothing: it is stored as null). The receipt
    names the fields, never their values."""
    with _tx() as c:
        op = _locked(c, op_id)
        new = {**op["data"], **data}
        led = _ledger(op_id, op["receipts"])
        led.add("op.data", op["kind"], True, input={"fields": sorted(data)}, facts={"note": note[:120]})
        rp = op["resume_point"] if resume_point is None else resume_point
        _put(c, {**op, "data": json.loads(json.dumps(new, ensure_ascii=False)), "resume_point": rp[:200]}, led)
    return get(op_id)


def receipt(op_id: str, kind: str, ok: bool, input=None, output=None, facts: dict | None = None) -> dict:
    with _tx() as c:
        op = _locked(c, op_id)
        led = _ledger(op_id, op["receipts"])
        rec = dict(led.add(kind, op["kind"], ok, input=input, output=output, facts=facts))
        _put(c, op, led)
    return rec


def verify(op_id: str) -> tuple[bool, int | None]:
    op = get(op_id)
    if not op:
        raise OpError("not_found")
    """(True, None) only when every receipt's chain hash and keyed MAC match and the row seal matches.
    (False, k): receipt k is broken; (False, 0): the receipts are intact but the row (status, data, count) is not."""
    try:
        ok, at = _ledger(op_id, op["receipts"]).verify()
    except receipts.LedgerBroken as e:
        return False, int(str(e).rsplit(" ", 1)[-1])
    if ok and not _sealed(op):
        return False, 0
    return ok, at


# ------------------------------------------------------------------ idempotent steps
HOLDER = f"{os.uname().nodename}:{os.getpid()}:{secrets.token_hex(4)}"


def _step_seal(op_id: str, name: str, status: str, result: str) -> str:
    return _mac(b"agos-op-step", op_id, name, status, result)


def _step_mark(status: str, result: str) -> dict:
    return {"s": status, "r": hashlib.sha256((result or "").encode()).hexdigest()[:32]}


def _step_row(c, op: dict, name: str):
    """(status, result) of a step, checked against its own seal and against the sealed operation's record of it.
    None when the step never started. OpError("tampered") when the row was edited or deleted."""
    mark = (op["data"].get("_steps") or {}).get(name)
    r = c.execute("select status, result, seal from op_steps where op_id = ? and step = ?", (op["id"], name)).fetchone()
    if not r:
        if mark:
            raise OpError("tampered")  # deleted: the operation says it started
        return None
    st, res, seal_ = r
    if (not _mac_ok(seal_, b"agos-op-step", op["id"], name, st, res or "")
            or mark != _step_mark(st, res or "")):
        raise OpError("tampered")
    return st, res


def _write_step(c, op: dict, name: str, status: str, result: str, *, insert: bool = False, now: float | None = None):
    seal_ = _step_seal(op["id"], name, status, result)
    if insert:
        c.execute("insert into op_steps (op_id, step, status, holder, result, started, seal) values (?,?,?,?,?,?,?)",
                  (op["id"], name, status, HOLDER, result, now or time.time(), seal_))
    elif status == "started":
        c.execute("update op_steps set status=?, holder=?, result=?, started=?, finished=null, seal=? "
                  "where op_id=? and step=?", (status, HOLDER, result, now or time.time(), seal_, op["id"], name))
    else:
        c.execute("update op_steps set status=?, result=?, finished=?, seal=? where op_id=? and step=?",
                  (status, result, time.time(), seal_, op["id"], name))
    op["data"] = {**op["data"], "_steps": {**(op["data"].get("_steps") or {}), name: _step_mark(status, result)}}
    _reseal(c, op)


async def step(op_id: str, name: str, fn, *, retry_failed: bool = True):
    """Run `fn()` (async, returns a JSON-able result) at most once for (op, step). See the module docstring.
    A step row (or its record in the sealed operation) that was edited or deleted raises OpError("tampered"): the
    step is not run again, exactly like in_doubt."""
    now = time.time()
    with _tx() as c:
        op = _locked(c, op_id)
        got = _step_row(c, op, name)
        if got:
            st, res = got
            if st == "done":
                return {"replayed": True, "result": json.loads(res or "null")}
            if st == "failed" and retry_failed:
                _write_step(c, op, name, "started", "", now=now)
            else:  # started elsewhere / unknown: whether it happened is unknown -> never repeated
                raise OpError("in_doubt")
        else:
            _write_step(c, op, name, "started", "", insert=True, now=now)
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
        op = _locked(c, op_id)
        got = _step_row(c, op, name)
        if not got or got[0] != "started":
            raise OpError("tampered")  # only a step this process started can finish
        _write_step(c, op, name, status, json.dumps(result, ensure_ascii=False, default=str))


def steps(op_id: str) -> list[dict]:
    with _LOCK:
        rows = _db().execute("select step, status, started, finished from op_steps where op_id = ? order by started",
                             (op_id,)).fetchall()
    return [{"step": s, "status": st, "started": int(a), "finished": int(b) if b else None} for s, st, a, b in rows]


# ------------------------------------------------------------------ integrity migration (app/key_migration.py)
def _verified_under(c, op: dict, signer) -> bool:
    """Row seal, receipt chain (with its MACs), step seals and claim seals all verify under `signer`."""
    try:
        if not signer.verify(_row_msg(op), str(op.get("seal") or "")):
            return False
        receipts.Ledger(op["id"], op.get("receipts") or [], mac_key=signer)
        for name, st, res, seal_ in c.execute("select step, status, result, seal from op_steps where op_id = ?",
                                              (op["id"],)).fetchall():
            if not signer.verify(_part_msg(b"agos-op-step", [op["id"], name, st, res or ""]), str(seal_ or "")):
                return False
        for csha, at, seal_ in c.execute("select claim, at, seal from op_claims where op_id = ?", (op["id"],)):
            if not signer.verify(_part_msg(b"agos-op-claim", [csha, op["id"], at]), str(seal_ or "")):
                return False
    except (receipts.LedgerBroken, key_authority.KeyAuthorityError):
        return False
    return True


def _terminal(op: dict) -> bool:
    return not TRANSITIONS.get(op["kind"], {}).get(op["status"], ())


def _sealed_fields(op: dict) -> list[str]:
    """Keys of `data` holding a value sealed with seal() (by convention their name starts with "sealed")."""
    return sorted(k for k, v in (op.get("data") or {}).items() if k.startswith("sealed") and isinstance(v, str) and v)


def _opens(op_id: str, blob: str):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    raw = base64.b64decode(blob)
    return lambda k: AESGCM(k).decrypt(raw[:12], raw[12:], b"agos-op:" + op_id.encode()) is not None


# Unverifiable rows (no key verifies their seals: edited outside the journal, or damaged). Nothing in them is trusted,
# so the "sealed*" naming convention is not trusted either: the raw `data` column (where seal() values are stored,
# see the module docstring) is scanned as text. Every maximal run of the base64 alphabet long enough to hold a
# seal() value (12-byte nonce + 16-byte tag: >= 40 characters) is a token, classified by trying to open it under
# the current domain key and the legacy KEK-derived key with the row's own AAD, then with the AAD of every other
# journal row (a value moved between rows is still found):
#   current      opens under the current key            (survives the closure)
#   legacy       opens under the legacy key             (unreadable once the KEK is gone: blocks)
#   plain        hex digest-shaped, opens under neither (a hash: not a ciphertext of this journal)
#   foreign      base64, opens under neither, window open: provably not a journal value under any journal AAD
#   unclassified window closed and not current: legacy cannot be told from anything else (blocks)
# Such a row is never re-signed, never re-encrypted in place and never made valid again. It blocks the closure
# until the owner quarantines it explicitly (quarantine(): window open only), which records, signed by the
# integrity authority as a custody record of untrusted content, the SHA-256 of the row as found (ops + steps +
# claims), the class of every token (by SHA-256, never the value) and, for each legacy token, a copy re-encrypted
# under a separate quarantine domain key so the evidence stays readable after the KEK is removed. The row itself is
# left as it is (not deleted, not moved, not rewritten). A quarantine stops blocking only while the row still has
# that exact hash, its record verifies and every legacy token's copy opens; foreign tokens need an explicit
# acknowledgement recorded in it.
QUARANTINE_INFO = b"agos-operations-quarantine-v1"
_TOKEN = re.compile(r"[A-Za-z0-9+/]{38,}={0,2}")
_HEXRUN = re.compile(r"^[0-9a-f]+$")
_RAW_COLS = ("id", "kind", "owner", "run_id", "title", "status", "data", "resume_point", "idem", "receipts",
             "created", "updated", "seal")


def _aead_try(raw: bytes, aad: bytes, k) -> bytes | None:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: PLC0415
    if k is None or len(raw) < 28:
        return None
    try:
        return AESGCM(k).decrypt(raw[:12], raw[12:], aad)
    except Exception:  # noqa: BLE001  a wrong key / AAD is just "does not open"
        return None


def _keys_now() -> tuple:
    cur = key_authority.domain_key(KEY_INFO, create=False) if key_authority.external() else None
    return cur, key_authority.legacy_subkey(KEY_INFO)


def _token_class(tok: str, own: str, ids: list[str], cur, old) -> tuple[str, str | None]:
    """(class, AAD op id that opened it). See the block comment above."""
    try:
        raw = base64.b64decode(tok, validate=True)
    except ValueError:
        raw = b""
    for oid in [own] + [i for i in ids if i != own]:
        aad = b"agos-op:" + oid.encode()
        if _aead_try(raw, aad, cur) is not None:
            return "current", oid
        if _aead_try(raw, aad, old) is not None:
            return "legacy", oid
    if _HEXRUN.match(tok):
        return "plain", None
    return ("foreign" if old is not None else "unclassified"), None


def _tok_sha(tok: str) -> str:
    return hashlib.sha256(b"agos-op-token|" + tok.encode()).hexdigest()


def _scan_tokens(raw_data, own: str, ids: list[str], cur, old) -> dict[str, tuple[str, str | None, str]]:
    """{token sha256: (class, opener op id, token)} for the raw data column of an untrusted row."""
    out = {}
    for m in _TOKEN.finditer(str(raw_data or "")):
        tok = m.group(0)
        cls, oid = _token_class(tok, own, ids, cur, old)
        out[_tok_sha(tok)] = (cls, oid, tok)
    return out


def _snapshot_sha(c, raw: tuple) -> str:
    """The row as found: every column of ops, op_steps and op_claims for its id, as stored."""
    oid = raw[0]
    steps = c.execute("select op_id, step, status, holder, result, started, finished, seal from op_steps "
                      "where op_id = ? order by step", (oid,)).fetchall()
    claims = c.execute("select claim, op_id, at, seal from op_claims where op_id = ? order by claim",
                       (oid,)).fetchall()
    body = json.dumps([list(raw), [list(x) for x in steps], [list(x) for x in claims]], ensure_ascii=False,
                      separators=(",", ":"), default=repr)
    return hashlib.sha256(b"agos-op-snapshot|" + body.encode()).hexdigest()


def _q_msg(rec: dict) -> bytes:
    return b"agos-op-quarantine|" + key_authority.canon(rec)


def _q_records(c) -> dict[str, list[dict]]:
    try:
        rows = c.execute("select op_id, snapshot, record, seal from op_quarantine order by at").fetchall()
    except sqlite3.OperationalError:
        return {}  # a journal written before quarantine existed
    out: dict[str, list[dict]] = {}
    for oid, snap, rec, seal_ in rows:
        try:
            d = json.loads(rec)
        except ValueError:
            d = None
        out.setdefault(oid, []).append({"snapshot": snap, "record": d, "seal": seal_})
    return out


def _q_state(entries: list[dict], snap: str, new) -> str:
    """ok | none | changed | bad_record | unrecovered | foreign_unacknowledged, for the row as it is now."""
    if not entries:
        return "none"
    match = [e for e in entries if e["snapshot"] == snap]
    if not match:
        return "changed"  # quarantined, then edited again: the record no longer describes the row
    e = match[-1]
    rec = e["record"]
    try:
        if not isinstance(rec, dict) or rec.get("snapshot_sha256") != snap or not new.verify(_q_msg(rec), e["seal"]):
            return "bad_record"
    except key_authority.KeyAuthorityError:
        return "bad_record"
    qk = key_authority.domain_key(QUARANTINE_INFO, create=False) if key_authority.external() else None
    for tsha, t in (rec.get("tokens") or {}).items():
        if t.get("class") in ("unclassified",):
            return "bad_record"
        if t.get("class") == "foreign" and not rec.get("foreign_acknowledged"):
            return "foreign_unacknowledged"
        if t.get("class") == "legacy":
            ct = (rec.get("recovered") or {}).get(tsha)
            raw = base64.b64decode(ct) if isinstance(ct, str) else b""
            if _aead_try(raw, b"agos-opq:" + rec["op_id"].encode() + b"|" + tsha.encode(), qk) is None:
                return "unrecovered"
    return "ok"


def _classify_rows(c, old, new) -> tuple[dict, list]:
    out = {"rows": 0, "rows_current": 0, "rows_legacy_open": 0, "rows_legacy_terminal": 0,
           "rows_unverifiable": [], "rows_unverifiable_unsettled": [], "unverifiable": [],
           "sealed_current": 0, "sealed_legacy_open": 0, "sealed_legacy_terminal": 0,
           "sealed_unreadable": [], "sealed_unclassified": []}
    plan = []
    raws = c.execute(f"select {_COLS} from ops order by created, id").fetchall()
    ids = [r[0] for r in raws]
    cur, oldk = _keys_now()
    quarantine = _q_records(c)
    for r in raws:
        out["rows"] += 1
        try:
            op = _row(r)
        except (ValueError, TypeError):
            op = None  # unparseable: unverifiable by definition
        integ = None
        if op is not None:
            term = "terminal" if _terminal(op) else "open"
            if _verified_under(c, op, new):
                integ = "current"
            elif old is not None and _verified_under(c, op, old):
                integ = "legacy"
        if integ is None:
            # Unverifiable: the content is scanned (not trusted, not skipped), never re-signed.
            toks = _scan_tokens(r[_RAW_COLS.index("data")], r[0], ids, cur, oldk)
            counts = {k: 0 for k in ("current", "legacy", "plain", "foreign", "unclassified")}
            for cls, _, _ in toks.values():
                counts[cls] += 1
            q = _q_state(quarantine.get(r[0]) or [], _snapshot_sha(c, r), new)
            out["rows_unverifiable"].append(r[0])
            out["unverifiable"].append({"id": r[0], "tokens": counts, "quarantine": q})
            if q != "ok":
                out["rows_unverifiable_unsettled"].append(r[0])
            continue
        out["rows_current" if integ == "current" else f"rows_legacy_{term}"] += 1
        legacy_fields = []
        for f in _sealed_fields(op):
            cls = key_authority.classify(KEY_INFO, _opens(op["id"], op["data"][f]))
            if cls == "current":
                out["sealed_current"] += 1
            elif cls == "legacy":
                out[f"sealed_legacy_{term}"] += 1
                legacy_fields.append(f)
            else:
                out[f"sealed_{cls}"].append(f"{op['id']}:{f}")
        plan.append((op, integ, legacy_fields))
    out["quarantined"] = sorted(i for i, v in quarantine.items() if v)
    return out, plan


def inventory(old, new) -> dict:
    """Read-only key inventory of the journal: an in-memory image of the database (no -wal/-shm, no lock, nothing
    written). Rows: current (all seals verify under `new`), legacy (verify under `old`, split open/terminal),
    unverifiable (content scanned token by token, with its quarantine state; unsettled ones block the closure).
    Sealed values in `data` of verified rows (OTP codes): current / legacy (open or terminal operation) /
    unreadable / unclassified."""
    c, why = key_authority.sqlite_image(path())
    if c is None:
        return {"file": why, "rows": 0} if why == "absent" else {"file": why, "error": why}
    try:
        out, _ = _classify_rows(c, old, new)
    finally:
        c.close()
    out["file"] = "ok"
    return out


def quarantine(op_id: str, reason: str, *, ack_foreign: bool = False) -> dict:
    """The explicit, audited settlement of one unverifiable row (python -m app.key_migration --quarantine-op).
    Window open only (the legacy key is needed to classify and recover its tokens). Refused for a row that
    verifies (migrate it instead). The row is not changed. Writes one custody record (see the block comment
    above) and returns a receipt of counts and hashes: no value, no key."""
    reason = (reason or "").strip()
    if not reason:
        raise OpError("reason_required")
    if key_authority.legacy_kek() is None:
        raise OpError("window_closed")  # cannot tell legacy from foreign without the legacy key
    cur, oldk = _keys_now()
    if oldk is None:
        raise OpError("window_closed")
    new = key_authority.integrity()
    old = key_authority.legacy_integrity(RECEIPT_KEY_INFO)
    with key_authority.maintenance(), _tx() as c:
        c.execute("create table if not exists op_quarantine (op_id text not null, snapshot text not null, "
                  "at real not null, record text not null, seal text not null, primary key (op_id, snapshot))")
        r = c.execute(f"select {_COLS} from ops where id = ?", (op_id,)).fetchone()
        if not r:
            raise OpError("not_found")
        try:
            op = _row(r)
        except (ValueError, TypeError):
            op = None
        if op is not None and (_verified_under(c, op, new) or (old is not None and _verified_under(c, op, old))):
            raise OpError("row_verifies")
        snap = _snapshot_sha(c, r)
        if c.execute("select 1 from op_quarantine where op_id = ? and snapshot = ?", (op_id, snap)).fetchone():
            raise OpError("already_quarantined")
        ids = [x[0] for x in c.execute("select id from ops").fetchall()]
        toks = _scan_tokens(r[_RAW_COLS.index("data")], op_id, ids, cur, oldk)
        if any(cls == "foreign" for cls, _, _ in toks.values()) and not ack_foreign:
            raise OpError("foreign_tokens_need_acknowledgement")
        if any(cls == "unclassified" for cls, _, _ in toks.values()):
            raise OpError("unclassified_tokens")
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: PLC0415
        qk = key_authority.domain_key(QUARANTINE_INFO)
        tokens, recovered = {}, {}
        for tsha, (cls, oid, tok) in sorted(toks.items()):
            tokens[tsha] = {"class": cls, "aad_op": oid}
            if cls == "legacy":
                raw = base64.b64decode(tok, validate=True)
                pt = _aead_try(raw, b"agos-op:" + oid.encode(), oldk)
                nonce = os.urandom(12)
                recovered[tsha] = base64.b64encode(nonce + AESGCM(qk).encrypt(
                    nonce, pt, b"agos-opq:" + op_id.encode() + b"|" + tsha.encode())).decode()
        rec = {"v": 1, "op_id": op_id, "at": int(time.time()), "reason": reason[:500], "trusted": False,
               "snapshot_sha256": snap, "tokens": tokens, "recovered": recovered,
               "foreign_acknowledged": bool(ack_foreign), "env": key_authority.env_name()}
        c.execute("insert into op_quarantine (op_id, snapshot, at, record, seal) values (?, ?, ?, ?, ?)",
                  (op_id, snap, time.time(), json.dumps(rec, sort_keys=True), new.mac(_q_msg(rec))))
    counts = {}
    for t in tokens.values():
        counts[t["class"]] = counts.get(t["class"], 0) + 1
    return {"op_id": op_id, "snapshot_sha256": snap, "tokens": counts, "recovered": len(recovered),
            "row_changed": False}


def quarantine_open(op_id: str, token_sha: str) -> str:
    """Owner review: a legacy value recovered from a quarantined (untrusted) row. Never fed back to the journal."""
    with _LOCK:
        rows = _db().execute("select record from op_quarantine where op_id = ? order by at", (op_id,)).fetchall()
    for (rec,) in reversed(rows):
        ct = (json.loads(rec).get("recovered") or {}).get(token_sha)
        if ct:
            raw = base64.b64decode(ct)
            pt = _aead_try(raw, b"agos-opq:" + op_id.encode() + b"|" + token_sha.encode(),
                           key_authority.domain_key(QUARANTINE_INFO, create=False))
            if pt is not None:
                return pt.decode()
    raise OpError("not_recovered")


def migrate_integrity(old, new, *, apply: bool = False) -> dict:
    """Move the journal from the legacy keys to the external authorities. For each row that verifies under `new`
    or `old` (a row edited outside the journal is reported unverifiable and never laundered into a valid
    signature): every sealed value still under the legacy KEK-derived key is decrypted and RE-ENCRYPTED under the
    current domain key (re-signing alone would leave it readable only with the KEK), then the row, receipts,
    steps and claims are re-signed by `new`. Rows already current with no legacy value are skipped: idempotent.
    Dry run (apply=False) is inventory(): read-only."""
    if not apply:
        inv = inventory(old, new)
        return {"current": inv.get("rows_current", 0),
                "migrated": inv.get("rows_legacy_open", 0) + inv.get("rows_legacy_terminal", 0),
                "unverifiable": inv.get("rows_unverifiable", []), "inventory": inv}
    out = {"current": 0, "migrated": 0, "reencrypted": 0, "unverifiable": []}
    with _tx() as c:
        inv, plan = _classify_rows(c, old, new)
        out["unverifiable"] = inv["rows_unverifiable"]
        for op, integ, legacy_fields in plan:
            if integ == "current" and not legacy_fields:
                out["current"] += 1
                continue
            out["migrated"] += 1
            if legacy_fields:
                oldk = key_authority.legacy_subkey(KEY_INFO)
                from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: PLC0415
                for f in legacy_fields:
                    raw = base64.b64decode(op["data"][f])
                    v = AESGCM(oldk).decrypt(raw[:12], raw[12:], b"agos-op:" + op["id"].encode())
                    op["data"][f] = seal(op["id"], v.decode())
                    out["reencrypted"] += 1
            for rec in op["receipts"]:
                if rec.get("mac"):
                    rec["mac"] = new.mac(f"agos-receipt|{op['id']}|{rec['hash']}".encode())
            for name, st, res in c.execute("select step, status, result from op_steps where op_id = ?",
                                           (op["id"],)).fetchall():
                c.execute("update op_steps set seal = ? where op_id = ? and step = ?",
                          (new.mac(_part_msg(b"agos-op-step", [op["id"], name, st, res or ""])), op["id"], name))
            for csha, at in c.execute("select claim, at from op_claims where op_id = ?", (op["id"],)).fetchall():
                c.execute("update op_claims set seal = ? where claim = ?",
                          (new.mac(_part_msg(b"agos-op-claim", [csha, op["id"], at])), csha))
            c.execute("update ops set data = ?, receipts = ?, seal = ? where id = ?",
                      (json.dumps(op["data"], ensure_ascii=False), json.dumps(op["receipts"]),
                       new.mac(_row_msg(op)), op["id"]))
    return out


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
    for k in vault.subkeys(KEY_INFO):  # current key, then the legacy one inside the migration window
        try:
            return AESGCM(k).decrypt(raw[:12], raw[12:], b"agos-op:" + op_id.encode()).decode()
        except InvalidTag:
            continue
    raise OpError("seal_mismatch")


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
    try:  # owner_reported signups: the independent check at the service (never active without it)
        from . import accounts
        out["verified"] = await accounts.verify_pending()
    except Exception as e:  # noqa: BLE001
        out["errors"].append(f"verify:{type(e).__name__}")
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
