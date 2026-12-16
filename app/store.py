"""Run persistence: in-memory for live runs, Supabase (PostgREST) for history when configured.

A run is written when it starts, every HEARTBEAT seconds while it runs, and when it ends. A stored run that
still says "running" but is not live in this process and has a stale heartbeat was killed (restart, deploy,
crash): it is reported as "interrupted" instead of pretending to still run.

Durability (audit F4). Supabase is the only durable run store. Without it there is no durable store and nothing here
pretends otherwise: save() returns False, mode() says "none", readiness() is not ready, and app/main.py refuses to
execute a run whose first save failed. The one exception is the test suite's explicit ephemeral mode
(ephemeral_allowed(): flag + pytest process + non-production AGOS_ENV), labelled "ephemeral", never "durable".
Every write and read outcome is counted in STATE (no secrets), so a store that stopped accepting writes makes the
service not ready (readiness()) and makes runs stop instead of finishing on an unsaved state.
"""
from __future__ import annotations

import asyncio
import os
import secrets
import time

import httpx

URL = (os.environ.get("SUPABASE_URL") or "").rstrip("/")
KEY = os.environ.get("SUPABASE_SERVICE_KEY") or ""
TABLE = "runs"
HEARTBEAT = 20  # seconds between progress saves of a running run
STALE = 90  # a "running" row whose heartbeat is older than this, and that is not live here, is interrupted
LIST_LIMIT = 50
FAIL_LIMIT = 3  # consecutive failed saves (of one run, or of the store as a whole) that mean "the store is down"
RETRY_DELAY = 0.5  # seconds, times the attempt number, between retries of a start/final save
EPHEMERAL_ENV = "AGOS_RUNS_EPHEMERAL"
PROD_ENVS = ("prod", "production")
# Readiness write probe: one fixed row, upserted with a fresh nonce, read back, then deleted. Its id cannot match a
# run id (main._RUN_ID: 12 hex), it has no owner (never in an owner's history) and its status is not resumable (never
# picked by the auto-resumer). PROBE_TTL bounds how often a public /ready can cause a write (load balancers poll it).
PROBE_ID = "_agos_ready_probe"
PROBE_STATUS = "probe"
PROBE_TTL = 10.0  # seconds a probe outcome (success or failure) is reused
_PROBE_LOCK: tuple = (None, None)  # (event loop, lock): concurrent /ready calls in one loop share one probe


def _probe_lock() -> asyncio.Lock:
    global _PROBE_LOCK
    loop = asyncio.get_running_loop()
    if _PROBE_LOCK[0] is not loop:  # an asyncio.Lock belongs to one loop (tests run several)
        _PROBE_LOCK = (loop, asyncio.Lock())
    return _PROBE_LOCK[1]
STATE: dict = {"writes_ok": 0, "writes_failed": 0, "consecutive_write_failures": 0, "last_write_ok_at": None,
               "last_write_error": "", "reads_failed": 0, "last_read_error": "",
               "probe_ok": None, "probe_at": None, "probe_error": "", "probe_failures": 0, "probe_cleanup_error": ""}
SUMMARY = ("id", "goal", "status", "agents_spawned", "created_at", "finished_at", "heartbeat_at",
           "tasks_total", "tasks_done", "tasks_failed", "thread_id", "follow_up_of")


def enabled() -> bool:
    return bool(URL and KEY)


def ephemeral_allowed() -> bool:
    """True only for the test suite: runs without a durable store, labelled "ephemeral". All three must hold, so
    no production setting can turn it on: the explicit flag, a pytest process, and a non-production AGOS_ENV."""
    import sys  # noqa: PLC0415
    from . import key_authority  # noqa: PLC0415
    return (os.environ.get(EPHEMERAL_ENV) == "1" and "_pytest" in sys.modules
            and key_authority.env_name().lower() not in PROD_ENVS)


def mode() -> str:
    """supabase: durable. ephemeral: test-only, in memory, not durable. none: no store: runs cannot be recorded."""
    return "supabase" if enabled() else ("ephemeral" if ephemeral_allowed() else "none")


def _wrote(ok: bool, error: str = "") -> bool:
    if ok:
        STATE.update(writes_ok=STATE["writes_ok"] + 1, consecutive_write_failures=0, last_write_ok_at=time.time(),
                     last_write_error="")
    else:
        STATE.update(writes_failed=STATE["writes_failed"] + 1,
                     consecutive_write_failures=STATE["consecutive_write_failures"] + 1, last_write_error=error)
    return ok


def _read_failed(error: str) -> None:
    STATE.update(reads_failed=STATE["reads_failed"] + 1, last_read_error=error)


def _h() -> dict:
    return {"apikey": KEY, "Authorization": f"Bearer {KEY}", "Content-Type": "application/json",
            "Prefer": "resolution=merge-duplicates,return=minimal"}


async def save(run: dict) -> bool:
    """One upsert of the whole run (state, result, receipts and events in one row). True only on a 2xx answer."""
    if not enabled():
        return _wrote(False, "not_configured")
    row = {"id": run["id"], "goal": run["goal"], "status": run["status"], "result": run["result"],
           "data": run, "agents_spawned": run["agents_spawned"]}
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.post(f"{URL}/rest/v1/{TABLE}", headers=_h(), json=row)
        return _wrote(r.status_code < 300, "" if r.status_code < 300 else f"http_{r.status_code}")
    except httpx.HTTPError as e:
        return _wrote(False, f"connection: {type(e).__name__}")
    except (TypeError, ValueError) as e:  # a run that cannot be encoded is a failed write, not a crash
        return _wrote(False, f"encode: {type(e).__name__}")


async def load(run_id: str) -> dict | None:
    if not enabled() or run_id == PROBE_ID:  # the readiness probe row is never a run
        return None
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.get(f"{URL}/rest/v1/{TABLE}", headers=_h(), params={"id": f"eq.{run_id}", "select": "data"})
        if r.status_code != 200:
            _read_failed(f"http_{r.status_code}")
        rows = r.json() if r.status_code == 200 else []
        return rows[0]["data"] if rows else None
    except (httpx.HTTPError, ValueError, KeyError) as e:
        _read_failed(type(e).__name__)
        return None


class Unreachable(Exception):
    """The store could not be read: unknown, which is not the same as "no such run"."""


async def load_checked(run_id: str) -> dict | None:
    """Like load(), but a store that cannot be read raises Unreachable instead of looking like a missing run.
    Recovery decisions (start a run again or not) must never be taken on a guess."""
    if not enabled() or run_id == PROBE_ID:  # the readiness probe row is never a run
        return None
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.get(f"{URL}/rest/v1/{TABLE}", headers=_h(), params={"id": f"eq.{run_id}", "select": "data"})
        if r.status_code != 200:
            raise Unreachable(f"HTTP {r.status_code}")
        rows = r.json()
        return rows[0]["data"] if rows else None
    except Unreachable as e:
        _read_failed(str(e))
        raise
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
        _read_failed(type(e).__name__)
        raise Unreachable(type(e).__name__) from None


async def list_for_owner(owner: str, limit: int = LIST_LIMIT) -> list[dict] | None:
    """Summaries of the owner's stored runs, newest first. None means history could not be read."""
    if not enabled():
        return []
    select = "id,goal,status,agents_spawned," + ",".join(f"{k}:data->{k}" for k in SUMMARY[4:])
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.get(f"{URL}/rest/v1/{TABLE}", headers=_h(),
                            params={"select": select, "data->>owner": f"eq.{owner}",
                                    "status": f"neq.{PROBE_STATUS}",  # never the readiness probe row
                                    "order": "data->created_at.desc", "limit": str(limit)})
        if r.status_code != 200:
            return None
        return [{k: row.get(k) for k in SUMMARY} for row in r.json()]
    except (httpx.HTTPError, ValueError):
        return None


async def list_paused(limit: int = 20, interrupted: bool = False) -> list[dict] | None:
    """Stopped runs waiting for their model to come back (every owner): what the auto-resumer looks at.
    Only routing fields; the run itself is loaded (and its owner checked) before anything is resumed."""
    if not enabled():
        return []
    select = (
        "id,status,pause:data->pause,resumed_by:data->resumed_by,llm:data->llm,auto_resume:data->auto_resume,"
        "auto_resumes:data->auto_resumes,heartbeat_at:data->heartbeat_at,created_at:data->created_at,"
        "source:data->source")
    statuses = "paused_quota,paused_provider" + (",interrupted,running" if interrupted else "")
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.get(f"{URL}/rest/v1/{TABLE}", headers=_h(),
                            params={"select": select, "status": f"in.({statuses})",
                                    "order": "data->created_at.desc", "limit": str(limit)})
        return r.json() if r.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        return None


_CLAIMS: dict[str, str] = {}  # without a database: continuation claims of this process


async def claim_continuation(prior_id: str, new_id: str) -> bool:
    """Atomically make `new_id` the one run that continues the stopped run `prior_id`. One conditional update
    (only while resumed_by is null; already `new_id` = a relaunch of the same continuation, kept): of two processes resuming the
    same run at once, exactly one gets True; the other must not execute anything. Recorded in the stopped run's
    transitions. False also when the store cannot be written (fail closed: an unrecorded claim is not a claim)."""
    if not enabled():
        if _CLAIMS.get(prior_id, new_id) != new_id:
            return False
        _CLAIMS[prior_id] = new_id
        return True
    data = await load(prior_id)
    if not data or data.get("resumed_by") not in (None, "", new_id):
        return False
    if data.get("resumed_by") == new_id:  # this continuation relaunched under its own id: the claim is already its own
        return True
    tr = list(data.get("transitions") or [])
    tr.append({"at": round(time.time(), 3), "from": data.get("status"), "to": data.get("status"),
               "reason": f"continued by {new_id}"})
    data = {**data, "resumed_by": new_id, "transitions": tr[-200:]}
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.patch(f"{URL}/rest/v1/{TABLE}", headers={**_h(), "Prefer": "return=representation"},
                              params={"id": f"eq.{prior_id}", "select": "id", "data->>resumed_by": "is.null"},
                              json={"data": data})
        return r.status_code == 200 and bool(r.json())
    except (httpx.HTTPError, ValueError):
        return False


def effective_status(data: dict, live: bool, now: float | None = None) -> str:
    """What a stored run really is now."""
    status = data.get("status")
    if status != "running" or live:
        return status
    beat = data.get("heartbeat_at") or data.get("created_at") or 0
    return "interrupted" if (now or time.time()) - float(beat) > STALE else "running"


async def ping() -> bool:
    """True when the history database answers a one-row read (used by the monitor)."""
    if not enabled():
        return False
    try:
        async with httpx.AsyncClient(timeout=8) as c:
            r = await c.get(f"{URL}/rest/v1/{TABLE}", headers=_h(), params={"select": "id", "limit": "1"})
        if r.status_code != 200:
            _read_failed(f"http_{r.status_code}")
        return r.status_code == 200
    except httpx.HTTPError as e:
        _read_failed(type(e).__name__)
        return False


PROBE_DATA_KEYS = ("id", "status", "nonce", "at")


def probe_row(nonce: str, at: float | None = None) -> dict:
    """The whole probe row, nothing else: constants, a random nonce (32 hex, no meaning, never reused) and a
    timestamp. No owner, goal text, result, user content, key, URL or host. One fixed id, overwritten by every probe
    (upsert) and deleted after it: the table holds at most one probe row, ever, and normally none."""
    return {"id": PROBE_ID, "goal": "readiness probe", "status": PROBE_STATUS, "result": "",
            "data": {"id": PROBE_ID, "status": PROBE_STATUS, "nonce": nonce, "at": time.time() if at is None else at},
            "agents_spawned": 0}


async def _probe_once() -> tuple[bool, str]:
    """One real durable write + read-back: upsert the probe row with a fresh nonce, read it back by id, and require
    the same nonce. A read or connect alone proves nothing about writes (a read-only key, a full disk, an RLS or
    permission change all still answer reads). Then the row is deleted (like `python -m app.tg_state probe`), so
    normally no probe row is left and backups do not carry one. The delete is cleanup, not evidence: if it fails the
    one fixed row stays (overwritten by the next probe, never more than one) and the failure is recorded in
    STATE["probe_cleanup_error"]."""
    nonce = secrets.token_hex(16)
    row = probe_row(nonce)
    try:
        async with httpx.AsyncClient(timeout=8) as c:
            w = await c.post(f"{URL}/rest/v1/{TABLE}", headers=_h(), json=row)
            if w.status_code >= 300:
                return False, f"write http_{w.status_code}"
            r = await c.get(f"{URL}/rest/v1/{TABLE}", headers=_h(), params={"id": f"eq.{PROBE_ID}", "select": "data"})
            if r.status_code != 200:
                return False, f"read-back http_{r.status_code}"
            rows = r.json()
            got = (rows[0].get("data") or {}).get("nonce") if rows and isinstance(rows[0], dict) else None
            if got != nonce:
                return False, "read-back mismatch: the probe write was not stored"
            await _probe_cleanup(c)
        return True, ""
    except httpx.HTTPError as e:
        return False, f"connection: {type(e).__name__}"
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        return False, f"read-back: {type(e).__name__}"


async def _probe_cleanup(c: httpx.AsyncClient) -> None:
    try:
        d = await c.delete(f"{URL}/rest/v1/{TABLE}", headers=_h(),
                           params={"id": f"eq.{PROBE_ID}", "status": f"eq.{PROBE_STATUS}"})
        STATE["probe_cleanup_error"] = "" if d.status_code < 300 else f"delete http_{d.status_code}"
    except httpx.HTTPError as e:
        STATE["probe_cleanup_error"] = f"delete connection: {type(e).__name__}"


async def probe_write() -> bool:
    """Whether a durable write is possible now (write + read-back probe), reusing an outcome younger than PROBE_TTL.
    A fresh success is a real durable write: it clears consecutive_write_failures (otherwise a drained instance that
    gets no runs could never become ready again)."""
    async with _probe_lock():  # concurrent /ready calls share one probe
        at = STATE["probe_at"]
        if at is not None and STATE["probe_ok"] is not None and time.time() - at < PROBE_TTL:
            return bool(STATE["probe_ok"])
        ok, err = await _probe_once()
        STATE.update(probe_ok=ok, probe_at=time.time(), probe_error=err,
                     probe_failures=0 if ok else STATE["probe_failures"] + 1)
        if ok:
            STATE.update(consecutive_write_failures=0, last_write_ok_at=time.time())
        return ok


async def readiness() -> dict:
    """Production readiness of run durability. Ready only when a durable store is configured, answers a read now,
    accepts a real write that reads back (probe_write), and real run saves are not failing (FAIL_LIMIT in a row since
    the last good write). The ephemeral test mode is never ready. No secrets, no URLs."""
    m = mode()
    reasons = []
    if m != "supabase":
        reasons.append("no durable run store configured (SUPABASE_URL and SUPABASE_SERVICE_KEY)" if m == "none"
                       else "ephemeral test mode: runs are kept in memory only, not durable")
    else:
        if not await ping():
            reasons.append(f"run store read failed ({STATE['last_read_error'] or 'unknown'})")
        if not await probe_write():
            reasons.append(f"run store write probe failed ({STATE['probe_error'] or 'unknown'})")
        if STATE["consecutive_write_failures"] >= FAIL_LIMIT:
            reasons.append(f"last {STATE['consecutive_write_failures']} run saves failed ({STATE['last_write_error']})")
    return {"ready": not reasons, "backend": m, "durable": m == "supabase", "reasons": reasons,
            **{k: STATE[k] for k in ("writes_ok", "writes_failed", "consecutive_write_failures", "last_write_ok_at",
                                     "last_write_error", "reads_failed", "last_read_error", "probe_ok", "probe_at",
                                     "probe_error", "probe_failures", "probe_cleanup_error")}}
