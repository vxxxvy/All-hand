"""D-0058: /api/auth/request answers a stranger's ID like the owner's (report 7, M-10), but two other answers still
told which ID is the owner's: verify said «wrong code» for the owner's ID and «expired or not requested» for any
other, and only the owner's ID counted toward the per-address live-code quota (IP_LIVE), so the next request 429'd."""
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app import auth, main, telegram, vault

OWNER, OTHER = "555000111", "123456789"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("AGOS_VAULT_PATH", str(tmp_path / "v.json"))
    monkeypatch.setenv("AGOS_BYOK_KEK", "k" * 40)
    monkeypatch.setenv("AGOS_ADMIN_CODE", "admin-code-123456789")
    sent = []

    def handler(req: httpx.Request):
        if req.url.path.endswith("/sendMessage"):
            sent.append(json.loads(req.content or b"{}"))
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})
        return httpx.Response(200, json={"ok": True, "result": {}})
    monkeypatch.setattr(telegram, "TRANSPORT", httpx.MockTransport(handler))
    vault.put("TELEGRAM_BOT_TOKEN", "123456:" + "A" * 35, "t")
    vault.put("OWNER_TELEGRAM_ID", OWNER, "t")
    vault.put("TELEGRAM_BOT_USERNAME", "agos_a_bot", "t")
    for t in (auth._CODE, auth._REQS, auth._FAILS, auth._IP_SENT, auth._LAST):
        t.clear()
    auth._SENT.clear()
    auth._CACHE.update(at=0.0, sessions=None)
    monkeypatch.setattr(auth, "RESEND_GAP", 0)
    return TestClient(main.app, base_url="https://testserver"), sent


def _verify_reply(c, tid):
    ch = c.post("/api/auth/request", json={"telegram_id": tid}).json()["challenge"]
    v = c.post("/api/auth/verify", json={"telegram_id": tid, "code": "00000001", "challenge": ch})
    return v.status_code, v.json()["detail"]


def test_verify_answers_the_same_for_the_owner_and_a_stranger(client):
    c, _ = client
    assert _verify_reply(c, OWNER) == _verify_reply(c, OTHER)


def _third_request_status(c, tid):
    for t in (auth._CODE, auth._REQS, auth._IP_SENT, auth._LAST):
        t.clear()
    auth._SENT.clear()
    c.post("/api/auth/request", json={"telegram_id": tid})
    c.post("/api/auth/request", json={"telegram_id": tid})
    return c.post("/api/auth/request", json={"telegram_id": "999888777"}).status_code


def test_the_live_code_quota_does_not_tell_which_id_is_the_owners(client):
    c, _ = client
    assert _third_request_status(c, OWNER) == _third_request_status(c, OTHER)


# The two tests above prove D-0058 on main (wrong answers that tell the owner's ID apart). The two below are guards
# of the fix, not proofs of the defect: on main they pass (no sign-in) or cannot run (no delivery estimate exists).


def test_guard_a_strangers_challenge_never_signs_in_and_sends_nothing(client):
    c, sent = client
    ch = c.post("/api/auth/request", json={"telegram_id": OTHER}).json()["challenge"]
    assert sent == []
    for code in ("00000000", "12345678", "99999999"):
        v = c.post("/api/auth/verify", json={"telegram_id": OWNER, "code": code, "challenge": ch})
        assert v.status_code == 400 and "ok" not in v.json() and "agos_session" not in v.cookies


def test_guard_a_decoy_waits_like_a_real_delivery(client, monkeypatch):
    """verify waits while a real code is being sent; a decoy that answered at once would be told apart by timing."""
    import asyncio
    c, _ = client
    seen = []
    real_sleep = asyncio.sleep

    async def spy(s, *a, **k):
        seen.append(s)
        return await real_sleep(0)
    monkeypatch.setattr(asyncio, "sleep", spy)
    monkeypatch.setattr(auth, "_DELIVERY_S", [0.25])
    c.post("/api/auth/request", json={"telegram_id": OTHER})
    assert 0.25 in seen
