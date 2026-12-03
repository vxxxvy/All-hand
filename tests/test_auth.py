"""Owner sign-in through Telegram: code request, verify, session cookie, the gate, the shared profile."""
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app import auth, main, telegram, vault


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("AGOS_VAULT_PATH", str(tmp_path / "v.json"))
    monkeypatch.setenv("AGOS_BYOK_KEK", "k" * 40)
    monkeypatch.setenv("AGOS_ADMIN_CODE", "admin-code-123456789")
    sent = []

    def handler(req: httpx.Request):
        body = json.loads(req.content or b"{}")
        if req.url.path.endswith("/sendMessage"):
            if body.get("chat_id") == 9999:
                return httpx.Response(200, json={"ok": False, "description": "Bad Request: chat not found"})
            sent.append(body)
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})
        return httpx.Response(200, json={"ok": True, "result": {}})
    monkeypatch.setattr(telegram, "TRANSPORT", httpx.MockTransport(handler))
    vault.put("TELEGRAM_BOT_TOKEN", "123456:" + "A" * 35, "t")
    vault.put("OWNER_TELEGRAM_ID", "555000111", "t")
    vault.put("TELEGRAM_BOT_USERNAME", "agos_a_bot", "t")
    auth._CODE.clear(); auth._REQS.clear(); auth._FAILS.clear(); auth._CACHE.update(at=0.0, sessions=None)
    return TestClient(main.app, base_url="https://testserver"), sent


def _code(sent):
    return "".join(c for c in sent[-1]["text"].split("\n")[0] if c.isdigit())


def test_gate_closes_api_until_signed_in(env):
    c, sent = env
    assert c.get("/api/auth/state").json() == {"enabled": True, "signed_in": False, "bot": "agos_a_bot"}
    r = c.get("/api/runs", headers={"X-Client-Key": "cli_" + "a" * 32})
    assert r.status_code == 401 and r.json()["auth"] == "required"
    assert c.get("/health").status_code == 200 and c.get("/").status_code == 200


def test_admin_code_is_emergency_fallback(env):
    c, sent = env
    assert c.get("/api/admin/session", headers={"X-Admin-Code": "admin-code-123456789"}).status_code == 200
    assert c.get("/api/admin/session", headers={"X-Admin-Code": "wrong-code-000000000"}).status_code in (401, 403)
    # the header opens admin routes only, not the rest of the API
    assert c.get("/api/runs", headers={"X-Admin-Code": "admin-code-123456789"}).status_code == 401


def test_wrong_id_gets_no_code(env):
    c, sent = env
    assert c.post("/api/auth/request", json={"telegram_id": "12345"}).status_code == 403
    assert sent == []


def test_sign_in_flow_and_shared_profile(env):
    c, sent = env
    old_key = "cli_" + "b" * 32
    assert c.post("/api/auth/request", json={"telegram_id": "555000111"}).json()["sent"] is True
    assert sent[-1]["chat_id"] == 555000111
    code = _code(sent)
    assert len(code) == 6
    bad = c.post("/api/auth/verify", json={"telegram_id": "555000111", "code": "000000" if code != "000000" else "111111"})
    assert bad.status_code == 400 and "بقي 4" in bad.json()["detail"]
    r = c.post("/api/auth/verify", json={"telegram_id": "555000111", "code": code, "client_key": old_key,
                                         "memory_space": "mem_" + "c" * 32})
    assert r.status_code == 200 and r.json()["client_key"] == old_key  # first sign-in adopts this browser's history
    assert "httponly" in r.headers["set-cookie"].lower() and "samesite=strict" in r.headers["set-cookie"].lower()
    assert c.get("/api/runs", headers={"X-Client-Key": old_key}).status_code == 200
    assert c.get("/api/admin/session").status_code == 200  # the session opens the owner console without the code
    assert telegram.link()["user_id"] == 555000111  # the bot is linked to the owner's history
    stored = vault.read("AUTH_SESSIONS", "owner", "test")
    assert c.cookies.get(auth.COOKIE) not in stored  # only the hash is kept
    # a second device gets the same keys
    c2 = TestClient(main.app, base_url="https://testserver")
    auth._CODE.clear()
    c2.post("/api/auth/request", json={"telegram_id": "555000111"})
    r2 = c2.post("/api/auth/verify", json={"telegram_id": "555000111", "code": _code(sent), "client_key": "cli_" + "d" * 32})
    assert r2.json()["client_key"] == old_key
    assert auth.aliases(auth._sha(old_key)) == [auth._sha("cli_" + "d" * 32)]
    assert c.post("/api/auth/logout").json()["ok"] is True
    assert c.get("/api/admin/session").status_code == 401


def test_code_expires_after_five_wrong_tries(env):
    c, sent = env
    c.post("/api/auth/request", json={"telegram_id": "555000111"})
    code = _code(sent)
    wrong = "123456" if code != "123456" else "654321"
    for _ in range(5):
        r = c.post("/api/auth/verify", json={"telegram_id": "555000111", "code": wrong})
    assert "انتهت المحاولات" in r.json()["detail"]
    assert c.post("/api/auth/verify", json={"telegram_id": "555000111", "code": code}).status_code == 400


def test_bot_not_started_tells_how(env, monkeypatch):
    c, sent = env
    vault.put("OWNER_TELEGRAM_ID", "9999", "t")
    r = c.post("/api/auth/request", json={"telegram_id": "9999"})
    assert r.status_code == 409 and r.json()["detail"]["link"] == "https://t.me/agos_a_bot"


def test_resend_waits(env):
    c, sent = env
    c.post("/api/auth/request", json={"telegram_id": "555000111"})
    assert c.post("/api/auth/request", json={"telegram_id": "555000111"}).status_code == 429


def test_disabled_without_owner_id(tmp_path, monkeypatch):
    monkeypatch.setenv("AGOS_VAULT_PATH", str(tmp_path / "v.json"))
    monkeypatch.setenv("AGOS_BYOK_KEK", "k" * 40)
    monkeypatch.delenv("AGOS_OWNER_TELEGRAM_ID", raising=False)
    c = TestClient(main.app)
    assert c.get("/api/auth/state").json()["enabled"] is False
    assert c.get("/api/runs", headers={"X-Client-Key": "cli_" + "a" * 32}).status_code == 200
