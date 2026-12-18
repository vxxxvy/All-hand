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

from . import egress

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
# Readiness write probe: one row PER INSTANCE (process), upserted with a fresh nonce, read back, then deleted. With a
# single fixed id two instances overwrote and deleted each other's row, so one of them read back the other's nonce (or
# nothing) and reported a false NOT READY (review 580-M1). The id is PROBE_PREFIX + this process's INSTANCE_ID, so an
# instance only ever writes, reads and deletes its own row. It cannot match a run id (main._RUN_ID: 12 hex), it has no
# owner (never in an owner's history) and its status is not resumable (never picked by the auto-resumer). PROBE_TTL
# bounds how often a public /ready can cause a write (load balancers poll it).
INSTANCE_ID = secrets.token_hex(8)  # random per process: no host name, address or other identifying content
PROBE_PREFIX = "_agos_ready_probe"
PROBE_ID = f"{PROBE_PREFIX}_{INSTANCE_ID}"
PROBE_STATUS = "probe"
PROBE_TTL = 10.0  # seconds a probe outcome (success or failure) is reused
# Review 580-L1: FAIL_LIMIT failed run saves in a row keep /ready at 503 for SAVE_FAIL_WINDOW after the latest one,
# whatever the probe says (a probe once reset the streak, so the rule held only for PROBE_TTL). Only a successful
# RUN save ends the streak. A drained instance gets no runs: after the window, its probe alone decides again.
SAVE_FAIL_WINDOW = 120.0
# Review 580-L2: a crashed or replaced instance leaves its own probe row behind (one per instance id). Every successful
# probe deletes probe rows of OTHER instances whose `at` is older than this (never its own, never a non-probe row).
PROBE_STALE_AFTER = 3600.0
_PROBE_LOCK: tuple = (None, None)  # (event loop, lock): concurrent /ready calls in one loop share one probe


def _probe_lock() -> asyncio.Lock:
    global _PROBE_LOCK
    loop = asyncio.get_running_loop()
    if _PROBE_LOCK[0] is not loop:  # an asyncio.Lock belongs to one loop (tests run several)
        _PROBE_LOCK = (loop, asyncio.Lock())
    return _PROBE_LOCK[1]
STATE: dict = {"writes_ok": 0, "writes_failed": 0, "consecutive_write_failures": 0, "last_write_ok_at": None,
               "last_write_error": "", "last_write_failed_at": None, "stale_probes_removed": 0, "reads_failed": 0, "last_read_error": "",
               "probe_ok": None, "probe_at": None, "probe_error": "", "probe_failures": 0, "probe_cleanup_error": "",
               "write_conflicts": 0, "last_conflict": ""}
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


def _wrote(ok: bool, error: str = "", conflict: bool = False) -> bool:
    """Run-save health. A conflict (another writer owns the run) is counted as a failed save but is not a store
    failure, so it does not extend consecutive_write_failures (review 580-L1); it is counted in write_conflicts."""
    if ok:
        STATE.update(writes_ok=STATE["writes_ok"] + 1, consecutive_write_failures=0, last_write_ok_at=time.time(),
                     last_write_error="")
    elif conflict:
        STATE.update(writes_failed=STATE["writes_failed"] + 1, last_write_error=error)
    else:
        STATE.update(writes_failed=STATE["writes_failed"] + 1, last_write_failed_at=time.time(),
                     consecutive_write_failures=STATE["consecutive_write_failures"] + 1, last_write_error=error)
    return ok


def _read_failed(error: str) -> None:
    STATE.update(reads_failed=STATE["reads_failed"] + 1, last_read_error=error)


def is_probe_id(run_id) -> bool:
    """Any instance's readiness probe row (and the pre-instance fixed id): never a run."""
    return isinstance(run_id, str) and run_id.startswith(PROBE_PREFIX)


# Optimistic concurrency (review 580-M2). Every stored run carries data.rev, a counter this module increments on every
# write. A writer only overwrites the row if the stored rev is still the one it last wrote (conditional PATCH on
# data->>rev); otherwise the write is refused as a conflict: another writer (another instance, or a newer launch of the
# same run id) has written since, and the stale writer must stop instead of silently erasing that state.
# _REVS: the rev this process last wrote for each run id it writes. _UNSAVED: run ids whose latest save failed.
# _CONFLICTED: run ids this process lost to another writer (it must not act for them any more).
_REVS: dict[str, int] = {}
_UNSAVED: set[str] = set()
_CONFLICTED: set[str] = set()
_SAVE_LOCKS: dict[str, tuple] = {}  # run id -> (event loop, lock): saves of one run by this process are sequential


def begin_writer(run_id: str) -> None:
    """A new launch of `run_id` in this process: it must read the stored rev again before its first write."""
    _REVS.pop(run_id, None)
    _UNSAVED.discard(run_id)
    _CONFLICTED.discard(run_id)


def reset_writers() -> None:
    """Forget every per-run writer state of this process (tests; a fresh process starts like this)."""
    _REVS.clear()
    _UNSAVED.clear()
    _CONFLICTED.clear()
    _SAVE_LOCKS.clear()


def mark_unsaved(run_id: str) -> None:
    _UNSAVED.add(run_id)


def conflicted() -> frozenset:
    return frozenset(_CONFLICTED)


def effects_blocked(run_id: str) -> str:
    """Why an external side effect of this run must not run now, or "" (review 580-M3): its latest save failed, or
    another writer took the run over. Fail closed: the action would happen on a state nobody can recover.
    The test-only ephemeral mode (no store by construction, ephemeral_allowed) tolerates failed saves, as before."""
    if mode() == "ephemeral":
        return ""
    if run_id in _CONFLICTED:
        return "another writer took over this run (stale writer)"
    if run_id in _UNSAVED:
        return "the run's latest state could not be saved to the durable store"
    return ""


def _save_lock(run_id: str) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    cur = _SAVE_LOCKS.get(run_id)
    if cur is None or cur[0] is not loop:
        cur = (loop, asyncio.Lock())
        _SAVE_LOCKS[run_id] = cur
    return cur[1]


def _conflict(run_id: str, why: str) -> bool:
    _CONFLICTED.add(run_id)
    STATE.update(write_conflicts=STATE["write_conflicts"] + 1, last_conflict=why)
    return _wrote(False, f"conflict: {why}", conflict=True)


def _rev_of(data) -> int:
    try:
        return int((data or {}).get("rev") or 0)
    except (TypeError, ValueError):
        return -1  # unreadable rev: never matches, so the write is refused rather than guessed


def _h() -> dict:
    return {"apikey": KEY, "Authorization": f"Bearer {KEY}", "Content-Type": "application/json",
            "Prefer": "resolution=merge-duplicates,return=minimal"}


async def save(run: dict) -> bool:
    """One write of the whole run (state, result, receipts and events in one row), conditional on the stored rev.
    True only when the database confirms this exact write. A conflict (another writer wrote since) is a failed save
    and marks the run conflicted: this process must not act for it any more."""
    rid = run["id"]
    ok = await _save(run)
    if ok:
        _UNSAVED.discard(rid)
    else:
        _UNSAVED.add(rid)
    return ok


async def _save(run: dict) -> bool:
    if not enabled():
        return _wrote(False, "not_configured")
    rid = run["id"]
    if rid in _CONFLICTED:  # lost to another writer: never write over its state again
        return _wrote(False, "conflict: this process lost the run to another writer", conflict=True)
    async with _save_lock(rid):
        try:
            async with egress.infra_client(timeout=15) as c:
                expected = _REVS.get(rid)
                if expected is None:  # first write of this launch: read the stored rev (or learn there is no row)
                    g = await c.get(f"{URL}/rest/v1/{TABLE}", headers=_h(),
                                    params={"id": f"eq.{rid}", "select": "rev:data->rev"})
                    if g.status_code != 200:
                        return _wrote(False, f"rev read http_{g.status_code}")
                    rows = g.json()
                    if not rows:  # a new run: plain INSERT, a concurrent insert of the same id gets 409
                        row = _row(run, 1)
                        w = await c.post(f"{URL}/rest/v1/{TABLE}", json=row,
                                         headers={**_h(), "Prefer": "return=minimal"})
                        if w.status_code == 409:
                            return _conflict(rid, "the run row was created by another writer first")
                        if w.status_code >= 300:
                            return _wrote(False, f"http_{w.status_code}")
                        _REVS[rid] = 1
                        return _wrote(True)
                    expected = _rev_of(rows[0])
                    if expected < 0:
                        return _wrote(False, "stored rev is not a number")
                row = _row(run, expected + 1)
                # a row written before revs existed has no data.rev (this module never writes rev 0): is.null
                cond = {"id": f"eq.{rid}", "select": "id", "data->>rev": f"eq.{expected}" if expected else "is.null"}
                w = await c.patch(f"{URL}/rest/v1/{TABLE}", params=cond, json=row,
                                  headers={**_h(), "Prefer": "return=representation"})
                if w.status_code >= 300:
                    return _wrote(False, f"http_{w.status_code}")
                if not w.json():  # nothing matched: the stored rev moved on, another writer wrote in between
                    return _conflict(rid, f"stored rev is no longer {expected}")
                _REVS[rid] = expected + 1
                return _wrote(True)
        except httpx.HTTPError as e:
            return _wrote(False, f"connection: {type(e).__name__}")
        except (TypeError, ValueError, KeyError) as e:  # a run that cannot be encoded is a failed write, not a crash
            return _wrote(False, f"encode: {type(e).__name__}")


def _row(run: dict, rev: int) -> dict:
    data = {**run, "rev": rev}
    return {"id": run["id"], "goal": run["goal"], "status": run["status"], "result": run["result"],
            "data": data, "agents_spawned": run["agents_spawned"]}


async def load(run_id: str) -> dict | None:
    if not enabled() or is_probe_id(run_id):  # a readiness probe row is never a run
        return None
    try:
        async with egress.infra_client(timeout=15) as c:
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
    if not enabled() or is_probe_id(run_id):  # a readiness probe row is never a run
        return None
    try:
        async with egress.infra_client(timeout=15) as c:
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
        async with egress.infra_client(timeout=15) as c:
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
        async with egress.infra_client(timeout=15) as c:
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
    rev = _rev_of(data)
    if rev < 0:
        return False
    data = {**data, "resumed_by": new_id, "transitions": tr[-200:], "rev": rev + 1}
    params = {"id": f"eq.{prior_id}", "select": "id", "data->>resumed_by": "is.null"}
    # also conditional on the rev read above: a write in between makes this claim fail, never overwritten
    params["data->>rev"] = f"eq.{rev}" if rev else "is.null"
    try:
        async with egress.infra_client(timeout=15) as c:
            r = await c.patch(f"{URL}/rest/v1/{TABLE}", headers={**_h(), "Prefer": "return=representation"},
                              params=params, json={"data": data})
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
        async with egress.infra_client(timeout=8) as c:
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
    timestamp. No owner, goal text, result, user content, key, URL or host. The id is this instance's PROBE_ID
    (one row per instance, review 580-M1), overwritten by its every probe (upsert) and deleted after it. A live
    instance holds at most one probe row, normally none; rows of instances that are gone are deleted by
    _probe_cleanup once older than PROBE_STALE_AFTER (review 580-L2)."""
    return {"id": PROBE_ID, "goal": "readiness probe", "status": PROBE_STATUS, "result": "",
            "data": {"id": PROBE_ID, "status": PROBE_STATUS, "nonce": nonce, "at": time.time() if at is None else at},
            "agents_spawned": 0}


async def _probe_once() -> tuple[bool, str]:
    """One real durable write + read-back: upsert the probe row with a fresh nonce, read it back by id, and require
    the same nonce. A read or connect alone proves nothing about writes (a read-only key, a full disk, an RLS or
    permission change all still answer reads). Then the row is deleted (like `python -m app.tg_state probe`), so
    normally no probe row is left and backups do not carry one. The delete is cleanup, not evidence: if it fails this
    instance's row stays (overwritten by its next probe, never more than one per instance) and the failure is
    recorded in STATE["probe_cleanup_error"]."""
    nonce = secrets.token_hex(16)
    row = probe_row(nonce)
    try:
        async with egress.infra_client(timeout=8) as c:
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
            await _probe_cleanup()
        return True, ""
    except httpx.HTTPError as e:
        return False, f"connection: {type(e).__name__}"
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        return False, f"read-back: {type(e).__name__}"


async def _probe_cleanup() -> None:
    # its own checked client (app/egress.py), never one handed in: every request site stays on the factory (#579)
    try:
        async with egress.infra_client(timeout=8) as c:
            d = await c.delete(f"{URL}/rest/v1/{TABLE}", headers=_h(),
                               params={"id": f"eq.{PROBE_ID}", "status": f"eq.{PROBE_STATUS}"})
        STATE["probe_cleanup_error"] = "" if d.status_code < 300 else f"delete http_{d.status_code}"
    except httpx.HTTPError as e:
        STATE["probe_cleanup_error"] = f"delete connection: {type(e).__name__}"
        return
    if d.status_code < 300:  # a key that cannot delete its own row cannot delete others' either
        await _probe_cleanup_stale()


async def _probe_cleanup_stale() -> None:
    """Review 580-L2: delete probe rows that other instances left behind (a crash between write and delete, a failed
    delete, an instance that was replaced). Only rows that are probes by id prefix AND status, not this instance's
    own, and whose `at` is older than PROBE_STALE_AFTER: a live instance's row lives seconds, a run row never
    matches (its id is 12 hex, its status is never `probe`). Best effort: a failure is recorded, never fatal."""
    cutoff = time.time() - PROBE_STALE_AFTER
    try:
        async with egress.infra_client(timeout=8) as c:
            d = await c.delete(f"{URL}/rest/v1/{TABLE}", headers={**_h(), "Prefer": "return=representation"},
                               params={"id": f"like.{PROBE_PREFIX}_*", "status": f"eq.{PROBE_STATUS}",
                                       "data->at": f"lt.{cutoff:.3f}", "and": f"(id.neq.{PROBE_ID})", "select": "id"})
        if d.status_code >= 300:
            STATE["probe_cleanup_error"] = f"stale delete http_{d.status_code}"
            return
        try:
            n = len(d.json() or [])
        except ValueError:
            n = 0
        STATE["stale_probes_removed"] += n
    except httpx.HTTPError as e:
        STATE["probe_cleanup_error"] = f"stale delete connection: {type(e).__name__}"


async def probe_write() -> bool:
    """Whether a durable write is possible now (write + read-back probe), reusing an outcome younger than PROBE_TTL.
    The probe does not touch the run-save counters (review 580-L1): run-save health is judged on its own in
    readiness() (FAIL_LIMIT in a row, for SAVE_FAIL_WINDOW)."""
    async with _probe_lock():  # concurrent /ready calls share one probe
        at = STATE["probe_at"]
        if at is not None and STATE["probe_ok"] is not None and time.time() - at < PROBE_TTL:
            return bool(STATE["probe_ok"])
        ok, err = await _probe_once()
        STATE.update(probe_ok=ok, probe_at=time.time(), probe_error=err,
                     probe_failures=0 if ok else STATE["probe_failures"] + 1)
        return ok


async def readiness() -> dict:
    """Production readiness of run durability. Ready only when a durable store is configured, answers a read now,
    accepts a real write that reads back (probe_write), and real run saves are not failing: not ready while the
    last FAIL_LIMIT run saves (conflicts excluded) failed and the latest of them is younger than SAVE_FAIL_WINDOW,
    whatever the probe says; a successful run save ends that at once, and after the window only the probe decides
    (a drained instance gets no runs). The ephemeral test mode is never ready. No secrets, no URLs."""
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
        failed_at = STATE.get("last_write_failed_at")
        if STATE["consecutive_write_failures"] >= FAIL_LIMIT and failed_at is not None \
                and time.time() - failed_at < SAVE_FAIL_WINDOW:
            reasons.append(f"last {STATE['consecutive_write_failures']} run saves failed ({STATE['last_write_error']})")
    return {"ready": not reasons, "backend": m, "durable": m == "supabase", "reasons": reasons,
            **{k: STATE[k] for k in ("writes_ok", "writes_failed", "consecutive_write_failures", "last_write_ok_at",
                                     "last_write_error", "last_write_failed_at", "stale_probes_removed", "reads_failed", "last_read_error", "probe_ok", "probe_at",
                                     "probe_error", "probe_failures", "probe_cleanup_error", "write_conflicts",
                                     "last_conflict")},
            "instance": INSTANCE_ID}
