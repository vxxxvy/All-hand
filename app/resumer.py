"""Auto-resume: a run paused because its model quota ran out continues by itself when the quota comes back.

Before this module, "resume after 00:00 UTC" was only a message: nothing in the server did it, and a restart lost even
the in-memory hold. Now the decision lives with the run in the database, so it survives restarts and deploys.

What is resumed (all of these must hold):
- AGOS_AUTO_RESUME=1 on the server, and the run did not opt out (auto_resume: false).
- status paused_quota or paused_provider, and no other run already continues it (resumed_by).
- its pause time has passed (pause.resume_after + AUTO_RESUME_DELAY_S; a pause without a time waits RETRY_NO_TIME_S).
- the provider can be rebuilt on the server without the user's secret: free, or the owner's router/platform key.
  A run on the user's own key (BYOK) is never resumed by the server: the key is not stored.
- fewer than AUTO_RESUME_MAX automatic resumes in a row, and a free slot (MAX_CONCURRENT_RUNS).
- the shared free quota is not known to be spent: the in-memory model hold is lost on every restart, so the hold is
  also read back from the database (the latest free run paused for quota says until when). Without this, a deploy
  restarted every old paused run at once and they spent the day's quota in seconds (seen 2026-11-30 08:26 UTC).
- one automatic resume at a time: at most one per check, and none while an earlier automatic resume still runs.
  Order: fewest automatic resumes first, then the most recent pause, so a fresh task is not starved by old ones.

Interrupted runs (opt-in, AGOS_AUTO_RESUME_INTERRUPTED=1): a run stopped by a deploy/restart (status interrupted),
or whose process died (status running but no heartbeat for store.STALE seconds and not live here), is continued
the same way after INTERRUPTED_GRACE_S. Telegram runs are left to the Telegram watcher (it relaunches them in their
chat). Repeating is safe: the continuation is claimed atomically (store.claim_continuation: one winner), the plan,
reviewed outputs and memory are reused, and an external action already started by the chain is never repeated
(app/effects.py: a recorded result is replayed, an unknown one is reported, not redone).

The resumed run is an ordinary resume (same as the web "continue" button): it reuses the plan, the research, every
reviewed output, and continues the usage count. Memory is not attached (the memory id lives in the owner's browser).
"""
from __future__ import annotations

import asyncio
import os
import time

INTERVAL = int(os.environ.get("AUTO_RESUME_INTERVAL_S", "60"))
DELAY = float(os.environ.get("AUTO_RESUME_DELAY_S", "600"))  # after the reset time: let the quota really come back
RETRY_NO_TIME_S = float(os.environ.get("AUTO_RESUME_NO_TIME_S", "1800"))
MAX_CHAIN = int(os.environ.get("AUTO_RESUME_MAX", "6"))
INTERRUPTED_GRACE_S = float(os.environ.get("AUTO_RESUME_INTERRUPTED_GRACE_S", "120"))
STATE = {"checks": 0, "resumed": [], "skipped": {}, "last_error": ""}


def enabled() -> bool:
    return os.environ.get("AGOS_AUTO_RESUME") == "1"


def interrupted_enabled() -> bool:
    return enabled() and os.environ.get("AGOS_AUTO_RESUME_INTERRUPTED") == "1"


def due(row: dict, now: float | None = None, live: bool = False) -> tuple[bool, str]:
    """Is this stored stopped run due for an automatic resume? (pure; used by the loop and tests)"""
    from . import store
    now = now or time.time()
    if row.get("resumed_by"):
        return False, "already_resumed"
    if row.get("auto_resume") is False:
        return False, "opted_out"
    status = store.effective_status(row, live, now) if row.get("status") == "running" else row.get("status")
    if status not in ("paused_quota", "paused_provider", "interrupted"):
        return False, "live" if status == "running" else "not_paused"
    prov = (row.get("llm") or {}).get("provider")
    if prov not in ("free", "auto", "platform"):
        return False, "needs_user_key"
    if status == "interrupted":
        if not interrupted_enabled():
            return False, "interrupted_off"
        if row.get("source") == "telegram":
            return False, "telegram_watch"
        since = float(row.get("heartbeat_at") or row.get("created_at") or 0)
        return (True, "interrupted") if now >= since + INTERRUPTED_GRACE_S else (False, "not_yet")
    p = row.get("pause") or {}
    at = float(p.get("resume_after") or 0) or (float(p.get("at") or 0) + RETRY_NO_TIME_S)
    if now < at + (DELAY if p.get("resume_after") else 0):
        return False, "not_yet"
    return True, "due"


def server_config(llm_public: dict):
    """Rebuild the run's provider without any user secret."""
    from . import llm, providers
    prov = (llm_public or {}).get("provider")
    if prov == "free":
        return llm.resolve_config("free", None, None, None, None)
    if prov in ("auto", "platform"):
        if prov == "platform" and providers.paid_allowed() and os.environ.get("OPENROUTER_API_KEY"):
            return llm.LLMConfig("platform", llm.OPENROUTER_BASE, llm_public.get("model") or os.environ.get("LLM_MODEL", ""),
                                 os.environ["OPENROUTER_API_KEY"], concurrency=8)
        return providers.router_config(owner=True)
    raise llm.LLMError("needs_user_key")


def free_hold_until(rows: list[dict], now: float) -> float:
    """Until when the shared free quota is known to be spent, from the stored pauses (survives restarts)."""
    until = 0.0
    for r in rows:
        p = r.get("pause") or {}
        if (r.get("llm") or {}).get("provider") == "free" and p.get("kind") == "quota_exhausted":
            ra = float(p.get("resume_after") or 0)
            if ra > now:
                until = max(until, ra)
    return until


def _order(rows: list[dict]) -> list[dict]:
    return sorted(rows, key=lambda r: (int(r.get("auto_resumes") or 0), -float((r.get("pause") or {}).get("at") or 0)))


def _auto_running(main) -> bool:
    return any(getattr(r, "source", "") == "auto_resume" and r.status == "running" for r in main.RUNS.values())


async def check_once(now: float | None = None) -> list[str]:
    from . import ports, store
    now = now or time.time()
    STATE["checks"] += 1
    main = ports.run_table()  # app/main.py installs itself at import (app/ports.py, RunTable)
    if main is None:  # fail closed: no run table, nothing is resumed
        STATE["last_error"] = "run_table_not_installed"
        return []
    rows = await (store.list_paused(interrupted=True) if interrupted_enabled() else store.list_paused())
    if rows is None:
        STATE["last_error"] = "history_unavailable"
        return []
    started = []
    hold = free_hold_until(rows, now)
    STATE["free_hold_until"] = int(hold) if hold else 0
    if _auto_running(main):
        return []
    for row in _order(rows):
        ok, why = due(row, now, live=row.get("id") in main.TASKS and not main.TASKS[row["id"]].done())
        if ok and (row.get("llm") or {}).get("provider") == "free" and hold and now < hold + DELAY:
            ok, why = False, "quota_hold"
        if not ok:
            STATE["skipped"][row.get("id", "?")] = why
            continue
        if main._running() >= main.MAX_CONCURRENT_RUNS:
            STATE["skipped"][row["id"]] = "busy"
            break
        data = await store.load(row["id"])
        if not data or not data.get("owner") or data.get("resumed_by") or row["id"] in main.RUNS and main.RUNS[row["id"]].status == "running":
            continue
        if int(data.get("auto_resumes") or 0) >= MAX_CHAIN:
            STATE["skipped"][row["id"]] = "max_chain"
            continue
        try:
            cfg = server_config(data.get("llm") or {})
            prior = await main._resumable(row["id"], data["owner"])
            req = main.RunRequest(goal=prior["goal"], resume_from=row["id"])
            run = await main.launch(req, data["owner"], cfg, prior=prior, source="auto_resume")
        except main.ContinuationTaken:  # another process claimed it first: nothing ran here
            STATE["skipped"][row["id"]] = "already_resumed"
            continue
        except Exception as e:  # noqa: BLE001 - one bad row must not stop the others
            STATE["skipped"][row["id"]] = "error:" + type(e).__name__
            continue
        started.append(run.id)
        STATE["resumed"] = (STATE["resumed"] + [{"from": row["id"], "run": run.id, "at": int(time.time())}])[-20:]
        break  # one at a time: the next one waits for the next check and for this one to finish
    return started


async def loop() -> None:
    await asyncio.sleep(30)
    while True:
        try:
            await check_once()
        except Exception as e:  # noqa: BLE001 - never take the app down
            STATE["last_error"] = type(e).__name__
        await asyncio.sleep(INTERVAL)


def status() -> dict:
    return {"enabled": enabled(), "interrupted": interrupted_enabled(), "interval_s": INTERVAL, "delay_s": DELAY, "max_chain": MAX_CHAIN,
            "checks": STATE["checks"], "resumed": STATE["resumed"][-5:], "last_error": STATE["last_error"],
            "free_hold_until": STATE.get("free_hold_until", 0),
            "waiting": dict(list(STATE["skipped"].items())[-10:])}
