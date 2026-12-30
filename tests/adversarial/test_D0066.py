"""D-0066 (found by the independent review of #637 by all-us, review 6555347072): the D-0058 fix counted a stranger's
decoy challenge in the global MAX_LIVE (20) and DAY_MAX (100) quotas. Random IDs from ten /24 networks then kept the
owner at 429 for 5 minutes (renewable), and 100 requests over about 25 minutes for a whole day, without knowing the
owner's ID. On main@4418cb0b this needed the owner's ID. Decoys count only in the per-address quotas, and are bounded
on their own (DECOY_MAX, oldest dropped)."""

import httpx
import pytest
from fastapi.testclient import TestClient

from app import auth, main, telegram, vault

OWNER = "555000111"


@pytest.fixture()
def c(tmp_path, monkeypatch):
    monkeypatch.setenv("AGOS_VAULT_PATH", str(tmp_path / "v.json"))
    monkeypatch.setenv("AGOS_BYOK_KEK", "k" * 40)
    monkeypatch.setenv("AGOS_ADMIN_CODE", "admin-code-123456789")
    monkeypatch.setattr(telegram, "TRANSPORT", httpx.MockTransport(
        lambda r: httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})))
    vault.put("TELEGRAM_BOT_TOKEN", "123456:" + "A" * 35, "t")
    vault.put("OWNER_TELEGRAM_ID", OWNER, "t")
    vault.put("TELEGRAM_BOT_USERNAME", "agos_a_bot", "t")
    for t in (auth._CODE, auth._REQS, auth._FAILS, auth._IP_SENT, auth._LAST):
        t.clear()
    auth._SENT.clear()
    monkeypatch.setattr(auth, "RESEND_GAP", 0)
    monkeypatch.setattr(auth, "_ip", lambda req: req.headers.get("x-test-ip", "198.51.100.1"))
    return TestClient(main.app, base_url="https://testserver")


def test_strangers_with_random_ids_do_not_lock_the_owner_out(c):
    for net in range(10):
        for i in range(auth.IP_LIVE):
            r = c.post("/api/auth/request", json={"telegram_id": f"9{net}{i}000000"},
                       headers={"x-test-ip": f"203.0.{net}.7"})
            assert r.status_code == 200, r.text
    r = c.post("/api/auth/request", json={"telegram_id": OWNER}, headers={"x-test-ip": "192.0.2.50"})
    assert r.status_code == 200, f"owner refused: {r.status_code} {r.text}"


def test_strangers_do_not_exhaust_the_daily_total(c, monkeypatch):
    import time as _t
    clock = [_t.time()]
    monkeypatch.setattr(auth.time, "time", lambda: clock[0])
    for rnd in range(auth.DAY_MAX // 20):
        for net in range(10):
            for i in range(auth.IP_LIVE):
                c.post("/api/auth/request", json={"telegram_id": f"8{rnd}{net}{i}00000"},
                       headers={"x-test-ip": f"203.0.{net}.7"})
        clock[0] += auth.CODE_TTL + 1
    r = c.post("/api/auth/request", json={"telegram_id": OWNER}, headers={"x-test-ip": "192.0.2.50"})
    assert r.status_code == 200, f"owner refused for the day: {r.status_code}"


def test_decoys_are_bounded_on_their_own(c, monkeypatch):
    monkeypatch.setattr(auth, "DECOY_MAX", 5)
    for net in range(8):
        r = c.post("/api/auth/request", json={"telegram_id": f"7{net}0000000"}, headers={"x-test-ip": f"203.0.{net}.7"})
        assert r.status_code == 200
    assert sum(1 for v in auth._CODE.values() if v.get("decoy")) == 5


def _probe(c, candidate):
    for net in range(10):
        for i in range(auth.IP_LIVE):
            c.post("/api/auth/request", json={"telegram_id": candidate}, headers={"x-test-ip": f"203.0.{net}.{i + 7}"})
    return c.post("/api/auth/request", json={"telegram_id": "777777777"},
                  headers={"x-test-ip": "198.18.0.9"}).status_code


def test_documented_residual_d10(c):
    """Review of #637, point 3: with ten /24 networks the global MAX_LIVE still tells whether a candidate is the
    owner's ID (only real codes fill it). Kept on purpose and written down in docs/security/DECISIONS.md, D10; this
    test pins the behaviour so a change to it is deliberate and updates D10."""
    from pathlib import Path
    assert (auth.MAX_LIVE // auth.IP_LIVE) == 10
    assert _probe(c, OWNER) == 429
    for t in (auth._CODE, auth._REQS, auth._FAILS, auth._IP_SENT, auth._LAST):
        t.clear()
    auth._SENT.clear()
    assert _probe(c, "999123456") == 200
    d = (Path(__file__).resolve().parents[2] / "docs/security/DECISIONS.md").read_text()
    assert "## D10: the global login quotas count only real codes" in d
