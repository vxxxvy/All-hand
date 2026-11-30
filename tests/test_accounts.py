"""AGOS Operations: sensitive-content detector, the accounts registry (secrets lifecycle, info, activity), the
Telegram path (a password in a chat message is vaulted on its account, the message deleted, no run started) and the
web guard (a goal with a password is refused)."""
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app import accounts, admin, main, sensitive, telegram, vault
from app.main import app
from tests.test_telegram import CODE, H, FakeBot, _pair, _setup, _update

PW = "Xy7!secretPass"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("AGOS_VAULT_PATH", str(tmp_path / "v" / "vault.json"))
    monkeypatch.setenv("AGOS_BYOK_KEK", "k" * 48)
    monkeypatch.setenv("AGOS_ADMIN_CODE", CODE)
    monkeypatch.setenv("AGOS_PUBLIC_URL", "https://agos.example")
    monkeypatch.setenv("AGOS_APPROVALS_PATH", str(tmp_path / "a" / "approvals.json"))
    admin._FAILS.clear()
    return tmp_path


# ------------------------------------------------------------------ detector
@pytest.mark.parametrize("text,kind,site", [
    (f"حساب قوقل owner.test@gmail.com وكلمة السر {PW}", "password", "google.com"),
    (f"email: a.user@outlook.com\npassword: {PW}", "password", "microsoft.com"),
    (f"owner.test@gmail.com {PW}", "password", "google.com"),
    ("مفتاح openrouter sk-or-v1-" + "a1" * 20, "api_key", "openrouter.ai"),
    ("ghp_" + "A1" * 18, "api_key", "github.com"),
    ("AIza" + "B" * 35, "api_key", "google.com"),
])
def test_detects_secrets_and_their_site(text, kind, site):
    d = sensitive.detect(text)
    assert d and d["items"][0]["kind"] == kind and d["site"] == site
    assert d["items"][0]["value"] not in d["rest"]


@pytest.mark.parametrize("text", ["ادرس سوق المقاهي في جدة واقترح خطة", "please pass the test suite",
                                  "السر وراء النجاح هو الاستمرار", "token limit is high", "راسلني على owner@example.com",
                                  "الكود 482913 في الفاتورة"])
def test_ordinary_text_is_not_a_secret(text):
    assert sensitive.detect(text) is None


# ------------------------------------------------------------------ registry
def test_lifecycle_replace_check_and_spent_refused(env):
    out = accounts.add_secret("github.com", "api_key", "ghp_" + "A1" * 18, identifier="octo", source="web")
    aid = out["account"]["id"]
    assert out["secret"]["state"] == "unverified"  # never "verified" just because it exists
    raw = open(accounts._path(), "rb").read()
    assert b"octo" not in raw and b"ghp_" not in raw  # the registry file is encrypted, values are not in it at all
    again = accounts.add_secret(aid, "api_key", "ghp_" + "A1" * 18)
    assert again["duplicate"] is True
    accounts.add_secret(aid, "api_key", "ghp_" + "B2" * 18)
    a = accounts.get(aid)
    states = sorted(s["state"] for s in a["secrets"])
    assert states == ["replaced", "unverified"] and a["counts"]["live"] == 1 and a["counts"]["spent"] == 1
    old = next(s for s in a["secrets"] if s["state"] == "replaced")
    with pytest.raises(accounts.AccountError, match="spent"):
        accounts.secret_value(aid, old["n"], "test", "t")
    with pytest.raises(accounts.AccountError, match="replaced_is_final"):
        accounts.set_state(aid, old["n"], "verified")
    new = next(s for s in a["secrets"] if s["state"] == "unverified")

    def gh(request):
        assert request.headers["authorization"] == "Bearer ghp_" + "B2" * 18
        return httpx.Response(200, json={"login": "octo"})
    accounts.TRANSPORT = httpx.MockTransport(gh)
    try:
        import asyncio
        r = asyncio.run(accounts.check(aid, new["n"]))
        assert r["ok"] is True
        assert next(s for s in r["account"]["secrets"] if s["n"] == new["n"])["state"] == "verified"
        accounts.TRANSPORT = httpx.MockTransport(lambda q: httpx.Response(401))
        r = asyncio.run(accounts.check(aid, new["n"]))
        assert r["ok"] is False and next(s for s in r["account"]["secrets"] if s["n"] == new["n"])["state"] == "revoked"
    finally:
        accounts.TRANSPORT = None
    acts = [x["action"] for x in accounts.get(aid)["activity"]]
    assert "secret_check" in acts and "secret_added" in acts


def test_otp_is_single_use_and_info_refuses_secrets(env):
    aid = accounts.add_secret("example.com", "otp", "482913")["account"]["id"]
    assert accounts.secret_value(aid, 1, "login_typed", "t") == "482913"
    with pytest.raises(accounts.AccountError, match="spent"):
        accounts.secret_value(aid, 1, "login_typed", "t")
    with pytest.raises(accounts.AccountError, match="info_has_secret"):
        accounts.add_info(aid, f"password: {PW}")
    accounts.add_info(aid, "الحساب للفواتير فقط", url="https://example.com/billing")
    assert accounts.get(aid)["info"][0]["text"] == "الحساب للفواتير فقط"


def test_api_hides_values_and_reveal_needs_a_signed_in_owner(env):
    c = TestClient(app)
    r = c.post("/api/accounts", json={"site": "https://www.GitHub.com/login", "identifier": "octo"}, headers=H)
    assert r.status_code == 200 and r.json()["site"] == "github.com"
    aid = r.json()["id"]
    assert c.post(f"/api/accounts/{aid}/secrets", json={"kind": "password", "value": PW}, headers=H).status_code == 200
    body = json.dumps([c.get("/api/accounts", headers=H).json(), c.get(f"/api/accounts/{aid}", headers=H).json()])
    assert PW not in body
    assert c.post(f"/api/accounts/{aid}/secrets/1/reveal", headers=H).status_code == 401  # the CLI code is not enough
    assert c.get("/api/accounts").status_code in (401, 403)


def test_goal_with_a_password_is_refused(env):
    c = TestClient(app)
    r = c.post("/api/runs", json={"goal": f"سجل دخول owner.test@gmail.com كلمة السر {PW}"},
               headers={"x-client-key": "cli_" + "a" * 32})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "goal_has_secret"


# ------------------------------------------------------------------ Telegram
class DeletingBot(FakeBot):
    def handler(self, request):
        if request.url.path.endswith("/deleteMessage"):
            self.calls.append(("deleteMessage", json.loads(request.content)))
            return httpx.Response(200, json={"ok": True, "result": True})
        return super().handler(request)


def test_password_in_chat_goes_to_the_account_not_to_a_task(env, monkeypatch):
    fb = DeletingBot()
    monkeypatch.setattr(telegram, "TRANSPORT", httpx.MockTransport(fb.handler))
    for d in (telegram._PAIR, telegram._PENDING, telegram._ASKS, telegram._WATCH):
        d.clear()
    telegram._SEEN.clear()
    started = []

    async def no_launch(*a, **kw):
        started.append(1)
    monkeypatch.setattr(main, "launch", no_launch)
    c = TestClient(app)
    secret = _setup(c, fb)
    _pair(c, secret)
    _update(c, secret, 40, f"هذا حساب قوقل owner.test@gmail.com وكلمة السر {PW} سجل الدخول")
    assert not started
    assert fb.sent("deleteMessage")[-1] == {"chat_id": 555, "message_id": 1040}
    wire = json.dumps(fb.calls, ensure_ascii=False)
    assert PW not in wire and "owner.test@gmail.com" not in wire  # neither the password nor the full email echoed
    assert "وأكد Telegram الحذف" in fb.texts() and "/#/ops/ac_" in fb.texts()
    [acc] = accounts.listing()
    assert acc["site"] == "google.com" and acc["identifier"] == "owner.test@gmail.com" and acc["counts"]["live"] == 1
    full = accounts.get(acc["id"])
    assert vault.get(next(iter(accounts._load()["accounts"].values()))["secrets"][0]["vault"]) == PW
    assert full["secrets"][0]["source"] == "telegram"


def test_undeleted_message_is_reported_honestly(env, monkeypatch):
    fb = FakeBot()  # deleteMessage answers without result=True
    monkeypatch.setattr(telegram, "TRANSPORT", httpx.MockTransport(fb.handler))
    for d in (telegram._PAIR, telegram._PENDING, telegram._ASKS, telegram._WATCH):
        d.clear()
    telegram._SEEN.clear()
    c = TestClient(app)
    secret = _setup(c, fb)
    _pair(c, secret)
    _update(c, secret, 50, "ghp_" + "Z9" * 18)
    assert "احذفها يدويًا" in fb.texts() and "وأكد Telegram الحذف" not in fb.texts()
