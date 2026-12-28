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
    auth._CODE.clear(); auth._REQS.clear(); auth._FAILS.clear(); auth._SENT.clear(); auth._IP_SENT.clear(); auth._LAST.clear()
    auth._CACHE.update(at=0.0, sessions=None)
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
    r = c.post("/api/auth/request", json={"telegram_id": "12345"})
    # report 7, M-10: the same answer as a sent code (no oracle for the owner's ID), and nothing is sent
    assert r.status_code == 200 and r.json()["sent"] is True and r.json()["challenge"]
    assert sent == []
    v = c.post("/api/auth/verify", json={"telegram_id": "12345", "code": "12345678", "challenge": r.json()["challenge"]})
    assert v.status_code == 400


def _wrong(code):
    return "0" * len(code) if code != "0" * len(code) else "1" * len(code)


def test_sign_in_flow_and_shared_profile(env):
    c, sent = env
    old_key = "cli_" + "b" * 32
    rq = c.post("/api/auth/request", json={"telegram_id": "555000111"}).json()
    assert rq["sent"] is True and rq["digits"] == 8 and len(rq["challenge"]) >= 32
    ch = rq["challenge"]
    assert sent[-1]["chat_id"] == 555000111
    code = _code(sent)
    assert len(code) == 8
    bad = c.post("/api/auth/verify", json={"telegram_id": "555000111", "code": _wrong(code), "challenge": ch})
    assert bad.status_code == 400 and "بقي 4" in bad.json()["detail"]
    # the right code without this browser's challenge is refused
    assert c.post("/api/auth/verify", json={"telegram_id": "555000111", "code": code}).status_code == 400
    r = c.post("/api/auth/verify", json={"telegram_id": "555000111", "code": code, "challenge": ch, "client_key": old_key,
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
    auth._LAST.clear()  # the same test address: the resend gap (report 7, M-10) would make it wait
    ch2 = c2.post("/api/auth/request", json={"telegram_id": "555000111"}).json()["challenge"]
    r2 = c2.post("/api/auth/verify", json={"telegram_id": "555000111", "code": _code(sent), "challenge": ch2,
                                          "client_key": "cli_" + "d" * 32})
    assert r2.json()["client_key"] == old_key
    assert auth.aliases(auth._sha(old_key)) == [auth._sha("cli_" + "d" * 32)]
    assert c.post("/api/auth/logout").json()["ok"] is True
    assert c.get("/api/admin/session").status_code == 401


def test_code_expires_after_five_wrong_tries(env):
    c, sent = env
    ch = c.post("/api/auth/request", json={"telegram_id": "555000111"}).json()["challenge"]
    code = _code(sent)
    for _ in range(5):
        r = c.post("/api/auth/verify", json={"telegram_id": "555000111", "code": _wrong(code), "challenge": ch})
    assert "انتهت المحاولات" in r.json()["detail"]
    assert c.post("/api/auth/verify", json={"telegram_id": "555000111", "code": code, "challenge": ch}).status_code == 400


def test_bot_not_started_tells_how(env, monkeypatch):
    c, sent = env
    vault.put("OWNER_TELEGRAM_ID", "9999", "t")
    r = c.post("/api/auth/request", json={"telegram_id": "9999"})
    assert r.status_code == 200  # report 7 re-audit, N-4: the same answer and timing as any ID; told at verify
    r = c.post("/api/auth/verify", json={"telegram_id": "9999", "code": "00000000", "challenge": r.json()["challenge"]})
    assert r.status_code == 409 and r.json()["detail"]["link"] == "https://t.me/agos_a_bot"


def test_resend_waits(env):
    c, sent = env
    c.post("/api/auth/request", json={"telegram_id": "555000111"})
    assert c.post("/api/auth/request", json={"telegram_id": "555000111"}).status_code == 429


def test_closed_without_owner_id(tmp_path, monkeypatch):
    """Audit 2026-12-27 H-4: without sign-in configured the API is closed, not open to whoever reaches the port."""
    monkeypatch.setenv("AGOS_VAULT_PATH", str(tmp_path / "v.json"))
    monkeypatch.setenv("AGOS_BYOK_KEK", "k" * 40)
    monkeypatch.delenv("AGOS_OWNER_TELEGRAM_ID", raising=False)
    monkeypatch.delenv("AGOS_OPEN_MODE", raising=False)
    c = TestClient(main.app)
    st = c.get("/api/auth/state").json()
    assert st["enabled"] is False and st["signed_in"] is False and st["unconfigured"] is True
    for path in ("/api/runs", "/api/search/history", "/api/tools"):
        r = c.get(path, headers={"X-Client-Key": "cli_" + "a" * 32})
        assert r.status_code == 503 and r.json()["auth"] == "unconfigured", path
    assert c.post("/api/search", json={"query": "x"}).status_code == 503
    assert c.get("/health").status_code == 200


def test_open_mode_is_a_dev_opt_in_refused_in_production(tmp_path, monkeypatch):
    monkeypatch.setenv("AGOS_VAULT_PATH", str(tmp_path / "v.json"))
    monkeypatch.setenv("AGOS_BYOK_KEK", "k" * 40)
    monkeypatch.delenv("AGOS_OWNER_TELEGRAM_ID", raising=False)
    monkeypatch.setenv("AGOS_OPEN_MODE", "1")
    c = TestClient(main.app)
    assert c.get("/api/runs", headers={"X-Client-Key": "cli_" + "a" * 32}).status_code == 200
    monkeypatch.setenv("AGOS_ENV", "production")
    assert auth.open_mode() is False


def test_a_request_never_replaces_or_burns_the_owners_code(env):
    """Audit 2026-12-27 M-4: anyone knowing the (public) Telegram ID could replace the owner's code every 45 s and
    burn it with five wrong tries."""
    c, sent = env
    owner = c.post("/api/auth/request", json={"telegram_id": "555000111"}).json()["challenge"]
    code = _code(sent)
    attacker = TestClient(main.app, base_url="https://testserver")
    for k in list(auth._CODE):  # past the resend gap
        auth._CODE[k]["at"] -= 60
    for k in list(auth._LAST):
        auth._LAST[k] -= 60
    ach = attacker.post("/api/auth/request", json={"telegram_id": "555000111"}).json()["challenge"]
    for _ in range(5):  # the attacker burns its own challenge, not the owner's
        attacker.post("/api/auth/verify", json={"telegram_id": "555000111", "code": _wrong(code), "challenge": ach})
    r = c.post("/api/auth/verify", json={"telegram_id": "555000111", "code": code, "challenge": owner})
    assert r.status_code == 200


def test_live_codes_and_daily_sends_are_bounded(env, monkeypatch):
    c, sent = env
    monkeypatch.setattr(auth, "RESEND_GAP", 0)
    monkeypatch.setattr(auth, "IP_MAX", 100)
    for _ in range(auth.IP_LIVE):
        assert c.post("/api/auth/request", json={"telegram_id": "555000111"}).status_code == 200
    assert c.post("/api/auth/request", json={"telegram_id": "555000111"}).status_code == 429  # this address
    auth._CODE.clear()
    auth._SENT[:] = [__import__("time").time()] * auth.DAY_MAX
    assert c.post("/api/auth/request", json={"telegram_id": "555000111"}).status_code == 429


def test_a_stranger_cannot_lock_the_owner_out(env, monkeypatch):
    """Report 7, M-10: the resend gap and the live-code cap were global, so a stranger requesting the owner's code
    every 45 s kept the owner at 429. They are per address now."""
    c, sent = env
    monkeypatch.setattr(auth, "_ip", lambda req: req.headers.get("x-test-ip", "1.1.1.1"))
    for i in range(8):
        assert c.post("/api/auth/request", json={"telegram_id": "555000111"},
                      headers={"x-test-ip": f"9.9.{i}.9"}).status_code == 200
    r = c.post("/api/auth/request", json={"telegram_id": "555000111"}, headers={"x-test-ip": "5.5.5.5"})
    assert r.status_code == 200
    # the daily total: the owner's admin code passes it
    auth._SENT[:] = [__import__("time").time()] * auth.DAY_MAX
    assert c.post("/api/auth/request", json={"telegram_id": "555000111"},
                  headers={"x-test-ip": "6.6.6.6"}).status_code == 429


def test_address_tables_are_bounded(monkeypatch):
    monkeypatch.setattr(auth, "TABLE_MAX", 50)
    t: dict = {}
    for i in range(500):
        auth._window(t, f"10.0.{i // 250}.{i % 250}", 1000.0 + i).append(1000.0 + i)
    assert len(t) <= 50


def test_secure_cookie_ignores_a_client_forwarded_proto(monkeypatch):
    class R:  # a plain-http request from a non-proxy peer claiming https
        url = type("U", (), {"scheme": "http"})()
        headers = {"x-forwarded-proto": "https"}
        client = type("C", (), {"host": "203.0.113.9"})()
    monkeypatch.delenv("AGOS_ENV", raising=False)
    assert auth._secure(R()) is False
    R.client = type("C", (), {"host": "127.0.0.1"})()  # the cloudflared tunnel
    assert auth._secure(R()) is True


def test_n4_one_ipv6_64_is_one_quota(env, monkeypatch):
    c, sent = env
    monkeypatch.setattr(auth, "_ip", lambda req: req.headers.get("x-test-ip", "1.1.1.1"))
    codes = [c.post("/api/auth/request", json={"telegram_id": "555000111"},
                    headers={"x-test-ip": f"2001:db8:1:2::{i:x}"}).status_code for i in range(1, 12)]
    assert codes.count(200) <= auth.IP_LIVE and 429 in codes
    assert auth._net("2001:db8:1:2::5") == auth._net("2001:db8:1:2:ffff::1") != auth._net("2001:db8:1:3::1")
    assert auth._net("10.1.2.3") == auth._net("10.1.2.200") == auth._net("::ffff:10.1.2.9")


def test_n4_the_admin_code_passes_the_global_live_cap(env, monkeypatch):
    c, sent = env
    now = __import__("time").time()
    for i in range(auth.MAX_LIVE):
        auth._CODE[f"x{i}"] = {"sha": "", "salt": "", "until": now + 300, "tries": 0, "at": now, "ip": f"7.7.{i}.0/24"}
    assert c.post("/api/auth/request", json={"telegram_id": "555000111"}).status_code == 429
    monkeypatch.setattr(auth, "_admin_ok", lambda req: True)
    auth._LAST.clear()
    assert c.post("/api/auth/request", json={"telegram_id": "555000111"}).status_code == 200


def test_n4_the_owner_path_does_not_wait_for_telegram(env, monkeypatch):
    """The reply is built before Telegram is called: the send is a task run after the response is out."""
    import asyncio
    from fastapi import BackgroundTasks
    from app import telegram
    c, sent = env
    calls = []

    async def send(*a, **k):
        calls.append(a)
        return {"ok": True}
    monkeypatch.setattr(telegram, "send", send)

    class Req:
        headers: dict = {}
        client = type("C", (), {"host": "203.0.113.7"})()
    bg = BackgroundTasks()
    r = asyncio.run(auth.request_code(auth.RequestIn(telegram_id="555000111"), Req(), bg))
    assert r["sent"] and not calls and len(bg.tasks) == 1
    asyncio.run(bg())
    assert calls
