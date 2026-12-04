"""WhatsApp Cloud API: signed webhook, 24h window, paid block, approval round trip against a mock Graph API server."""
import hashlib
import hmac
import json
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient

from app import admin, approvals, vault, whatsapp
from app.main import app

CODE = "test-admin-code-0123456789"
H = {"x-admin-code": CODE}
TOKEN = "EAAG-fake-token-never-in-logs-0123456789"
SECRET = "fake-app-secret-abcdef"
VERIFY = "fake-verify-token-xyz"
PNID = "106540352242922"
USER = "16505551234"


class Graph:
    """A tiny stand-in for graph.facebook.com: records every POST, answers like the Cloud API."""

    def __init__(self):
        self.calls: list[dict] = []
        self.fail = 0
        g = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("content-length") or 0))
                g.calls.append({"path": self.path, "auth": self.headers.get("authorization"), "json": json.loads(body)})
                if g.fail:
                    out, code = {"error": {"message": f"Invalid OAuth access token {TOKEN}", "code": 190}}, g.fail
                else:
                    out, code = {"messaging_product": "whatsapp", "contacts": [{"wa_id": USER}],
                                 "messages": [{"id": f"wamid.TEST{len(g.calls)}"}]}, 200
                data = json.dumps(out).encode()
                self.send_response(code)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture
def graph():
    g = Graph()
    yield g
    g.close()


@pytest.fixture
def env(tmp_path, monkeypatch, graph):
    (tmp_path / "v").mkdir()
    monkeypatch.setenv("AGOS_VAULT_PATH", str(tmp_path / "v" / "vault.json"))
    monkeypatch.delenv("AGOS_REQUESTS_PATH", raising=False)
    monkeypatch.delenv("AGOS_WHATSAPP_PATH", raising=False)
    monkeypatch.setenv("AGOS_BYOK_KEK", "k" * 48)
    monkeypatch.setenv("AGOS_ADMIN_CODE", CODE)
    monkeypatch.setenv("WHATSAPP_GRAPH_BASE", graph.url)
    monkeypatch.delenv("WHATSAPP_DAILY_CAP", raising=False)
    monkeypatch.delenv("WHATSAPP_DAILY_PAID_CAP", raising=False)
    admin._FAILS.clear()
    whatsapp._RATE.clear()
    return tmp_path


def _configure():
    for k, v in (("WHATSAPP_TOKEN", TOKEN), ("WHATSAPP_PHONE_NUMBER_ID", PNID), ("WHATSAPP_APP_SECRET", SECRET),
                 ("WHATSAPP_VERIFY_TOKEN", VERIFY)):
        vault.put(k, v)


def _sig(raw: bytes, secret: str = SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()


def _inbound(mid="wamid.IN1", ts=None, frm=USER, text="مرحبا", pnid=PNID) -> bytes:
    return json.dumps({"object": "whatsapp_business_account", "entry": [{"id": "1", "changes": [{"field": "messages", "value": {
        "messaging_product": "whatsapp", "metadata": {"display_phone_number": "15550783881", "phone_number_id": pnid},
        "contacts": [{"profile": {"name": "Sheena"}, "wa_id": frm, "user_id": "US.1349"}],
        "messages": [{"from": frm, "from_user_id": "US.1349", "id": mid, "timestamp": str(int(ts or time.time())),
                      "type": "text", "text": {"body": text}}]}}]}]}).encode()


def _post(c, raw, sig="auto"):
    h = {"content-type": "application/json"}
    if sig == "auto":
        h["x-hub-signature-256"] = _sig(raw)
    elif sig:
        h["x-hub-signature-256"] = sig
    return c.post("/api/whatsapp/webhook", content=raw, headers=h)


# ------------------------------------------------------------------ disabled until the four secrets exist
def test_disabled_without_secrets(env):
    c = TestClient(app)
    r = c.get("/api/whatsapp/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "", "hub.challenge": "1"})
    assert r.status_code == 403
    assert _post(c, _inbound(), sig=_sig(_inbound())).status_code == 503
    vault.put("WHATSAPP_VERIFY_TOKEN", VERIFY)
    vault.put("WHATSAPP_APP_SECRET", SECRET)  # still two missing
    r = c.get("/api/whatsapp/webhook", params={"hub.mode": "subscribe", "hub.verify_token": VERIFY, "hub.challenge": "5"})
    assert r.status_code == 403
    st = c.get("/api/admin/whatsapp", headers=H).json()
    assert st["enabled"] is False and set(st["missing"]) == {"WHATSAPP_TOKEN", "WHATSAPP_PHONE_NUMBER_ID"}
    assert c.get("/api/admin/health", headers=H).json()["whatsapp"] == {"enabled": False}
    with pytest.raises(whatsapp.WhatsAppError, match="disabled"):
        approvals.create("whatsapp.send", "", {"to": USER, "text": "x"})
    assert {"WHATSAPP_TOKEN", "WHATSAPP_PHONE_NUMBER_ID", "WHATSAPP_APP_SECRET", "WHATSAPP_VERIFY_TOKEN",
            "WHATSAPP_ALLOW_PAID"} <= set(vault.KNOWN)


# ------------------------------------------------------------------ GET challenge
def test_challenge(env):
    _configure()
    c = TestClient(app)
    ok = c.get("/api/whatsapp/webhook", params={"hub.mode": "subscribe", "hub.verify_token": VERIFY,
                                                 "hub.challenge": "1158201444"})
    assert ok.status_code == 200 and ok.text == "1158201444" and ok.headers["content-type"].startswith("text/plain")
    bad = c.get("/api/whatsapp/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "wrong",
                                                  "hub.challenge": "1158201444"})
    assert bad.status_code == 403 and "1158201444" not in bad.text
    assert c.get("/api/whatsapp/webhook", params={"hub.mode": "unsubscribe", "hub.verify_token": VERIFY,
                                                  "hub.challenge": "1"}).status_code == 403
    assert c.get("/api/whatsapp/webhook", params={"hub.challenge": "1"}).status_code == 403
    xss = c.get("/api/whatsapp/webhook", params={"hub.mode": "subscribe", "hub.verify_token": VERIFY,
                                                  "hub.challenge": "<script>x</script>"})
    assert xss.status_code == 400 and "<script>" not in xss.text


# ------------------------------------------------------------------ POST signature
def test_signature_valid_invalid_missing(env):
    _configure()
    c = TestClient(app)
    raw = _inbound()
    assert _post(c, raw, sig=None).status_code == 401                              # missing
    assert _post(c, raw, sig="sha256=" + "0" * 64).status_code == 401              # forged
    assert _post(c, raw, sig=_sig(raw, "other-secret")).status_code == 401          # wrong secret
    assert _post(c, raw, sig=_sig(raw).replace("sha256=", "sha1=")).status_code == 401
    assert _post(c, raw + b" ", sig=_sig(raw)).status_code == 401                  # body altered after signing
    assert whatsapp._load()["messages"] == []                                       # nothing stored from bad requests
    ok = _post(c, raw)
    assert ok.status_code == 200 and ok.json()["messages"] == 1
    m = c.get("/api/admin/whatsapp/inbox", headers=H).json()["messages"]
    assert m[0]["text"] == "مرحبا" and m[0]["name"] == "Sheena" and m[0]["window"]["open"] is True
    assert c.get("/api/admin/whatsapp/inbox").status_code == 401                   # owner only
    import os
    assert oct(os.stat(whatsapp.path()).st_mode)[-3:] == "600"


def test_size_replay_and_duplicates(env, monkeypatch):
    _configure()
    c = TestClient(app)
    monkeypatch.setattr(whatsapp, "MAX_BODY", 1000)
    big = _inbound(text="x" * 2000)
    assert _post(c, big).status_code == 413
    raw = _inbound("wamid.DUP")
    assert _post(c, raw).json()["messages"] == 1
    again = _post(c, raw)  # Meta retries (or an attacker replays a captured request): stored once
    assert again.status_code == 200 and again.json()["duplicates"] == 1
    assert len(whatsapp._load()["messages"]) == 1
    # a replayed old signed message is kept for the record but never reopens the 24h window
    old = _inbound("wamid.OLD", ts=time.time() - 30 * 86400, frm="201000000001")
    assert _post(c, old).status_code == 200
    assert whatsapp.window("201000000001")["open"] is False
    # other phone numbers on the same app are ignored
    assert _post(c, _inbound("wamid.OTHER", pnid="999")).json()["ignored"] == 1


def test_status_updates_stored(env):
    _configure()
    c = TestClient(app)
    raw = json.dumps({"object": "whatsapp_business_account", "entry": [{"id": "1", "changes": [{"field": "messages", "value": {
        "metadata": {"phone_number_id": PNID}, "statuses": [{"id": "wamid.S1", "status": "delivered",
        "timestamp": str(int(time.time())), "recipient_id": USER,
        "pricing": {"billable": False, "pricing_model": "PMP", "type": "free_customer_service", "category": "service"}}]}}]}]}).encode()
    assert _post(c, raw).json()["statuses"] == 1
    st = c.get("/api/admin/whatsapp/inbox", headers=H).json()["statuses"]
    assert st[0]["status"] == "delivered" and st[0]["pricing"]["category"] == "service"


# ------------------------------------------------------------------ window logic + paid block
def test_window_logic(env):
    _configure()
    now = time.time()
    whatsapp.ingest(json.loads(_inbound("wamid.W", ts=now - 3600)), PNID, now)
    assert whatsapp.window(USER, now)["open"] is True
    assert whatsapp.window(USER, now + 23 * 3600 - 60)["open"] is True
    assert whatsapp.window(USER, now + 23 * 3600 + 60)["open"] is False
    assert whatsapp.window("201111111111", now)["open"] is False
    p = whatsapp.classify({"to": "+" + USER, "text": "أهلًا"}, now)
    assert p["to"] == USER and p["cost"]["category"] == "service" and p["cost"]["paid"] is False
    with pytest.raises(whatsapp.WhatsAppError, match="window_closed"):
        whatsapp.classify({"to": "201111111111", "text": "x"}, now)
    with pytest.raises(whatsapp.WhatsAppError, match="window_closed"):
        whatsapp.classify({"to": USER, "text": "x"}, now + 25 * 3600)
    c = TestClient(app)
    r = c.post("/api/admin/whatsapp/request", json={"to": "201111111111", "text": "x"}, headers=H)
    assert r.status_code == 409 and approvals.listing() == []


def test_paid_block(env, graph):
    _configure()
    c = TestClient(app)
    tpl = {"to": USER, "type": "template", "template": "hello_world", "language": "en_US", "category": "utility"}
    r = c.post("/api/admin/whatsapp/request", json=tpl, headers=H)
    assert r.status_code == 409 and "WHATSAPP_ALLOW_PAID" in r.json()["detail"]
    assert approvals.listing() == [] and graph.calls == []
    vault.put("WHATSAPP_ALLOW_PAID", "0")
    assert c.post("/api/admin/whatsapp/request", json=tpl, headers=H).status_code == 409
    vault.put("WHATSAPP_ALLOW_PAID", "1")
    r = c.post("/api/admin/whatsapp/request", json=tpl, headers=H)
    assert r.status_code == 200
    req = r.json()["request"]
    assert req["status"] == "pending" and req["payload"]["cost"] == {
        "category": "utility", "paid": True, "label_ar": req["payload"]["cost"]["label_ar"]}
    assert "مدفوع" in req["title"] and graph.calls == []          # still nothing sent: approval required
    # owner revokes the paid setting before approving: the approval is refused and nothing is sent
    vault.delete("WHATSAPP_ALLOW_PAID")
    assert c.post(f"/api/admin/requests/{req['id']}/approve", headers=H).status_code == 409
    assert graph.calls == [] and approvals.listing()[0]["status"] == "pending"
    vault.put("WHATSAPP_ALLOW_PAID", "1")
    ok = c.post(f"/api/admin/requests/{req['id']}/approve", headers=H)
    assert ok.status_code == 200 and len(graph.calls) == 1
    body = graph.calls[0]["json"]
    assert body["type"] == "template" and body["template"]["name"] == "hello_world"
    assert whatsapp.usage()["paid_today"] == 1


def test_service_tier_guard(env, monkeypatch):
    _configure()
    whatsapp.ingest(json.loads(_inbound()), PNID)
    d = whatsapp._load()
    d["monthly"][whatsapp._month()] = whatsapp.SERVICE_FREE_TIER - whatsapp.SERVICE_MARGIN
    whatsapp._save(d)
    with pytest.raises(whatsapp.WhatsAppError, match="service_tier_guard"):
        whatsapp.classify({"to": USER, "text": "x"})
    vault.put("WHATSAPP_ALLOW_PAID", "1")
    assert whatsapp.classify({"to": USER, "text": "x"})["cost"]["paid"] is True


# ------------------------------------------------------------------ approval round trip: exactly once
def test_approval_round_trip_sends_exactly_once(env, graph):
    _configure()
    c = TestClient(app)
    assert _post(c, _inbound()).status_code == 200
    r = c.post("/api/admin/whatsapp/request", json={"to": USER, "text": "شكرًا لتواصلك"}, headers=H)
    assert r.status_code == 200 and graph.calls == []           # filing a request sends nothing
    rid = r.json()["request"]["id"]
    assert c.post(f"/api/admin/requests/{rid}/approve").status_code == 401
    ok = c.post(f"/api/admin/requests/{rid}/approve", headers=H)
    assert ok.status_code == 200 and ok.json()["request"]["status"] == "done"
    assert len(graph.calls) == 1
    call = graph.calls[0]
    assert call["path"] == f"/v27.0/{PNID}/messages" and call["auth"] == f"Bearer {TOKEN}"
    assert call["json"] == {"messaging_product": "whatsapp", "recipient_type": "individual", "to": USER, "type": "text",
                            "text": {"preview_url": False, "body": "شكرًا لتواصلك"}}
    assert c.post(f"/api/admin/requests/{rid}/approve", headers=H).status_code == 409
    assert len(graph.calls) == 1                                  # never twice
    rej = c.post("/api/admin/whatsapp/request", json={"to": USER, "text": "ثانية"}, headers=H).json()["request"]
    c.post(f"/api/admin/requests/{rej['id']}/reject", json={"reason": "لا"}, headers=H)
    assert c.post(f"/api/admin/requests/{rej['id']}/approve", headers=H).status_code == 409
    assert len(graph.calls) == 1
    inbox = c.get("/api/admin/whatsapp/inbox", headers=H).json()
    assert inbox["sent"][0]["id"] == "wamid.TEST1" and inbox["usage"]["sent_today"] == 1
    assert inbox["usage"]["service_this_month"] == 1
    # email requests are unaffected
    m = approvals.create("mail.send", "t", {"to": "a@b.co", "subject": "s", "body": "b"})
    assert m["kind"] == "mail.send" and m["payload"]["to"] == "a@b.co"


# ------------------------------------------------------------------ caps
def test_daily_caps(env, graph, monkeypatch):
    _configure()
    monkeypatch.setenv("WHATSAPP_DAILY_CAP", "2")
    monkeypatch.setenv("WHATSAPP_DAILY_PAID_CAP", "999")  # env can only lower a hard cap
    assert whatsapp.daily_paid_cap() == whatsapp.HARD_DAILY_PAID_CAP and whatsapp.daily_cap() == 2
    c = TestClient(app)
    _post(c, _inbound())
    ids = [c.post("/api/admin/whatsapp/request", json={"to": USER, "text": f"m{i}"}, headers=H).json()["request"]["id"]
           for i in range(3)]
    assert c.post(f"/api/admin/requests/{ids[0]}/approve", headers=H).status_code == 200
    assert c.post(f"/api/admin/requests/{ids[1]}/approve", headers=H).status_code == 200
    third = c.post(f"/api/admin/requests/{ids[2]}/approve", headers=H)
    assert third.status_code == 409 and "اليومي" in third.json()["detail"]
    assert len(graph.calls) == 2
    # paid cap
    monkeypatch.setenv("WHATSAPP_DAILY_CAP", "50")
    monkeypatch.setenv("WHATSAPP_DAILY_PAID_CAP", "1")
    vault.put("WHATSAPP_ALLOW_PAID", "1")
    tpl = {"to": USER, "type": "template", "template": "order_update", "language": "ar", "category": "utility"}
    t1, t2 = (c.post("/api/admin/whatsapp/request", json=tpl, headers=H).json()["request"]["id"] for _ in range(2))
    assert c.post(f"/api/admin/requests/{t1}/approve", headers=H).status_code == 200
    assert c.post(f"/api/admin/requests/{t2}/approve", headers=H).status_code == 409
    assert len(graph.calls) == 3


# ------------------------------------------------------------------ secrets never leak
def test_no_token_in_logs_or_errors(env, graph, caplog):
    caplog.set_level(logging.DEBUG)
    _configure()
    c = TestClient(app)
    _post(c, _inbound())
    graph.fail = 401  # Graph's error message echoes the token: it must be redacted
    rid = c.post("/api/admin/whatsapp/request", json={"to": USER, "text": "x"}, headers=H).json()["request"]["id"]
    bad = c.post(f"/api/admin/requests/{rid}/approve", headers=H)
    assert bad.status_code == 502
    assert approvals.listing()[0]["status"] == "failed"
    assert c.post(f"/api/admin/requests/{rid}/approve", headers=H).status_code == 409  # no silent retry
    blobs = [bad.text, caplog.text, json.dumps(approvals.listing()), open(whatsapp.path()).read(),
             c.get("/api/admin/whatsapp", headers=H).text, c.get("/api/admin/whatsapp/inbox", headers=H).text,
             c.get("/health").text, c.get("/api/admin/health", headers=H).text, _post(c, b"{}", sig="sha256=" + "1" * 64).text,
             c.get("/api/whatsapp/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "x",
                                                    "hub.challenge": "1"}).text]
    for b in blobs:
        for s in (TOKEN, SECRET, VERIFY):
            assert s not in b
    assert "[redacted]" in json.dumps(approvals.listing(), ensure_ascii=False)
