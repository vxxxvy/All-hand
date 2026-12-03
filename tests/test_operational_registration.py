"""Service registration: default deny, owner policy and identities, owner approval, owner-assisted completion in a
hand-off (success / refused / paused / expired), limits, persistence and no duplicate side effects."""
import json
import time

import pytest
from fastapi.testclient import TestClient

from app import accounts, approvals, browser_sessions as bs, operations, vault
from app.main import app
from ops_env import H, run, setup

ID = "owner@mail.example"
POLICY = {"automation_allowed": True, "terms_url": "https://shop.example/terms",
          "signup_url": "https://shop.example/signup", "identities": [ID], "max_per_day": 1}


@pytest.fixture
def env(tmp_path, monkeypatch):
    w, notes = setup(tmp_path, monkeypatch)
    c = TestClient(app)
    return tmp_path, w, notes, c


def _policy(c, site="shop.example", **kw):
    r = c.put(f"/api/accounts-signup/policy/{site}", json={**POLICY, **kw}, headers=H)
    assert r.status_code == 200, r.text
    return r.json()


def _approve(c, req_id):
    return c.post(f"/api/admin/requests/{req_id}/approve", headers=H)


def test_default_deny_and_identity_rules(env):
    _, w, _, c = env
    with pytest.raises(accounts.AccountError, match="signup_not_allowed"):
        accounts.request_registration("shop.example", ID)
    out = run(accounts.account_register({"service": "shop.example", "identifier": ID}))
    assert out.startswith("خطأ") and "لم يُنشأ" in out
    _policy(c, automation_allowed=False)
    with pytest.raises(accounts.AccountError, match="signup_not_allowed"):  # the owner said the terms forbid it
        accounts.request_registration("shop.example", ID)
    _policy(c)
    with pytest.raises(accounts.AccountError, match="identity_not_allowed"):
        accounts.request_registration("shop.example", "someone-else@mail.example")
    assert operations.find("registration") == [] and w.logins == {} and accounts.listing() == []
    assert c.put("/api/accounts-signup/policy/shop.example", json=POLICY).status_code == 401  # owner only
    p = accounts.signup_policy()["services"]["shop.example"]
    assert p["terms_reviewed_by"].startswith("admin:") and p["terms_reviewed_at"]


def test_owner_approves_then_completes_signup_in_session(env):
    tmp, w, notes, c = env
    _policy(c)
    tok = approvals.RUN_ID.set("run1")
    try:
        out = run(accounts.account_register({"service": "shop.example", "identifier": ID, "purpose": "orders"}))
    finally:
        approvals.RUN_ID.reset(tok)
    assert "لم يُنشأ أي حساب بعد" in out
    op = operations.find("registration")[0]
    assert op["status"] == "pending" and accounts.listing() == [] and w.logins == {}  # nothing before approval
    req_id = op["data"]["request_id"]
    r = _approve(c, req_id)
    assert r.status_code == 200, r.text
    op = operations.get(op["id"])
    assert op["status"] == "awaiting_owner" and op["data"]["handoff_op"]
    acc = accounts.get(op["data"]["account_id"])
    s = accounts._load()["accounts"][acc["id"]]["secrets"][0]
    assert s["kind"] == "password" and s["source"] == "generated"
    pw = vault.get(s["vault"])
    assert pw and pw not in (tmp / "v" / "accounts.bin").read_bytes().decode("latin-1")
    assert pw not in json.dumps(operations.get(op["id"])) and pw not in r.text
    h = operations.get(op["data"]["handoff_op"])
    assert h["data"]["reason"] == "signup" and h["data"]["allowed"] == ["shop.example"]
    link = next(n["text"] for n in notes if "/handoff#t=" in n["text"])
    token = link.split("#t=")[1].split()[0]
    hh = {**H, "x-handoff-token": token}
    f = c.post("/api/handoff/fill-password", headers=hh)
    assert f.status_code == 200 and f.json() == {"typed": True} and pw not in f.text
    d = c.post("/api/handoff/done", headers=hh)
    assert d.status_code == 200 and d.json()["handoff"]["status"] == "resumed"
    op = operations.get(op["id"])
    assert op["status"] == "active" and op["data"]["session_id"]
    assert any((x.get("facts") or {}).get("evidence") == "owner_session_for_service" for x in op["receipts"])
    assert operations.verify(op["id"])[0] is True
    assert any("اكتمل تسجيل الحساب" in n["text"] and pw not in n["text"] for n in notes)
    # approving the same request again does nothing (claimed once); executing again creates nothing new
    assert _approve(c, req_id).status_code in (400, 409)
    again = run(accounts.execute_registration({"payload": {"op_id": op["id"]}}, "admin:x"))
    assert again["already"] is True and len(accounts.listing()) == 1
    # persistent: a new process (new connection) sees the same state
    operations.reset()
    assert operations.get(op["id"])["status"] == "active"
    # revoke: AGOS's secret and session end
    rv = c.post(f"/api/accounts-signup/registrations/{op['id']}/revoke", headers=H)
    assert rv.status_code == 200 and rv.json()["registration"]["status"] == "revoked"
    assert vault.get(s["vault"]) is None and bs.describe(op["data"]["session_id"])["status"] == "revoked"


def test_refused_by_owner_and_limits(env):
    _, w, _, c = env
    _policy(c, identities=[ID, "second@mail.example"])
    r = accounts.request_registration("shop.example", ID)
    assert accounts.request_registration("shop.example", ID)["duplicate"] is True  # one open per service+identity
    with pytest.raises(accounts.AccountError, match="signup_limit"):  # max_per_day 1: no bulk accounts
        accounts.request_registration("shop.example", "second@mail.example")
    rej = c.post(f"/api/admin/requests/{r['request']['id']}/reject", json={"reason": "no"}, headers=H)
    assert rej.status_code == 200
    assert operations.get(r["op"]["id"])["status"] == "failed" and accounts.listing() == [] and w.logins == {}


def test_owner_does_not_finish_signup_expired_and_cleaned(env):
    _, w, notes, c = env
    _policy(c)
    r = accounts.request_registration("shop.example", ID)
    assert _approve(c, r["request"]["id"]).status_code == 200
    op = operations.get(r["op"]["id"])
    h_id = op["data"]["handoff_op"]
    operations.update_data(h_id, {"expires": int(time.time()) - 1})
    run(bs.sweep_handoffs())
    op = operations.get(op["id"])
    assert operations.get(h_id)["status"] == "expired" and op["status"] == "failed"
    s = accounts._load()["accounts"][op["data"]["account_id"]]["secrets"][0]
    assert s["state"] == "revoked" and vault.get(s["vault"]) is None  # the generated password is not left behind
    assert any("لم يكتمل تسجيل الحساب" in n["text"] for n in notes)


def test_policy_changed_before_approval_ran(env):
    _, w, _, c = env
    _policy(c)
    r = accounts.request_registration("shop.example", ID)
    assert c.delete("/api/accounts-signup/policy/shop.example", headers=H).status_code == 200
    res = _approve(c, r["request"]["id"])
    assert res.status_code == 409 and operations.get(r["op"]["id"])["status"] == "failed" and w.logins == {}
