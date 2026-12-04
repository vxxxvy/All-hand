"""Monitor: two bad checks before an alert, one alert per change, mail only to the connected account itself."""
import asyncio
import time

import pytest

from app import monitor
from tests.test_approvals_mail_outcome import ACCOUNT, _msg, env, gm  # noqa: F401

REAL_NOTIFY = monitor._notify


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monitor._BAD.clear()
    monitor._FAILING.clear()
    monitor.STATE.update(events=[], components={}, alerts_sent=0, alert_errors=0)
    sent = []

    async def notify(subject, body, aid=None):
        sent.append((subject, body))
    monkeypatch.setattr(monitor, "_notify", notify)
    return sent


def test_alert_after_two_failures_and_on_recovery(clean, monkeypatch):
    state = {"ok": True}

    async def comp():
        return state["ok"], "x"
    monkeypatch.setattr(monitor, "CHECKS", {"database": comp})
    asyncio.run(monitor.check_once())
    state["ok"] = False
    asyncio.run(monitor.check_once())
    assert clean == [] and monitor.status()["failing"] == []  # one bad check is not an outage
    asyncio.run(monitor.check_once())
    assert monitor.status()["failing"] == ["database"] and len(clean) == 1 and "database" in clean[0][0]
    asyncio.run(monitor.check_once())
    assert len(clean) == 1  # no repeated alerts while it stays down
    state["ok"] = True
    asyncio.run(monitor.check_once())
    assert monitor.status()["failing"] == [] and len(clean) == 2 and "عادت" in clean[1][0]
    assert [e["change"] for e in monitor.status()["events"]] == ["failing", "recovered"]


def test_check_that_raises_counts_as_failure(clean, monkeypatch):
    async def boom():
        raise RuntimeError("x")
    monkeypatch.setattr(monitor, "CHECKS", {"sandbox": boom})
    asyncio.run(monitor.check_once())
    asyncio.run(monitor.check_once())
    assert monitor.status()["components"]["sandbox"] == {"ok": False, "detail": "RuntimeError"}
    assert monitor.status()["failing"] == ["sandbox"]


def test_backup_status_file(tmp_path):
    p = tmp_path / "STATUS"
    now = time.time()
    ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now - 3600))
    p.write_text(f"OK {ts} agos_{ts}.dump 100B tables=19\n")
    ok, detail = monitor.backup_check(str(p), now)
    assert ok and "1.0h" in detail
    old = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now - 40 * 3600))
    p.write_text(f"OK {old} x\n")
    assert monitor.backup_check(str(p), now)[0] is False
    p.write_text("FAILED 20261130T000000Z pg_dump: connection refused\n")
    assert monitor.backup_check(str(p), now) == (False, "FAILED 20261130T000000Z pg_dump: connection refused")
    assert monitor.backup_check(str(tmp_path / "missing"), now) == (False, "no status file")
    assert monitor.backup_check("", now) == (True, "disabled")


def test_notify_only_to_connected_self(gm):  # noqa: F811
    """The alert mail goes to the connected account itself only, through the ledger (test_monitor_alert_ledger.py)."""
    import json

    from app import vault
    c, g = gm
    vault.delete("GOOGLE_ACCOUNT")
    out = asyncio.run(REAL_NOTIFY("s", "b"))
    assert out["mail"] == "skipped" and not g.sent  # not connected: nothing sent
    vault.put("GOOGLE_ACCOUNT", json.dumps({"email": ACCOUNT}), "oauth")
    out = asyncio.run(REAL_NOTIFY("s", "b"))
    assert out["mail"] == "sent" and len(g.sent) == 1
    m = _msg(g.sent[0])
    assert str(m["To"]) == ACCOUNT and ACCOUNT in str(m["From"])
