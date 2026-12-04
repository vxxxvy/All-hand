"""Roadmap phase 1.7: the monitor's alert mail runs through the tool registry, the tool contract and the effects ledger
(app/monitor.py _notify → admin.send_monitor_alert → builtin monitor_alert_mail), under a key derived from the alert
id. Self-addressed only. Gmail is a mock transport: no real message is sent by these tests."""
import asyncio
import json
import os
import signal
import subprocess
import sys
import threading

import httpx
import pytest

from app import admin, effects, monitor, tool_contract, tool_registry
from tests.test_approvals_mail_outcome import ACCOUNT, _msg, env, gm  # noqa: F401

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AID = "a" * 64


def _row(aid=AID):
    return asyncio.run(effects.row(admin.monitor_alert_effect_key(aid)))


def _send(aid=AID, subject="s", body="b"):
    return asyncio.run(admin.send_monitor_alert(aid, subject, body))


# ------------------------------------------------------------------ the ledgered path
def test_an_alert_runs_inside_its_ledger_slot_with_a_linked_receipt(gm, monkeypatch):
    c, g = gm
    seen, real = [], admin.gmail_send

    async def spy(*a, **k):
        seen.append(effects.ACTIVE.get())
        return await real(*a, **k)
    monkeypatch.setattr(admin, "gmail_send", spy)
    out = _send()
    k = admin.monitor_alert_effect_key(AID)
    assert out["status"] == "sent" and out["effect_key"] == k
    assert seen == [(k, "monitor_alert_mail")]
    row = _row()
    assert row["status"] == "done" and row["chain"] == admin.monitor_alert_chain(AID)
    rec = json.loads(row["result"])
    assert rec == out["receipt"]
    assert rec["alert_id"] == AID and rec["effect_key"] == k and rec["to"] == ACCOUNT
    assert rec["message_id_header"] == admin.monitor_alert_message_id(AID) and rec["verification"] == "confirmed"
    assert rec["mac"] == effects.mac({x: v for x, v in rec.items() if x != "mac"})
    m = _msg(g.sent[0])
    assert str(m["To"]) == ACCOUNT and m["Message-ID"].strip() == admin.monitor_alert_message_id(AID)


def test_the_key_comes_from_the_alert_id_only(env):  # noqa: F811
    a = admin.monitor_alert_effect_key(AID)
    assert a == admin.monitor_alert_effect_key(AID) != admin.monitor_alert_effect_key("b" * 64)
    t0, ch = 1_700_000_000, [("database", "failing", "no answer")]
    assert monitor.alert_id(t0, ch) == monitor.alert_id(t0, list(ch))
    assert monitor.alert_id(t0, ch) != monitor.alert_id(t0 + 1, ch)
    assert monitor.alert_id(t0, ch) != monitor.alert_id(t0, [("database", "recovered", "ok")])


def test_the_same_alert_again_is_replayed_never_resent(gm):
    c, g = gm
    assert _send()["status"] == "sent"
    again = _send()
    assert again["status"] == "replayed" and again["receipt"]["alert_id"] == AID
    assert len(g.sent) == 1


def test_two_concurrent_notifications_of_one_alert_send_once(gm, monkeypatch):
    c, g = gm
    gate, entered = threading.Event(), threading.Event()
    real = admin.gmail_send

    async def slow(*a, **k):
        entered.set()
        await asyncio.to_thread(gate.wait, 5)
        return await real(*a, **k)
    monkeypatch.setattr(admin, "gmail_send", slow)

    async def both():
        a = asyncio.create_task(admin.send_monitor_alert(AID, "s", "b"))
        await asyncio.to_thread(entered.wait, 5)
        b = await admin.send_monitor_alert(AID, "s", "b")
        gate.set()
        return b, await a
    b, a = asyncio.run(both())
    assert a["status"] == "sent" and b["status"] == "in_doubt"  # the slot is started by the live one: held
    assert len(g.sent) == 1


@pytest.mark.parametrize("mode", ["accept:500", "accept:503", "drop", "noid"])
def test_unclear_answers_are_unknown_and_never_resent(gm, mode):
    c, g = gm
    g.send_mode, g.search_mode = mode, "fail"
    assert _send()["status"] == "in_doubt"
    assert _row()["status"] == "unknown" and len(g.sent) == 1
    g.send_mode, g.search_mode = "ok", "ok"
    assert _send()["status"] == "in_doubt"  # the ledger holds the key: no second message
    assert len(g.sent) == 1


def test_an_unclear_answer_resolved_by_one_verified_message_is_sent(gm):
    c, g = gm
    g.send_mode = "drop"
    out = _send()
    assert out["status"] == "sent" and out["receipt"]["state"] == "confirmed" and len(g.sent) == 1
    assert _row()["status"] == "done"


@pytest.mark.parametrize("mode", ["refuse:400", "refuse:403", "connect"])
def test_definite_refusals_are_failed_and_may_be_tried_again_once(gm, mode):
    c, g = gm
    g.send_mode = mode
    assert _send()["status"] == "failed" and _row()["status"] == "failed" and not g.sent
    g.send_mode = "ok"
    assert _send()["status"] == "sent" and len(g.sent) == 1  # nothing was sent before: this is the one message
    assert _send()["status"] == "replayed" and len(g.sent) == 1


def test_no_token_is_a_definite_failure(gm):
    c, g = gm
    g.token_ok = False
    assert _send()["status"] == "failed" and not g.sent


def test_ledger_unavailable_sends_nothing(gm, monkeypatch):
    c, g = gm

    async def down():
        raise effects.LedgerUnavailable("down")
    monkeypatch.setattr(effects, "backend", down)
    assert _send()["status"] == "refused" and not g.sent


def test_no_account_is_skipped(gm):
    from app import vault
    c, g = gm
    vault.delete("GOOGLE_ACCOUNT")
    assert _send()["status"] == "skipped" and not g.sent


def test_a_bad_alert_id_is_refused(gm):
    c, g = gm
    assert _send("not-hex")["status"] == "refused" and not g.sent


def test_the_contract_timeout_is_unknown_never_failed(gm, monkeypatch):
    c, g = gm

    async def slow(*a, **k):
        await asyncio.sleep(5)
    monkeypatch.setattr(admin, "gmail_send", slow)
    spec = tool_registry.get("monitor_alert_mail")
    c0 = tool_contract.contract_of(spec)
    monkeypatch.setattr(tool_contract, "contract_of", lambda s: c0.__class__(**{**c0.__dict__, "timeout_s": 0.2})
                        if s.name == "monitor_alert_mail" else c0)
    assert _send()["status"] == "in_doubt" and _row()["status"] == "unknown"


def test_forbidden_by_the_owner_sends_nothing(gm):
    c, g = gm
    tool_registry.set_override("monitor_alert_mail", "owner", tier="forbidden")
    assert _send()["status"] == "refused" and not g.sent


# ------------------------------------------------------------------ no side path
def test_the_tool_is_registered_and_no_agent_has_it(env):  # noqa: F811
    from app.agents import ROLES
    spec = tool_registry.get("monitor_alert_mail")
    assert spec and spec.side_effect == "message" and spec.tier == "approval" and spec.native_approval
    assert not spec.roles and not any("monitor_alert_mail" in r.tools for r in ROLES.values())
    out = asyncio.run(tool_registry.call("monitor_alert_mail", {"spec": {"alert_id": AID, "subject": "s",
                                                                         "body": "b"}},
                                         {t for r in ROLES.values() for t in r.tools}))
    assert out.startswith(tool_contract.ERROR_MARK)


def test_calling_the_builtin_directly_cannot_send(gm):
    c, g = gm
    out = asyncio.run(admin.monitor_alert_mail({"alert_id": AID, "subject": "s", "body": "b"}))
    assert out.startswith("خطأ") and not g.sent


def test_the_builtin_in_a_slot_of_another_chain_cannot_send(gm):
    """Even inside a ledger slot named monitor_alert_mail (e.g. an agent run's chain), the builtin sends only under the
    chain of its own alert id."""
    c, g = gm
    t1 = effects.CHAIN.set("run:someone-else")
    t2 = effects.ACTIVE.set(("k" * 64, "monitor_alert_mail"))
    try:
        out = asyncio.run(admin.monitor_alert_mail({"alert_id": AID, "subject": "s", "body": "b"}))
    finally:
        effects.ACTIVE.reset(t2)
        effects.CHAIN.reset(t1)
    assert out.startswith("خطأ") and not g.sent


def test_the_recipient_is_never_an_input(gm):
    c, g = gm
    out = asyncio.run(admin.send_monitor_alert(AID, "s", "b"))
    assert out["status"] == "sent" and str(_msg(g.sent[0])["To"]) == ACCOUNT
    schema = tool_contract.BUILTIN["monitor_alert_mail"][0]
    assert "to" not in schema["properties"]


# ------------------------------------------------------------------ the monitor uses it
def test_monitor_notify_uses_the_ledger_and_telegram_is_keyed_by_the_alert(gm, monkeypatch):
    from app import telegram
    c, g = gm
    seen = []

    async def tg(text, buttons=None, idem=None):
        seen.append(idem)
        return True
    monkeypatch.setattr(telegram, "notify_owner", tg)
    monitor.STATE.update(alerts_sent=0, alert_errors=0, last_alert=None)
    out = asyncio.run(monitor._notify("s", "b", AID))
    assert out["telegram"] == "sent" and out["mail"] == "sent" and seen == [f"monitor:{AID}"]
    assert out["effect_key"] == admin.monitor_alert_effect_key(AID) and monitor.STATE["alerts_sent"] == 2
    again = asyncio.run(monitor._notify("s", "b", AID))
    assert again["mail"] == "replayed" and len(g.sent) == 1 and seen == [f"monitor:{AID}"] * 2
    assert monitor.status()["last_alert"]["mail"] == "replayed"


def test_check_once_alerts_once_per_change_through_the_ledger(gm, monkeypatch):
    c, g = gm
    monitor._BAD.clear()
    monitor._FAILING.clear()
    ok = {"v": False}

    async def db():
        return ok["v"], "x"
    monkeypatch.setattr(monitor, "CHECKS", {"database": db})
    asyncio.run(monitor.check_once())
    assert not g.sent  # one bad check: no alert yet
    asyncio.run(monitor.check_once())
    assert len(g.sent) == 1 and monitor.STATE["last_alert"]["mail"] == "sent"
    asyncio.run(monitor.check_once())
    assert len(g.sent) == 1  # still failing: no new alert
    ok["v"] = True
    asyncio.run(monitor.check_once())
    assert len(g.sent) == 2  # recovered: one more alert, its own key
    ok["v"] = False  # the same incident again later (same subject and body): a new alert, never taken for a replay
    monitor.STATE["last_check"] = None
    asyncio.run(monitor.check_once())
    monkeypatch.setattr(monitor.time, "time", lambda: monitor.STATE["last_check"] + 7)
    asyncio.run(monitor.check_once())
    assert len(g.sent) == 3 and monitor.STATE["last_alert"]["mail"] == "sent"
    monitor._BAD.clear()
    monitor._FAILING.clear()


def test_a_recorded_receipt_of_another_alert_is_never_accepted(gm, monkeypatch):
    c, g = gm

    async def fake(spec, args, runner):
        tool_contract.LAST_STATUS.set("replayed")
        return json.dumps({"alert_id": "b" * 64, "state": "confirmed"})
    monkeypatch.setattr(tool_contract, "run", fake)
    assert _send()["status"] == "in_doubt" and not g.sent


def test_monitor_never_raises_when_the_mail_path_breaks(gm, monkeypatch):
    c, g = gm

    async def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(admin, "send_monitor_alert", boom)
    out = asyncio.run(monitor._notify("s", "b", AID))
    assert out["mail"] == "in_doubt" and not g.sent


# ------------------------------------------------------------------ crash (SIGKILL) after Gmail accepted
CHILD = r'''
import asyncio, json, os, signal, sys
import httpx
from app import admin, effects
point, aid, kept = sys.argv[1], sys.argv[2], sys.argv[3]
die = lambda: os.kill(os.getpid(), signal.SIGKILL)

def handler(req):
    p = req.url.path
    if p.endswith("/token"):
        return httpx.Response(200, json={"access_token": "at", "expires_in": 3600})
    if p.endswith("/messages/send"):
        if point == "before_send":
            die()
        with open(kept, "a") as f:
            f.write(json.loads(req.content)["raw"] + "\n")
            f.flush(); os.fsync(f.fileno())
        if point == "after_accept":
            die()
        return httpx.Response(200, json={"id": "gm-1"})
    if p.endswith("/profile"):
        return httpx.Response(200, json={"emailAddress": "agos@example.com"})
    if "/messages/gm-1" in p:
        return httpx.Response(200, json={"id": "gm-1", "labelIds": ["SENT"], "payload": {"headers": [
            {"name": "Message-ID", "value": admin.monitor_alert_message_id(aid)},
            {"name": "From", "value": "agos@example.com"}, {"name": "To", "value": "agos@example.com"}]}})
    return httpx.Response(404)

admin.GOOGLE_TRANSPORT = httpx.MockTransport(handler)
if point == "before_ledger_result":
    async def _die(*a, **k):
        die()
    effects.finish = _die
print(asyncio.run(admin.send_monitor_alert(aid, "s", "b")))
print("NOT KILLED")
'''


def _kept(path):
    try:
        with open(path) as f:
            return [x for x in f.read().splitlines() if x]
    except FileNotFoundError:
        return []


@pytest.mark.parametrize("point,n_kept", [("before_send", 0), ("after_accept", 1), ("before_ledger_result", 1)])
def test_killed_mid_alert_is_never_resent(gm, monkeypatch, tmp_path, point, n_kept):
    c, g = gm
    kept = str(tmp_path / "kept.txt")
    p = subprocess.run([sys.executable, "-c", CHILD, point, AID, kept], cwd=ROOT,
                       env={**os.environ, "PYTHONPATH": ROOT}, capture_output=True, text=True, timeout=60)
    assert p.returncode == -signal.SIGKILL, (p.returncode, p.stdout, p.stderr[-2000:])
    assert len(_kept(kept)) == n_kept
    assert _row()["status"] == "started"  # what the killed process left behind
    # the restarted app (another holder) handles the same alert again: never a second message
    out = _send()
    assert out["status"] == "in_doubt" and not g.sent and len(_kept(kept)) == n_kept
    assert _row()["status"] == "unknown"
