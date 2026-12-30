"""D-0085 (review of #637 by all-us, approval of a680c7f9; docs/security/DECISIONS.md D10, option 4): the global
MAX_LIVE / DAY_MAX were checked before the branch on the ID and held real codes only, so 20 requests for a candidate
ID from ten /24 networks, then one for another ID, answered 429 only when the candidate was the owner's ID. They now
apply to the owner's ID only, and every other ID has its own decoy counters with the same numbers."""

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


def _reset():
    for t in (auth._CODE, auth._REQS, auth._FAILS, auth._IP_SENT, auth._LAST, auth._ID_SENT):
        t.clear()
    auth._SENT.clear()


def _fill(c, candidate, prefix="203.0"):
    return [c.post("/api/auth/request", json={"telegram_id": candidate},
                   headers={"x-test-ip": f"{prefix}.{net}.{i + 7}"}).status_code
            for net in range(10) for i in range(auth.IP_LIVE)]


def _next(c, candidate):
    return c.post("/api/auth/request", json={"telegram_id": candidate}, headers={"x-test-ip": "198.18.0.9"}).status_code


def test_d10_option_4_the_owners_id_answers_like_any_other(c):
    """D-0085 (review of #637, D10 option 4): 20 requests for a candidate from ten networks, then one more for the
    same candidate and one for another ID. Before: the other ID got 429 only when the candidate was the owner's.
    Now any candidate answers 429 on its 21st request and the other ID 200, owner or not."""
    from pathlib import Path
    seen = {}
    for cand in (OWNER, "999123456"):
        _reset()
        assert _fill(c, cand) == [200] * 20
        seen[cand] = (_next(c, cand), _next(c, "777777777"))
    assert seen[OWNER] == seen["999123456"] == (429, 200), seen
    d = (Path(__file__).resolve().parents[2] / "docs/security/DECISIONS.md").read_text()
    assert "## D10: the global login quotas count only real codes" in d and "option 4 (chosen" in d


def test_d10_option_4_the_daily_total_answers_alike(c, monkeypatch):
    """DAY_MAX: 100 requests for a candidate over five code lifetimes; the 101st is 429 for any ID."""
    import time as _t
    clock = [_t.time()]
    monkeypatch.setattr(auth.time, "time", lambda: clock[0])
    seen = {}
    for cand in (OWNER, "999123456"):
        _reset()
        for rnd in range(auth.DAY_MAX // 20):
            _fill(c, cand, prefix=f"10.{rnd}")
            clock[0] += auth.CODE_TTL + 1
        seen[cand] = (_next(c, cand), _next(c, "777777777"))
    assert seen[OWNER] == seen["999123456"] == (429, 200), seen


def test_d10_option_4_evicting_a_strangers_counter_costs_id_table_max_ids(c, monkeypatch):
    """The review's caveat: evicting the counter from the bounded table brings the signal back. Only by pushing
    ID_TABLE_MAX other IDs into the table first, which at IP_DAY sends a day needs ID_TABLE_MAX / IP_DAY networks."""
    monkeypatch.setattr(auth, "ID_TABLE_MAX", 50)
    _reset()
    assert _fill(c, "999123456") == [200] * 20
    for k in range(auth.ID_TABLE_MAX):
        auth._window(auth._ID_SENT, auth._sha(f"id|{k}"), auth.time.time(), 86400, auth.ID_TABLE_MAX).append(
            auth.time.time())
    assert len(auth._ID_SENT) <= auth.ID_TABLE_MAX
    assert auth._sha("id|999123456") not in auth._ID_SENT
    assert auth.ID_TABLE_MAX // auth.IP_DAY == 5
    monkeypatch.setattr(auth, "ID_TABLE_MAX", 16384)
    assert auth.ID_TABLE_MAX // auth.IP_DAY >= 1000


def test_d10_the_owner_is_not_locked_out_by_random_ids(c):
    """Option 4 keeps D-0066: random IDs from ten networks fill no quota of the owner's."""
    _reset()
    for net in range(10):
        for i in range(auth.IP_LIVE):
            c.post("/api/auth/request", json={"telegram_id": f"9{net}{i}000000"}, headers={"x-test-ip": f"203.0.{net}.7"})
    assert _next(c, OWNER) == 200



def _fill_with_challenges(c, cand):
    out = []
    for net in range(10):
        for i in range(auth.IP_LIVE):
            r = c.post("/api/auth/request", json={"telegram_id": cand}, headers={"x-test-ip": f"203.0.{net}.{i + 7}"})
            out.append(r.json().get("challenge"))
    return out


def test_bypass_h1_burning_a_codes_tries_answers_alike(c):
    """H1: burn one code's tries (verify with a wrong code), then the 21st request."""
    res = {}
    for cand in (OWNER, "999123456"):
        _reset()
        ch = _fill_with_challenges(c, cand)[0]
        answers = [c.post("/api/auth/verify", json={"telegram_id": cand, "code": "00000000", "challenge": ch},
                          headers={"x-test-ip": "100.64.0.1"}).text for _ in range(auth.CODE_TRIES)]
        res[cand] = (answers, _next(c, cand))
    assert res[OWNER] == res["999123456"], res
    assert res[OWNER][1] == 200  # the burnt code no longer counts, for either


def test_bypass_h2_another_form_of_the_same_id_shares_its_counter(c):
    """H2: the same digits written differently are the same ID (non-digits are dropped)."""
    _reset()
    _fill_with_challenges(c, "999123456")
    assert [c.post("/api/auth/request", json={"telegram_id": v}, headers={"x-test-ip": "198.18.0.9"}).status_code
            for v in ("+999 123 456", "999-123-456")] == [429, 429]


def test_bypass_h3_a_wrong_admin_code_answers_alike(c):
    """H3: a wrong admin code on the 21st request."""
    res = {}
    for cand in (OWNER, "999123456"):
        _reset()
        _fill_with_challenges(c, cand)
        r = c.post("/api/auth/request", json={"telegram_id": cand},
                   headers={"x-test-ip": "198.18.0.9", "x-admin-code": "wrong-wrong-wrong-1"})
        res[cand] = (r.status_code, r.text)
    assert res[OWNER] == res["999123456"] and res[OWNER][0] == 429, res


def test_bypass_h4_the_429_answer_is_byte_identical(c):
    """H4: status, body and header names of the 21st request."""
    res = {}
    for cand in (OWNER, "999123456"):
        _reset()
        _fill_with_challenges(c, cand)
        r = c.post("/api/auth/request", json={"telegram_id": cand}, headers={"x-test-ip": "198.18.0.9"})
        res[cand] = (r.status_code, r.text, sorted(r.headers.keys()))
    assert res[OWNER] == res["999123456"] and res[OWNER][0] == 429, res
