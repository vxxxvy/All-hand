"""D-0063: a WhatsApp service reply filed while the month was under the free-tier guard is stored with cost.paid
False. If the monthly counter crosses the guard before the owner approves (other replies sent meanwhile) and paid
messages are allowed, precheck() re-ran classify() but threw its result away: the send then used the stored
cost.paid False, so the daily paid cap (WHATSAPP_DAILY_PAID_CAP) was neither checked nor counted for a message Meta
bills, and the record and the sent log called it free."""
from fastapi.testclient import TestClient

from app import vault, whatsapp
from app.main import app
from tests.test_whatsapp import H, USER, _configure, _inbound, _post, env, graph  # noqa: F401


def test_paid_cap_holds_when_the_free_tier_ran_out_after_filing(env, graph, monkeypatch):  # noqa: F811
    _configure()
    vault.put("WHATSAPP_ALLOW_PAID", "1")
    monkeypatch.setenv("WHATSAPP_DAILY_PAID_CAP", "1")
    c = TestClient(app)
    assert _post(c, _inbound()).status_code == 200
    tpl = {"to": USER, "type": "template", "template": "order_update", "language": "ar", "category": "utility"}
    t = c.post("/api/admin/whatsapp/request", json=tpl, headers=H).json()["request"]["id"]
    assert c.post(f"/api/admin/requests/{t}/approve", headers=H).status_code == 200  # the one paid message today
    rid = c.post("/api/admin/whatsapp/request", json={"to": USER, "text": "شكرًا"}, headers=H).json()["request"]
    assert rid["payload"]["cost"]["paid"] is False  # filed under the free tier
    d = whatsapp._load()
    d["monthly"][whatsapp._month()] = whatsapp.SERVICE_FREE_TIER - whatsapp.SERVICE_MARGIN  # crossed meanwhile
    whatsapp._save(d)
    r = c.post(f"/api/admin/requests/{rid['id']}/approve", headers=H)
    assert r.status_code == 409 and len(graph.calls) == 1  # was 200: a billed reply past the paid cap
    assert whatsapp.usage()["paid_today"] == 1


def test_a_free_reply_still_goes_out(env, graph):  # noqa: F811
    _configure()
    c = TestClient(app)
    _post(c, _inbound())
    rid = c.post("/api/admin/whatsapp/request", json={"to": USER, "text": "x"}, headers=H).json()["request"]["id"]
    assert c.post(f"/api/admin/requests/{rid}/approve", headers=H).status_code == 200
    assert whatsapp.usage()["paid_today"] == 0 and graph.calls[0]["json"]["type"] == "text"
