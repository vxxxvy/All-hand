"""Run persistence: in-memory for live runs, Supabase (PostgREST) for history when configured.

A run is written when it starts, every HEARTBEAT seconds while it runs, and when it ends. A stored run that
still says "running" but is not live in this process and has a stale heartbeat was killed (restart, deploy,
crash): it is reported as "interrupted" instead of pretending to still run.
"""
from __future__ import annotations

import os
import time

import httpx

from . import egress

URL = (os.environ.get("SUPABASE_URL") or "").rstrip("/")
KEY = os.environ.get("SUPABASE_SERVICE_KEY") or ""
TABLE = "runs"
HEARTBEAT = 20  # seconds between progress saves of a running run
STALE = 90  # a "running" row whose heartbeat is older than this, and that is not live here, is interrupted
LIST_LIMIT = 50
SUMMARY = ("id", "goal", "status", "agents_spawned", "created_at", "finished_at", "heartbeat_at",
           "tasks_total", "tasks_done", "tasks_failed", "thread_id", "follow_up_of")


def enabled() -> bool:
    return bool(URL and KEY)


def _h() -> dict:
    return {"apikey": KEY, "Authorization": f"Bearer {KEY}", "Content-Type": "application/json",
            "Prefer": "resolution=merge-duplicates,return=minimal"}


async def save(run: dict) -> bool:
    if not enabled():
        return False
    row = {"id": run["id"], "goal": run["goal"], "status": run["status"], "result": run["result"],
           "data": run, "agents_spawned": run["agents_spawned"]}
    try:
        async with egress.infra_client(timeout=15) as c:
            r = await c.post(f"{URL}/rest/v1/{TABLE}", headers=_h(), json=row)
        return r.status_code < 300
    except httpx.HTTPError:
        return False


async def load(run_id: str) -> dict | None:
    if not enabled():
        return None
    try:
        async with egress.infra_client(timeout=15) as c:
            r = await c.get(f"{URL}/rest/v1/{TABLE}", headers=_h(), params={"id": f"eq.{run_id}", "select": "data"})
        rows = r.json() if r.status_code == 200 else []
        return rows[0]["data"] if rows else None
    except (httpx.HTTPError, ValueError, KeyError):
        return None


class Unreachable(Exception):
    """The store could not be read: unknown, which is not the same as "no such run"."""


async def load_checked(run_id: str) -> dict | None:
    """Like load(), but a store that cannot be read raises Unreachable instead of looking like a missing run.
    Recovery decisions (start a run again or not) must never be taken on a guess."""
    if not enabled():
        return None
    try:
        async with egress.infra_client(timeout=15) as c:
            r = await c.get(f"{URL}/rest/v1/{TABLE}", headers=_h(), params={"id": f"eq.{run_id}", "select": "data"})
        if r.status_code != 200:
            raise Unreachable(f"HTTP {r.status_code}")
        rows = r.json()
        return rows[0]["data"] if rows else None
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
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
    data = {**data, "resumed_by": new_id, "transitions": tr[-200:]}
    try:
        async with egress.infra_client(timeout=15) as c:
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
        async with egress.infra_client(timeout=8) as c:
            r = await c.get(f"{URL}/rest/v1/{TABLE}", headers=_h(), params={"select": "id", "limit": "1"})
        return r.status_code == 200
    except httpx.HTTPError:
        return False
