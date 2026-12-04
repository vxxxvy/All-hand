"""Production monitor (P6): checks each component every MONITOR_INTERVAL_S and alerts the owner on changes.

Checks: history database, browser worker, execution sandbox, vault, the code-execution guard, and the last scheduled
backup (BACKUP_STATUS_PATH, written by deploy/db-backup.sh; it fails if the last backup failed or is older than 30 hours),
and the off-server copy (OFFSITE_STATUS_PATH, written by deploy/offsite-backup.sh; same rules, "disabled" while not configured).
A component counts as failing after 2 consecutive bad checks, so one slow answer does not page anyone. Each change
(failing / recovered) is kept in a short in-memory log shown in /health. If the owner's Google account is connected,
an email goes from that account to itself; nobody else is ever mailed, so it needs no approval.
"""
from __future__ import annotations

import asyncio
import json
import os
import time

import httpx

INTERVAL = int(os.environ.get("MONITOR_INTERVAL_S", "300"))
BACKUP_MAX_AGE_H = 30
STATE: dict = {"last_check": None, "components": {}, "events": [], "alerts_sent": 0, "alert_errors": 0}
_BAD: dict[str, int] = {}
_FAILING: set[str] = set()


async def _browser() -> tuple[bool, str]:
    url, sec = os.environ.get("BROWSER_WORKER_URL", ""), os.environ.get("BROWSER_WORKER_SECRET", "")
    if not (url and sec):
        return True, "disabled"
    try:
        async with httpx.AsyncClient(timeout=8) as c:
            r = await c.get(url.rstrip("/") + "/health")
        return r.status_code == 200, f"http {r.status_code}"
    except httpx.HTTPError as e:
        return False, type(e).__name__


async def _sandbox() -> tuple[bool, str]:
    from . import sandbox
    if not sandbox.configured():
        return True, "disabled"
    s = await sandbox.status()
    return s.get("status") == "ok", str(s.get("status") or s.get("error"))


async def _db() -> tuple[bool, str]:
    from . import store
    if not store.enabled():
        return True, "disabled"
    ok = await store.ping()
    return ok, "ok" if ok else "no answer"


async def _vault() -> tuple[bool, str]:
    from . import vault
    s = vault.status()
    if not s.get("enabled"):
        return True, "disabled"
    return "error" not in s, s.get("error", "ok")


def backup_check(path: str | None = None, now: float | None = None) -> tuple[bool, str]:
    path = path or os.environ.get("BACKUP_STATUS_PATH", "")
    if not path:
        return True, "disabled"
    try:
        line = open(path, encoding="utf-8").read().strip()
    except OSError:
        return False, "no status file"
    parts = line.split()
    if not parts or parts[0] != "OK":
        return False, line[:120]
    try:
        ts = time.mktime(time.strptime(parts[1], "%Y%m%dT%H%M%SZ")) - time.timezone
    except (IndexError, ValueError):
        return False, "unreadable timestamp"
    age_h = ((now or time.time()) - ts) / 3600
    return age_h <= BACKUP_MAX_AGE_H, f"{parts[1]} ({age_h:.1f}h ago)"


async def _backup() -> tuple[bool, str]:
    return backup_check()


def offsite_check(path: str | None = None, now: float | None = None) -> tuple[bool, str]:
    """Off-server copy: `OK <UTC> uploaded=<ts> ...`, `FAILED <UTC> <stage>: ...` or `DISABLED <UTC> ...`."""
    path = path or os.environ.get("OFFSITE_STATUS_PATH", "")
    if not path:
        return True, "disabled"
    try:
        line = open(path, encoding="utf-8").read().strip()
    except OSError:
        return False, "no status file"
    if line.startswith("DISABLED"):
        return True, "disabled"
    ok, detail = backup_check(path, now)
    if not ok or not line.startswith("OK"):
        return ok, detail
    up = next((p.split("=", 1)[1] for p in line.split() if p.startswith("uploaded=")), "?")
    return True, f"{detail} uploaded={up}"


async def _offsite() -> tuple[bool, str]:
    return offsite_check()


async def _exec_guard() -> tuple[bool, str]:
    from . import exec_guard
    return exec_guard.monitor_check()  # "disabled" unless ALLOW_CODE_EXEC=1; fails while the load breaker is open


CHECKS = {"database": _db, "browser": _browser, "sandbox": _sandbox, "vault": _vault, "backup": _backup,
          "exec_guard": _exec_guard, "offsite": _offsite}


async def _notify(subject: str, body: str) -> None:
    from . import admin, telegram, vault
    try:  # Telegram first: it is the owner's main channel
        if await telegram.notify_owner(f"تنبيه AGOS: {subject}\n{body[:1500]}"):
            STATE["alerts_sent"] += 1
    except Exception:  # noqa: BLE001
        STATE["alert_errors"] += 1
    try:
        acct = json.loads(vault.read("GOOGLE_ACCOUNT", "server:monitor", "alert mail") or "{}")
    except Exception:  # noqa: BLE001 - vault off or unreadable: no mail, the event stays in /health
        return
    if not acct.get("email"):
        return
    try:
        with admin.unledgered_mail("monitor_alert_mail"):  # declared and audited; behind the ledger in phase 1.7
            await admin.gmail_send(acct["email"], subject, body)
        STATE["alerts_sent"] += 1
    except Exception:  # noqa: BLE001
        STATE["alert_errors"] += 1


async def check_once() -> dict:
    changes = []
    for name, fn in CHECKS.items():
        try:
            ok, detail = await fn()
        except Exception as e:  # noqa: BLE001
            ok, detail = False, type(e).__name__
        STATE["components"][name] = {"ok": ok, "detail": detail}
        _BAD[name] = 0 if ok else _BAD.get(name, 0) + 1
        if _BAD[name] >= 2 and name not in _FAILING:
            _FAILING.add(name)
            changes.append((name, "failing", detail))
        elif ok and name in _FAILING:
            _FAILING.discard(name)
            changes.append((name, "recovered", detail))
    STATE["last_check"] = int(time.time())
    for name, what, detail in changes:
        STATE["events"] = (STATE["events"] + [{"at": int(time.time()), "component": name, "change": what,
                                                "detail": detail}])[-50:]
    if changes:
        lines = [f"- {n}: {'متعطل' if w == 'failing' else 'عاد للعمل'} ({d})" for n, w, d in changes]
        bad = sorted(_FAILING)
        await _notify("AGOS تنبيه: " + ("، ".join(bad) + " متعطل" if bad else "عادت كل المكونات للعمل"),
                      "تغيرت حالة مكونات AGOS:\n" + "\n".join(lines) +
                      f"\n\nالمتعطل الآن: {', '.join(bad) or 'لا شيء'}\nالتفاصيل للمالك في لوحة المالك (/api/admin/health)")
    return status()


def status() -> dict:
    return {"interval_s": INTERVAL, "last_check": STATE["last_check"], "failing": sorted(_FAILING),
            "components": STATE["components"], "events": STATE["events"][-10:],
            "alerts_sent": STATE["alerts_sent"], "alert_errors": STATE["alert_errors"]}


async def loop() -> None:
    await asyncio.sleep(20)  # let the other containers settle after a deploy
    while True:
        try:
            await check_once()
        except Exception:  # noqa: BLE001 - the monitor must never take the app down
            pass
        await asyncio.sleep(INTERVAL)
