"""Vault (encrypted, write-only, audited), admin gate (constant-time code, lockout) and Google OAuth + AGOS Mail
against a mock Google that checks PKCE, the redirect URI and the client secret."""
import base64
import hashlib
import json
import os
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient

from app import admin, vault
from app.main import app

CODE = "test-admin-code-0123456789"
KEK = "k" * 48


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("AGOS_VAULT_PATH", str(tmp_path / "v" / "vault.json"))
    monkeypatch.setenv("AGOS_BYOK_KEK", KEK)
    monkeypatch.setenv("AGOS_ADMIN_CODE", CODE)
    monkeypatch.setenv("AGOS_PUBLIC_URL", "https://agos.example")
    admin._FAILS.clear()
    admin._STATES.clear()
    admin._TOKEN.clear()
    return tmp_path


H = {"x-admin-code": CODE}


def test_vault_encrypts_and_never_returns_values(env):
    c = TestClient(app)
    r = c.put("/api/admin/secrets/BRAVE_API_KEY", json={"value": "brv-SECRET-123456"}, headers=H)
    assert r.status_code == 200 and "brv-SECRET" not in r.text and r.json()["secret"]["kind"] == "search"
    raw = (env / "v" / "vault.json").read_text()
    assert "brv-SECRET" not in raw  # encrypted at rest
    assert oct(os.stat(env / "v" / "vault.json").st_mode)[-3:] == "600"
    lst = c.get("/api/admin/secrets", headers=H)
    assert "brv-SECRET" not in lst.text and lst.json()["secrets"][0]["fingerprint"] == vault.fingerprint("brv-SECRET-123456")
    assert lst.json()["audit"][0]["action"] == "set"
    assert vault.read("BRAVE_API_KEY", "owner", "test") == "brv-SECRET-123456"  # server-side only


def test_vault_binds_name_and_detects_key_change(env, monkeypatch):
    vault.put("GITHUB_TOKEN", "ghp_x")
    d = json.loads((env / "v" / "vault.json").read_text())
    d["secrets"]["BRAVE_API_KEY"] = dict(d["secrets"]["GITHUB_TOKEN"])  # ciphertext moved to another name
    (env / "v" / "vault.json").write_text(json.dumps(d))
    with pytest.raises(vault.VaultError):
        vault.read("BRAVE_API_KEY", "owner", "test")
    monkeypatch.setenv("AGOS_BYOK_KEK", "z" * 48)
    with pytest.raises(vault.VaultError):
        vault.read("GITHUB_TOKEN", "owner", "test")


def test_admin_gate(env, monkeypatch):
    c = TestClient(app)
    assert c.get("/api/admin/secrets").status_code == 401
    for _ in range(4):  # with the missing code above: 5 failures
        assert c.get("/api/admin/secrets", headers={"x-admin-code": "wrong"}).status_code == 401
    assert c.get("/api/admin/secrets", headers=H).status_code == 429  # locked after 5 failures, even the right code
    admin._FAILS.clear()
    assert c.get("/api/admin/secrets", headers=H).status_code == 200
    assert c.put("/api/admin/secrets/bad-name", json={"value": "x"}, headers=H).status_code == 400
    assert c.put("/api/admin/secrets/GOOGLE_REFRESH_TOKEN", json={"value": "x"}, headers=H).status_code == 400
    monkeypatch.setenv("AGOS_ADMIN_CODE", "short")
    assert c.get("/api/admin/secrets", headers={"x-admin-code": "short"}).status_code == 503  # closed by default


class FakeGoogle:
    def __init__(self):
        self.challenge = None
        self.sent = []
        self.revoked = []

    def handler(self, req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        if u.startswith(admin.TOKEN_URL):
            f = parse_qs(req.content.decode())
            if f["client_secret"] != ["cs-test"]:
                return httpx.Response(401, json={"error": "invalid_client"})
            if f["grant_type"] == ["authorization_code"]:
                v = f["code_verifier"][0]
                ch = base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).rstrip(b"=").decode()
                if ch != self.challenge or f["redirect_uri"] != ["https://agos.example/api/oauth/google/callback"]:
                    return httpx.Response(400, json={"error": "invalid_grant"})
                return httpx.Response(200, json={"access_token": "at-1", "refresh_token": "rt-SECRET", "expires_in": 3600,
                                                 "scope": " ".join(admin.SCOPES)})
            if f["refresh_token"] == ["rt-SECRET"]:
                return httpx.Response(200, json={"access_token": "at-2", "expires_in": 3600})
            return httpx.Response(400, json={"error": "invalid_grant"})
        if u.startswith(admin.USERINFO_URL):
            return httpx.Response(200, json={"email": "agos.test@gmail.com"})
        if u.startswith(admin.REVOKE_URL):
            self.revoked.append(parse_qs(req.content.decode())["token"][0])
            return httpx.Response(200)
        if u.startswith(admin.GMAIL + "/messages/send"):
            self.sent.append(json.loads(req.content)["raw"])
            return httpx.Response(200, json={"id": "m-1"})
        if u.startswith(admin.GMAIL + "/messages/m-1"):
            return httpx.Response(200, json={"id": "m-1", "snippet": "hello", "labelIds": ["UNREAD"], "payload": {
                "headers": [{"name": "From", "value": "a@b.c"}, {"name": "Subject", "value": "Hi"}]}})
        if u.startswith(admin.GMAIL + "/messages"):
            assert req.headers["authorization"] in ("Bearer at-1", "Bearer at-2")
            return httpx.Response(200, json={"messages": [{"id": "m-1"}]})
        return httpx.Response(404)


def test_google_oauth_pkce_mail_and_disconnect(env, monkeypatch):
    g = FakeGoogle()
    monkeypatch.setattr(admin, "GOOGLE_TRANSPORT", httpx.MockTransport(g.handler))
    c = TestClient(app)
    assert c.post("/api/admin/google/start", headers=H).status_code == 400  # no client yet
    c.put("/api/admin/secrets/GOOGLE_OAUTH_CLIENT_ID", json={"value": "cid.apps.googleusercontent.com"}, headers=H)
    c.put("/api/admin/secrets/GOOGLE_OAUTH_CLIENT_SECRET", json={"value": "cs-test"}, headers=H)
    url = c.post("/api/admin/google/start", headers=H).json()["auth_url"]
    q = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
    assert q["code_challenge_method"] == "S256" and q["access_type"] == "offline" and "gmail.send" in q["scope"]
    assert q["redirect_uri"] == "https://agos.example/api/oauth/google/callback"
    g.challenge = q["code_challenge"]
    bad = c.get("/api/oauth/google/callback", params={"state": "forged", "code": "x"}, follow_redirects=False)
    assert "bad_state" in bad.headers["location"]
    ok = c.get("/api/oauth/google/callback", params={"state": q["state"], "code": "auth-code"}, follow_redirects=False)
    assert "google=connected" in ok.headers["location"]
    again = c.get("/api/oauth/google/callback", params={"state": q["state"], "code": "auth-code"}, follow_redirects=False)
    assert "bad_state" in again.headers["location"]  # state is single-use
    st = c.get("/api/admin/google", headers=H).json()
    assert st["connected"] and st["email"] == "agos.test@gmail.com" and "rt-SECRET" not in json.dumps(st)
    assert "rt-SECRET" not in c.get("/api/admin/secrets", headers=H).text
    inbox = c.get("/api/admin/mail/inbox", headers=H).json()["messages"]
    assert inbox[0]["subject"] == "Hi" and inbox[0]["unread"]
    admin._TOKEN.clear()  # forces a refresh with the stored refresh token
    sent = c.post("/api/admin/mail/test", headers=H).json()
    assert sent["to"] == "agos.test@gmail.com" and g.sent
    assert b"To: agos.test@gmail.com" in base64.urlsafe_b64decode(g.sent[0])
    out = c.post("/api/admin/google/disconnect", headers=H).json()
    assert out["revoked_at_google"] and g.revoked == ["rt-SECRET"] and vault.read("GOOGLE_REFRESH_TOKEN", "owner", "test") is None
    assert c.post("/api/admin/mail/test", headers=H).status_code == 409


def test_health_does_not_leak(env):
    vault.put("GITHUB_TOKEN", "ghp_LEAKCHECK")
    c = TestClient(app)
    assert c.get("/health").json() == {"status": "ok"}  # public: the minimum, nothing about the vault
    h = c.get("/api/admin/health", headers=H).json()
    assert h["vault"]["enabled"] and h["admin"] and "ghp_LEAKCHECK" not in json.dumps(h)


# ------------------------------------------------------------------ public /health vs owner diagnostics (audit B-2/B-3)
def test_public_health_exposes_only_status_even_with_live_state(env, monkeypatch):
    """Everything the old public /health showed is present in the process (run ids waiting to resume, a provider
    error with a host name, a search error, vault entries, the ledger): none of it is in the public answer."""
    from app import main, resumer, tools
    monkeypatch.setitem(tools.STATS, "tavily_last_error", "HTTPStatusError: 432 quota for key tvly-LEAK at api.tavily")
    monkeypatch.setattr(resumer, "status", lambda: {"enabled": True, "resumed": ["run_LEAKRUNID1"],
                                                    "waiting": ["run_LEAKRUNID2"]})
    monkeypatch.setattr(main, "llm_holds", lambda: {"https://provider.LEAKHOST/v1": {"kind": "quota", "until": 1}})
    vault.put("GITHUB_TOKEN", "ghp_LEAKCHECK")
    c = TestClient(app)
    r = c.get("/health")
    assert r.status_code == 200 and r.json() == {"status": "ok"}
    for leak in ("LEAK", "run_", "tavily", "vault", "effects", "uptime", "runs_live", "monitor", "admin", "build"):
        assert leak not in r.text
    d = c.get("/api/admin/health", headers=H).json()  # the owner still sees all of it
    assert d["auto_resume"]["waiting"] == ["run_LEAKRUNID2"] and "LEAKHOST" in json.dumps(d["model_holds"])
    assert d["search"]["tavily_last_error"].startswith("HTTPStatusError") and "ghp_LEAKCHECK" not in json.dumps(d)


def test_health_details_requires_the_owner(env, monkeypatch):
    c = TestClient(app)
    assert c.get("/api/admin/health").status_code == 401
    assert c.get("/api/admin/health", headers={"x-admin-code": "wrong-code-0123456789"}).status_code == 401
    for _ in range(admin.FAIL_MAX):
        c.get("/api/admin/health", headers={"x-admin-code": "wrong-code-0123456789"})
    assert c.get("/api/admin/health", headers=H).status_code == 429  # same lockout as every admin route
    admin._FAILS.clear()
    assert c.get("/api/admin/health", headers=H).status_code == 200


def test_health_details_reports_the_build_commit(env, monkeypatch):
    c = TestClient(app)
    monkeypatch.delenv("AGOS_BUILD_COMMIT", raising=False)
    assert c.get("/api/admin/health", headers=H).json()["build"]["commit"] == "unknown"
    monkeypatch.setenv("AGOS_BUILD_COMMIT", "69c7a8240c66dfd97b88c1a632eb6f2d939f824d")
    assert c.get("/api/admin/health", headers=H).json()["build"]["commit"] == "69c7a8240c66dfd97b88c1a632eb6f2d939f824d"
    monkeypatch.setenv("AGOS_BUILD_COMMIT", "<script>x</script>")
    assert c.get("/api/admin/health", headers=H).json()["build"]["commit"] == "unknown"  # never echoed unchecked
    assert "build" not in c.get("/health").json()


def test_every_ui_reads_diagnostics_from_the_owner_route():
    """The three UIs (classic app.js, shell.js, the built v4 bundle) read details from /api/admin/health and use
    the public /health only as a liveness fallback: a UI left on /health would silently show nothing."""
    import glob
    root = os.path.join(os.path.dirname(__file__), "..", "web")
    bundles = glob.glob(os.path.join(root, "v4", "assets", "index-*.js"))
    assert len(bundles) == 1, bundles
    for p in [os.path.join(root, "app.js"), os.path.join(root, "shell.js"), bundles[0]]:
        assert "/api/admin/health" in open(p, encoding="utf-8").read(), p
