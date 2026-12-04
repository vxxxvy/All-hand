"""AGOS Requests: agents only file mail requests; the owner's approval sends exactly the stored message, once."""
import asyncio
import base64
import email
import email.policy
import json
import os

import httpx
import pytest
from fastapi.testclient import TestClient

from app import admin, agents, approvals, tools, vault
from app.main import app

CODE = "test-admin-code-0123456789"
H = {"x-admin-code": CODE}


@pytest.fixture
def env(tmp_path, monkeypatch):
    (tmp_path / "v").mkdir()
    monkeypatch.setenv("AGOS_VAULT_PATH", str(tmp_path / "v" / "vault.json"))
    monkeypatch.delenv("AGOS_REQUESTS_PATH", raising=False)
    monkeypatch.setenv("AGOS_BYOK_KEK", "k" * 48)
    monkeypatch.setenv("AGOS_ADMIN_CODE", CODE)
    admin._FAILS.clear()
    admin._TOKEN.clear()
    return tmp_path


def _gmail(sent: list):
    def handler(req: httpx.Request):
        if req.url.path.endswith("/token"):
            return httpx.Response(200, json={"access_token": "at-1", "expires_in": 3600})
        if req.url.path.endswith("/messages/send"):
            sent.append(email.message_from_bytes(base64.urlsafe_b64decode(json.loads(req.content)["raw"]), policy=email.policy.default))
            return httpx.Response(200, json={"id": f"gm-{len(sent)}"})
        return httpx.Response(404)
    return httpx.MockTransport(handler)


def _connect():
    vault.put("GOOGLE_OAUTH_CLIENT_ID", "cid")
    vault.put("GOOGLE_OAUTH_CLIENT_SECRET", "csec")
    vault.put("GOOGLE_REFRESH_TOKEN", "rt", "oauth")
    vault.put("GOOGLE_ACCOUNT", json.dumps({"email": "agos@example.com"}), "oauth")


def test_tool_files_request_and_sends_nothing(env):
    sent: list = []
    admin.GOOGLE_TRANSPORT = _gmail(sent)
    try:
        approvals.RUN_ID.set("run-abc")
        out = asyncio.run(tools.call_tool("request_email", {"spec": {"to": "client@example.org", "subject": "عرض سعر",
                                                                     "body": "مرحبًا"}}, {"request_email"}))
        assert "بانتظار موافقة المالك" in out and "لم يُرسل" in out
        assert sent == []
        rs = approvals.listing("pending")
        assert len(rs) == 1 and rs[0]["run_id"] == "run-abc" and rs[0]["payload"]["to"] == "client@example.org"
        assert oct(os.stat(approvals.path()).st_mode)[-3:] == "600"
        # flat args work too; bad recipients are refused before anything is stored
        out = asyncio.run(tools.call_tool("request_email", {"to": "not-an-email", "subject": "x", "body": "y"},
                                          {"request_email"}))
        assert out.startswith("خطأ") and len(approvals.listing()) == 1
    finally:
        admin.GOOGLE_TRANSPORT = None


def test_limits_per_run_and_queue(env, monkeypatch):
    for i in range(approvals.MAX_PER_RUN):
        approvals.create("mail.send", "t", {"to": "a@b.co", "subject": "s", "body": "b"}, "run-1")
    with pytest.raises(approvals.ApprovalError, match="run_limit"):
        approvals.create("mail.send", "t", {"to": "a@b.co", "subject": "s", "body": "b"}, "run-1")
    monkeypatch.setattr(approvals, "MAX_PENDING", 4)
    approvals.create("mail.send", "t", {"to": "a@b.co", "subject": "s", "body": "b"}, "run-2")
    with pytest.raises(approvals.ApprovalError, match="queue_full"):
        approvals.create("mail.send", "t", {"to": "a@b.co", "subject": "s", "body": "b"}, "run-3")
    with pytest.raises(approvals.ApprovalError, match="bad_kind"):
        approvals.create("shell.exec", "t", {}, "")


def test_owner_approves_once_exact_payload(env):
    sent: list = []
    admin.GOOGLE_TRANSPORT = _gmail(sent)
    try:
        c = TestClient(app)
        r = approvals.create("mail.send", "t", {"to": "client@example.org", "subject": "عرض  سعر\n", "body": "النص"})
        assert c.get("/api/admin/requests").status_code == 401  # owner only
        assert c.post(f"/api/admin/requests/{r['id']}/approve").status_code == 401
        # not connected: refused, and the request stays pending
        assert c.post(f"/api/admin/requests/{r['id']}/approve", headers=H).status_code == 409
        assert approvals.listing()[0]["status"] == "pending"
        _connect()
        ok = c.post(f"/api/admin/requests/{r['id']}/approve", headers=H)
        assert ok.status_code == 200 and ok.json()["request"]["status"] == "done"
        assert len(sent) == 1
        m = sent[0]
        assert m["To"] == "client@example.org" and m["From"] == "agos@example.com"
        assert m["Subject"] == "عرض سعر" and m["X-AGOS-Request"] == r["id"]
        assert m.get_content().strip() == "النص"
        again = c.post(f"/api/admin/requests/{r['id']}/approve", headers=H)
        assert again.status_code == 409 and len(sent) == 1  # never twice
        lst = c.get("/api/admin/requests", headers=H).json()
        assert lst["counts"] == {"done": 1}
    finally:
        admin.GOOGLE_TRANSPORT = None


def test_reject_and_failed_send_are_recorded(env):
    c = TestClient(app)
    r1 = approvals.create("mail.send", "t", {"to": "a@b.co", "subject": "s", "body": "b"})
    rej = c.post(f"/api/admin/requests/{r1['id']}/reject", json={"reason": "لا"}, headers=H)
    assert rej.json()["request"]["status"] == "rejected"
    assert c.post(f"/api/admin/requests/{r1['id']}/approve", headers=H).status_code == 409
    _connect()
    admin.GOOGLE_TRANSPORT = httpx.MockTransport(
        lambda req: httpx.Response(200, json={"access_token": "a", "expires_in": 60}) if req.url.path.endswith("/token")
        else httpx.Response(500))
    try:
        r2 = approvals.create("mail.send", "t", {"to": "a@b.co", "subject": "s", "body": "b"})
        # Gmail answered 500: the message may have been accepted, so the request is in_doubt, not failed
        # (roadmap P0; tests/test_approvals_mail_outcome.py covers every outcome)
        assert c.post(f"/api/admin/requests/{r2['id']}/approve", headers=H).status_code == 409
        assert next(x for x in approvals.listing() if x["id"] == r2["id"])["status"] == "in_doubt"
        assert c.post(f"/api/admin/requests/{r2['id']}/approve", headers=H).status_code == 409  # no silent retry
    finally:
        admin.GOOGLE_TRANSPORT = None


def test_tool_hidden_without_store(tmp_path, monkeypatch):
    monkeypatch.setenv("AGOS_REQUESTS_PATH", str(tmp_path / "missing" / "r.json"))
    assert not tools.exec_allowed("request_email", True)
    assert "request_email" in agents.ROLES["writer"].tools
