"""Authorized browser sessions, app side, against a signed mock worker (no Playwright needed; CI runs these).

The real Chromium worker is exercised in tests/integration/test_browser_sessions_live.py (local Playwright) and
tests/integration/test_browser_sessions_docker.py (the real container)."""
import asyncio
import json
import os
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app import admin, approvals, browser_sessions as bs, tools, vault
from app.main import app
from app.research import browser
from app.research import domains

CODE = "test-admin-code-0123456789"
H = {"x-admin-code": CODE}
SECRET = "test-worker-secret-not-real"
COOKIE = "COOKIEVALUE-abc123"
SSO = "SSOCOOKIE-zzz999"
PASSWORD = "typed-Passw0rd-xyz"
ROOT = os.path.join(os.path.dirname(__file__), "..")


from gateway_helper import run_as  # noqa: E402


def run(c):
    return asyncio.run(c)


class MockWorker:
    """Signed like the real worker; remembers the input it got only as counts (as the real one does)."""

    def __init__(self):
        self.logins, self.revoked, self.renders, self.events = {}, [], [], 0
        self.slow = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        ts = int(request.headers.get("x-agos-ts", "0"))
        if not browser.verify_signature(SECRET, request.content, ts, request.headers.get("x-agos-signature", "")):
            return httpx.Response(401, json={"ok": False, "failure": "bad_signature"})
        d = json.loads(request.content)
        p = request.url.path
        if p == "/login/start":
            self.logins[d["login_id"]] = d["start_url"]
            return httpx.Response(200, json={"ok": True, "login_id": d["login_id"]})
        if p == "/login/frame":
            if d["login_id"] not in self.logins:
                return httpx.Response(200, json={"ok": False, "failure": "login_not_found"})
            return httpx.Response(200, json={"ok": True, "jpeg_b64": "/9j/4AAQ", "url": "https://shop.example/login",
                                             "title": "Sign in", "width": 1280, "height": 800, "tabs": 1})
        if p == "/login/input":
            self.events += len(d["events"])
            return httpx.Response(200, json={"ok": True, "done": len(d["events"]), "failed": 0})
        if p == "/login/save":
            self.logins.pop(d["login_id"], None)
            state = {"cookies": [{"name": "sid", "value": COOKIE, "domain": "shop.example", "path": "/"},
                                 {"name": "sid2", "value": COOKIE + "2", "domain": ".www.shop.example", "path": "/"},
                                 {"name": "sso", "value": SSO, "domain": "sso-provider.example", "path": "/"}],
                     "origins": [{"origin": "https://shop.example", "localStorage": [{"name": "t", "value": "ls-1"}]},
                                 {"origin": "https://sso-provider.example", "localStorage": []}]}
            return httpx.Response(200, json={"ok": True, "storage_state": state, "cookies": 3, "origins": 2})
        if p == "/login/cancel":
            self.logins.pop(d["login_id"], None)
            return httpx.Response(200, json={"ok": True})
        if p == "/sessions/revoke":
            self.revoked.append(d["session_id"])
            return httpx.Response(200, json={"ok": True, "closed_contexts": 1})
        if p == "/render":
            s = d.get("session") or {}
            self.renders.append({"url": d["url"], "session_id": s.get("id"),
                                 "cookie_domains": sorted({c["domain"] for c in s.get("storage_state", {}).get("cookies", [])})})
            if s.get("id") in self.revoked:
                return httpx.Response(200, json={"ok": False, "url": d["url"], "failure": "session_revoked"})
            has = any(c["value"] == COOKIE for c in s.get("storage_state", {}).get("cookies", []))
            final = d["url"].replace("/go-away", "") if "/go-away" not in d["url"] else "https://evil.example/landing"
            return httpx.Response(200, json={"ok": True, "url": final, "status": 200, "title": "Account",
                                             "text": ("Welcome owner, orders: #1001 " if has else "Sign in ") * 3,
                                             "html": "<html></html>", "read_at": "2026-11-30T00:00:00+00:00",
                                             "method": "chromium"})
        return httpx.Response(404)


@pytest.fixture
def env(tmp_path, monkeypatch):
    (tmp_path / "v").mkdir()
    monkeypatch.setenv("AGOS_VAULT_PATH", str(tmp_path / "v" / "vault.json"))
    monkeypatch.delenv("AGOS_REQUESTS_PATH", raising=False)
    monkeypatch.delenv("AGOS_BROWSER_SESSIONS_DIR", raising=False)
    monkeypatch.setenv("AGOS_BYOK_KEK", "k" * 48)
    monkeypatch.setenv("AGOS_ADMIN_CODE", CODE)
    monkeypatch.setenv("BROWSER_WORKER_URL", "http://browser:8000")
    monkeypatch.setenv("BROWSER_WORKER_SECRET", SECRET)
    monkeypatch.setattr(tools, "_resolve_public", lambda h: None if h in ("127.0.0.1", "internal.example", "10.0.0.5")
                        else "93.184.216.34")
    w = MockWorker()
    monkeypatch.setattr(bs, "WORKER_TRANSPORT", httpx.MockTransport(w))
    bs.LOGINS.clear()
    admin._FAILS.clear()
    return tmp_path, w


def _login_and_save(c, url="https://shop.example/login", **kw):
    r = c.post("/api/admin/browser-sessions/login", json={"start_url": url, "label": "متجري", **kw}, headers=H)
    assert r.status_code == 200, r.text
    lid = r.json()["login_id"]
    fr = c.get(f"/api/admin/browser-sessions/login/{lid}/frame", headers=H)
    assert fr.status_code == 200 and fr.headers["content-type"] == "image/jpeg" and fr.headers["cache-control"] == "no-store"
    ev = [{"t": "click", "x": 200, "y": 115}, {"t": "text", "text": "owner"}, {"t": "text", "text": PASSWORD},
          {"t": "key", "key": "Enter"}]
    assert c.post(f"/api/admin/browser-sessions/login/{lid}/input", json={"events": ev}, headers=H).json() == \
        {"done": 4, "failed": 0}
    r = c.post(f"/api/admin/browser-sessions/login/{lid}/save", headers=H)
    assert r.status_code == 200, r.text
    return r


# ------------------------------------------------------------------ domains (eTLD+1)
def test_registrable_domains():
    assert domains.registrable("www.amazon.sa") == "amazon.sa"
    assert domains.registrable("a.b.example.co.uk") == "example.co.uk"
    assert domains.registrable("x.github.io") == "x.github.io"  # PSL private section: each user is its own site
    for bad in ("com", "co.uk", "github.io", "localhost", "127.0.0.1", "::1", "", None):
        assert domains.registrable(bad) is None
    assert domains.normalize_allowed("shop.example, shop.example") == ["shop.example"]
    for bad in (["com"], ["www.shop.example"], ["github.io"], ["10.0.0.1"], [], ["a.example"] * 1 + ["b.example",
                "c.example", "d.example", "e.example", "f.example"]):
        with pytest.raises(ValueError):
            domains.normalize_allowed(bad)
    assert domains.url_allowed("https://m.shop.example/a", ["shop.example"])
    assert not domains.url_allowed("https://shop.example.evil.example/", ["shop.example"])
    assert not domains.url_allowed("https://evilshop.example/", ["shop.example"])
    assert not domains.url_allowed("https://user:pw@shop.example/", ["shop.example"])
    assert not domains.url_allowed("ftp://shop.example/", ["shop.example"])


def test_storage_state_filter_keeps_only_allowed_domains():
    st = {"cookies": [{"domain": ".shop.example", "value": "a"}, {"domain": "sso.example", "value": "b"},
                      {"domain": "shop.example.evil.example", "value": "c"}],
          "origins": [{"origin": "https://www.shop.example"}, {"origin": "https://sso.example"}]}
    out = domains.filter_storage_state(st, ["shop.example"])
    assert [c["value"] for c in out["cookies"]] == ["a"] and out["origins"] == [{"origin": "https://www.shop.example"}]


def test_app_and_worker_share_the_same_domain_rules():
    a = open(os.path.join(ROOT, "app", "research", "domains.py"), "rb").read()
    b = open(os.path.join(ROOT, "browser_worker", "domains.py"), "rb").read()
    assert a == b


# ------------------------------------------------------------------ login, save, encryption, no cookie exposure
def test_login_save_encrypts_and_never_exposes_cookies(env):
    tmp, w = env
    c = TestClient(app)
    r = _login_and_save(c)
    s = r.json()["session"]
    assert s["allowed_domains"] == ["shop.example"] and s["status"] == "active" and s["cookies"] == 2
    assert s["policy"] == "approval" and s["uses"] == 0 and s["expires"] - s["created"] == 7 * 86400
    lst = c.get("/api/admin/browser-sessions", headers=H)
    for resp in (r, lst):
        for secret in (COOKIE, SSO, "ls-1", PASSWORD):
            assert secret not in resp.text
    assert "storage_state" not in lst.text and "cookies\":[" not in lst.text
    d = tmp / "v" / "browser_sessions"
    files = [p for p in d.rglob("*") if p.is_file()]
    assert files and all(oct(os.stat(p).st_mode)[-3:] == "600" for p in files)
    for p in files:
        raw = p.read_bytes()
        assert COOKIE.encode() not in raw and SSO.encode() not in raw and PASSWORD.encode() not in raw
    st = bs._open(bs._blob_path(s["id"]), b"agos-bs:" + s["id"].encode())  # server-side decrypt works
    assert {x["domain"] for x in st["cookies"]} == {"shop.example", ".www.shop.example"}  # SSO cookie dropped
    assert [o["origin"] for o in st["origins"]] == ["https://shop.example"]
    assert w.events == 4  # relayed; the app kept nothing of them
    audit = json.dumps(bs.audit(100))
    assert PASSWORD not in audit and "owner" not in audit


def test_blob_is_bound_to_its_session_id_and_key(env, monkeypatch):
    c = TestClient(app)
    s1 = _login_and_save(c).json()["session"]
    s2 = _login_and_save(c).json()["session"]
    os.replace(bs._blob_path(s1["id"]), bs._blob_path(s2["id"]))  # swapped ciphertext
    with pytest.raises(bs.SessionError):
        bs._open(bs._blob_path(s2["id"]), b"agos-bs:" + s2["id"].encode())
    monkeypatch.setenv("AGOS_BYOK_KEK", "z" * 48)
    assert run(bs._render_with_session(s1["id"], "https://shop.example/a")).failure == "session_revoked"  # blob gone for s1


def test_keystrokes_are_not_logged(env, caplog):
    import logging
    caplog.set_level(logging.DEBUG)
    c = TestClient(app)
    _login_and_save(c)
    assert PASSWORD not in caplog.text and "owner" not in caplog.text


def test_admin_gate_on_every_route(env):
    c = TestClient(app)
    for m, p in (("get", "/api/admin/browser-sessions"), ("post", "/api/admin/browser-sessions/login"),
                 ("get", "/api/admin/browser-sessions/login/lg_xxxxxxxxxxxx/frame"),
                 ("post", "/api/admin/browser-sessions/login/lg_xxxxxxxxxxxx/input"),
                 ("post", "/api/admin/browser-sessions/login/lg_xxxxxxxxxxxx/save"),
                 ("delete", "/api/admin/browser-sessions/bs_xxxxxxxxxxxx")):
        kw = ({"json": {"start_url": "https://shop.example/login"}} if p.endswith("/login") else
              {"json": {"events": []}} if p.endswith("/input") else {})
        assert getattr(c, m)(p, headers={"x-admin-code": "wrong-code-wrong-code"}, **kw).status_code == 401
        admin._FAILS.clear()


def test_login_refuses_internal_and_bad_domains(env):
    c = TestClient(app)
    for url in ("http://127.0.0.1/login", "http://internal.example/", "http://10.0.0.5/", "file:///etc/passwd"):
        r = c.post("/api/admin/browser-sessions/login", json={"start_url": url}, headers=H)
        assert r.status_code == 400, url
    r = c.post("/api/admin/browser-sessions/login", json={"start_url": "https://shop.example/", "allowed_domains": ["com"]},
               headers=H)
    assert r.status_code == 400 and "النطاقات" in r.json()["detail"]
    assert env[1].logins == {}


def test_save_with_nothing_captured_for_allowed_domain_is_refused(env):
    c = TestClient(app)
    r = c.post("/api/admin/browser-sessions/login", json={"start_url": "https://shop.example/login",
                                                          "allowed_domains": ["other.example"]}, headers=H)
    lid = r.json()["login_id"]
    r = c.post(f"/api/admin/browser-sessions/login/{lid}/save", headers=H)
    assert r.status_code == 400 and not bs.listing()


def test_cancel_login(env):
    c = TestClient(app)
    lid = c.post("/api/admin/browser-sessions/login", json={"start_url": "https://shop.example/login"}, headers=H).json()["login_id"]
    assert c.post(f"/api/admin/browser-sessions/login/{lid}/cancel", headers=H).json()["ok"]
    assert c.get(f"/api/admin/browser-sessions/login/{lid}/frame", headers=H).status_code == 404
    assert not env[1].logins


# ------------------------------------------------------------------ use: domain binding, expiry, revoke, audit
def test_use_is_domain_bound_and_audited(env):
    tmp, w = env
    c = TestClient(app)
    sid = _login_and_save(c).json()["session"]["id"]
    res = run(bs._render_with_session(sid, "https://www.shop.example/orders?token=abc", run_id="r1"))
    assert res.ok and "Welcome owner" in res.text
    assert w.renders[-1]["cookie_domains"] == [".www.shop.example", "shop.example"]  # only the session's domain
    for url in ("https://evil.example/", "https://shop.example.evil.example/", "http://127.0.0.1/"):
        assert run(bs._render_with_session(sid, url)).failure == "session_domain_mismatch"
    assert len(w.renders) == 1  # refused before the worker
    res = run(bs._render_with_session(sid, "https://shop.example/go-away"))  # the worker ended on another domain
    assert not res.ok and res.failure == "session_cross_domain_redirect" and not res.text
    m = bs.describe(sid)
    assert m["uses"] == 2 and m["refused"] == 3 and m["last_used"]
    acts = [a["action"] for a in bs.audit(50)]
    assert acts.count("used") == 2 and acts.count("refused") == 3
    assert all("token=abc" not in json.dumps(a) for a in bs.audit(50))  # queries (tokens) never audited


def test_expired_session_is_refused_and_its_blob_deleted(env):
    c = TestClient(app)
    sid = _login_and_save(c).json()["session"]["id"]
    d = bs._load()
    d["sessions"][sid]["expires"] = int(time.time()) - 1
    bs._save(d)
    assert run(bs._render_with_session(sid, "https://shop.example/a")).failure == "session_expired"
    assert not os.path.exists(bs._blob_path(sid)) and bs.describe(sid)["status"] == "expired"
    assert not env[1].renders


def test_revoke_deletes_blob_and_closes_live_contexts(env):
    tmp, w = env
    c = TestClient(app)
    sid = _login_and_save(c).json()["session"]["id"]
    assert os.path.exists(bs._blob_path(sid))
    r = c.delete(f"/api/admin/browser-sessions/{sid}", headers=H)
    assert r.status_code == 200 and r.json() == {"ok": True, "blob_deleted": True, "closed_contexts": 1,
                                                 "worker_notified": True}
    assert w.revoked == [sid] and not os.path.exists(bs._blob_path(sid))
    assert bs.describe(sid)["status"] == "revoked"
    assert run(bs._render_with_session(sid, "https://shop.example/a")).failure == "session_revoked"
    assert not w.renders


def test_revoke_works_even_when_worker_is_down(env, monkeypatch):
    c = TestClient(app)
    sid = _login_and_save(c).json()["session"]["id"]

    def down(req):
        raise httpx.ConnectError("down")
    monkeypatch.setattr(bs, "WORKER_TRANSPORT", httpx.MockTransport(down))
    r = c.delete(f"/api/admin/browser-sessions/{sid}", headers=H).json()
    assert r["blob_deleted"] and not r["worker_notified"] and not os.path.exists(bs._blob_path(sid))


def test_worker_contract_rejects_bad_signature(env, monkeypatch):
    monkeypatch.setenv("BROWSER_WORKER_SECRET", "wrong-secret")
    with pytest.raises(bs.SessionError):
        run_as("owner_browser_login", bs.start_login("https://shop.example/login", "x", [], 7, "admin"))


def test_session_never_attached_without_authorized_flag(env):
    cl = browser.BrowserClient(transport=bs.WORKER_TRANSPORT)
    r = run(cl.render(browser.BrowserRequest("https://shop.example/a"), session={"id": "bs_x"}))
    assert r.failure == "needs_human_approval" and not env[1].renders
    assert "storage_state" not in repr(browser.BrowserRequest("https://shop.example/a"))


# ------------------------------------------------------------------ agent tool + owner approval (approval tier)
def test_agent_read_requires_owner_approval_then_picks_up_once(env):
    tmp, w = env
    c = TestClient(app)
    sid = _login_and_save(c).json()["session"]["id"]
    assert tools.exec_allowed("read_with_session", False)
    tok = approvals.RUN_ID.set("run-1")
    try:
        out = run(tools.call_tool("read_with_session", {"url": "https://shop.example/orders"}, {"read_with_session"}))
        assert "بانتظار" in out or "سُجّل" in out
        assert not w.renders  # nothing read before approval
        again = run(tools.read_with_session("https://shop.example/orders"))
        assert "ما زال بانتظار" in again and len(approvals.listing("pending")) == 1
        out = run(tools.read_with_session("https://evil.example/"))
        assert "لا توجد جلسة" in out
        req = approvals.listing("pending")[0]
        assert req["kind"] == "browser.session_read" and req["payload"]["session_id"] == sid and req["run_id"] == "run-1"
        r = c.post(f"/api/admin/requests/{req['id']}/approve", headers=H)
        assert r.status_code == 200 and r.json()["request"]["status"] == "done"
        assert COOKIE not in r.text and "Welcome" not in r.text  # the owner sees metadata; the text goes to the run
        assert r.json()["request"]["result"]["chars"] > 0 and len(w.renders) == 1
        raw = b"".join(p.read_bytes() for p in (tmp / "v").rglob("*") if p.is_file())
        assert b"Welcome owner" not in raw  # the read text is stored encrypted until pickup
        got = run(tools.read_with_session("https://shop.example/orders"))
        assert "Welcome owner" in got
        assert "Welcome owner" not in run(tools.read_with_session("https://shop.example/orders"))  # one time
    finally:
        approvals.RUN_ID.reset(tok)
    other = approvals.RUN_ID.set("run-2")
    try:
        assert bs.pickup("run-2", "https://shop.example/orders") is None
    finally:
        approvals.RUN_ID.reset(other)


def test_revoked_session_cannot_be_used_by_a_pending_approval(env):
    tmp, w = env
    c = TestClient(app)
    sid = _login_and_save(c).json()["session"]["id"]
    tok = approvals.RUN_ID.set("run-9")
    try:
        run(tools.read_with_session("https://shop.example/orders"))
    finally:
        approvals.RUN_ID.reset(tok)
    req = approvals.listing("pending")[0]
    c.delete(f"/api/admin/browser-sessions/{sid}", headers=H)
    r = c.post(f"/api/admin/requests/{req['id']}/approve", headers=H)
    assert r.status_code == 409 and approvals.listing()[0]["status"] == "failed" and not w.renders


def test_tool_hidden_without_active_session(env):
    assert not tools.exec_allowed("read_with_session", False)


def test_no_session_files_request_for_unknown_domain(env):
    with pytest.raises(approvals.ApprovalError):
        approvals.create("browser.session_read", "x", {"session_id": "bs_doesnotexist", "url": "https://a.example/"})


def test_test_hatch_accepts_only_dot_test_names(monkeypatch):
    import importlib
    import sys
    sys.path.insert(0, os.path.join(ROOT, "browser_worker"))

    import safety
    monkeypatch.setenv("BROWSER_TEST_ALLOW_HOSTS", "shop.test,localhost,db,gateway,169.254.169.254,10.0.0.1,app")
    try:
        importlib.reload(safety)
        assert safety.TEST_ALLOW_HOSTS == frozenset({"shop.test"})
        assert not safety.host_is_public("localhost") and not safety.host_is_public("169.254.169.254")
    finally:
        monkeypatch.delenv("BROWSER_TEST_ALLOW_HOSTS")
        importlib.reload(safety)
