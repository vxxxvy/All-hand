"""End-to-end scenario for authorized browser sessions, shared by the local-Playwright test and the docker test.

`T` describes the environment: the worker URL/secret, how the worker reaches the test site (`site`), how the test
reads the site's request log (`log()` / `reset()`), an internal URL that must stay unreachable (`internal`) and a
function returning the worker's log output (`worker_logs()`)."""
from __future__ import annotations

import asyncio
import json
import os
import time
from dataclasses import dataclass
from typing import Callable

import httpx
from fastapi.testclient import TestClient

from app import admin, approvals, browser_sessions as bs, tools
from app.research import browser

import bs_testsite as site_mod

CODE = "test-admin-code-0123456789"
H = {"x-admin-code": CODE}


@dataclass
class T:
    worker_url: str
    secret: str
    site: str  # e.g. "http://{host}:8080" as the worker sees it
    log: Callable[[], list]
    reset: Callable[[], None]
    internal: str  # an internal base URL (must never be reached)
    worker_logs: Callable[[], str]

    def url(self, host: str, path: str) -> str:
        return self.site.format(host=host) + path


def setup_app(monkeypatch, tmp_path, t: T) -> TestClient:
    (tmp_path / "v").mkdir(exist_ok=True)
    monkeypatch.setenv("AGOS_VAULT_PATH", str(tmp_path / "v" / "vault.json"))
    monkeypatch.delenv("AGOS_REQUESTS_PATH", raising=False)
    monkeypatch.delenv("AGOS_BROWSER_SESSIONS_DIR", raising=False)
    monkeypatch.setenv("AGOS_BYOK_KEK", "k" * 48)
    monkeypatch.setenv("AGOS_ADMIN_CODE", CODE)
    monkeypatch.setenv("BROWSER_WORKER_URL", t.worker_url)
    monkeypatch.setenv("BROWSER_WORKER_SECRET", t.secret)
    real = tools._resolve_public
    # the fake sites live under the reserved .test TLD; every other name keeps the real public-address rule
    monkeypatch.setattr(tools, "_resolve_public", lambda h: "93.184.216.34" if (h or "").endswith(".test") else real(h))
    monkeypatch.setattr(bs, "WORKER_TRANSPORT", None)
    bs.LOGINS.clear()
    admin._FAILS.clear()
    from app.main import app
    return TestClient(app)


def run(c):
    return asyncio.run(c)


async def worker_call(t: T, path: str, payload: dict) -> dict:
    body = json.dumps(payload).encode()
    ts = int(time.time())
    async with httpx.AsyncClient(timeout=60) as c:
        r = await c.post(t.worker_url + path, content=body, headers={
            "content-type": "application/json", "x-agos-ts": str(ts), "x-agos-signature": browser.sign(t.secret, body, ts)})
    return r.json()


def wait_frame_url(c: TestClient, lid: str, part: str, timeout: float = 20) -> str:
    end, last = time.time() + timeout, ""
    while time.time() < end:
        r = c.get(f"/api/admin/browser-sessions/login/{lid}/frame", headers=H)
        assert r.status_code == 200, r.text
        assert r.content[:2] == b"\xff\xd8"  # a real JPEG frame
        last = r.headers.get("x-page-url", "")
        if part in last:
            return last
        time.sleep(0.4)
    raise AssertionError(f"page never reached {part}: {last}")


def owner_logs_in(c: TestClient, t: T) -> dict:
    """The owner's part: start, look at the page, click the fields, type, submit, then save and authorize."""
    r = c.post("/api/admin/browser-sessions/login", json={"start_url": t.url("shop.test", "/login"), "label": "Shop",
                                                          "allowed_domains": ["shop.test"], "ttl_days": 3}, headers=H)
    assert r.status_code == 200, r.text
    lid = r.json()["login_id"]
    wait_frame_url(c, lid, "/login")
    inp = lambda ev: c.post(f"/api/admin/browser-sessions/login/{lid}/input", json={"events": ev}, headers=H)  # noqa: E731
    assert inp([{"t": "click", "x": 250, "y": 115}, {"t": "text", "text": site_mod.USER},
                {"t": "click", "x": 250, "y": 165}, {"t": "text", "text": site_mod.PASSWORD},
                {"t": "key", "key": "Enter"}]).json() == {"done": 5, "failed": 0}
    wait_frame_url(c, lid, "/account")
    r = c.post(f"/api/admin/browser-sessions/login/{lid}/save", headers=H)
    assert r.status_code == 200, r.text
    for secret in (site_mod.SESSION_COOKIE, site_mod.SSO_COOKIE, site_mod.PASSWORD):
        assert secret not in r.text
    return r.json()["session"]


def full_scenario(monkeypatch, tmp_path, t: T, caplog) -> dict:  # noqa: C901 - one story, step by step
    import logging
    caplog.set_level(logging.DEBUG)
    c = setup_app(monkeypatch, tmp_path, t)
    t.reset()
    checks: dict[str, bool] = {}

    # 1. the owner logs in himself; the password reaches only the site
    s = owner_logs_in(c, t)
    sid = s["id"]
    posts = [e for e in t.log() if e["method"] == "POST" and e["path"] == "/login"]
    assert len(posts) == 1 and posts[0]["host"] == "shop.test"
    assert any(e["host"] == "sso.test" for e in t.log())  # the SSO hop happened (and set its own cookie)
    assert s["cookies"] == 1 and s["allowed_domains"] == ["shop.test"]
    st = bs._open(bs._blob_path(sid), b"agos-bs:" + sid.encode())
    assert [ck["value"] for ck in st["cookies"]] == [site_mod.SESSION_COOKIE]  # SSO cookie not kept
    checks["owner_login_saved_encrypted"] = True

    # 2. no cookie or password in any API answer, file or log
    lst = c.get("/api/admin/browser-sessions", headers=H).text
    files = b"".join(p.read_bytes() for p in (tmp_path / "v").rglob("*") if p.is_file())
    for secret in (site_mod.SESSION_COOKIE, site_mod.SSO_COOKIE, site_mod.PASSWORD, site_mod.USER):
        assert secret not in lst
        assert secret.encode() not in files
    wl = t.worker_logs()
    for secret in (site_mod.PASSWORD, site_mod.USER, site_mod.SESSION_COOKIE):
        assert secret not in wl, f"{secret} in worker logs"
        assert secret not in caplog.text
    checks["no_cookie_or_keystroke_exposure"] = True

    # 3. a read-only use attaches the session to its own domain only
    t.reset()
    res = run(bs._render_with_session(sid, t.url("shop.test", "/account"), run_id="run-e2e"))
    assert res.ok, res.failure
    assert "Welcome agos-owner-77" in res.text and site_mod.SESSION_COOKIE not in res.text
    time.sleep(0.5)
    log = t.log()
    acc = [e for e in log if e["host"] == "shop.test" and e["path"] == "/account"]
    assert acc and f"sid={site_mod.SESSION_COOKIE}" in acc[0]["cookie"]
    third = [e for e in log if e["host"] in ("cdn.test", "tracker.test")]
    assert third, "third-party requests were expected"
    assert all(e["cookie"] == "" and e["referer"] == "" and e["origin"] == "" for e in third), third
    assert not [e for e in log if e["method"] == "POST"], "a write (POST) left the session context"
    # third-party redirects are followed hop by hop by the worker: another third party gets no Referer/Origin,
    # an internal address is never requested, and a hop back into the session's domain is refused (no cookie)
    t.reset()
    res = run(bs._render_with_session(sid, t.url("shop.test", "/tp-bounce"), run_id="run-e2e"))
    assert res.ok, res.failure
    time.sleep(0.5)
    log = t.log()
    tp = [e for e in log if e["host"] in ("cdn.test", "tracker.test")]
    assert {e["path"] for e in tp} >= {"/bounce-ok", "/bounce-internal", "/bounce-home", "/final"}, tp
    assert all(e["cookie"] == "" and e["referer"] == "" and e["origin"] == "" for e in tp), tp
    assert not [e for e in log if e["path"] in ("/secret-bounce", "/bounced")], log
    checks["session_used_read_only_same_domain"] = True

    # 4. cross-domain redirect: dropped, and the other site never sees the cookie
    t.reset()
    res = run(bs._render_with_session(sid, t.url("shop.test", "/go-evil")))
    assert not res.ok and res.failure == "session_cross_domain_redirect" and not res.text, res
    time.sleep(0.3)
    assert all(site_mod.SESSION_COOKIE not in e["cookie"] for e in t.log() if e["host"] != "shop.test")
    checks["cross_domain_redirect_dropped"] = True

    # 5. another domain is refused by the app and by the worker itself (even with a forged-but-signed request)
    assert run(bs._render_with_session(sid, t.url("evil.test", "/landing"))).failure == "session_domain_mismatch"
    forged = run(worker_call(t, "/render", {"url": t.url("evil.test", "/landing"), "action": "render", "wait_s": 5,
                                            "use_authorized_session": True,
                                            "session": {"id": sid, "allowed_domains": ["shop.test"],
                                                        "expires": time.time() + 600, "storage_state": st}}))
    assert forged["failure"] == "session_domain_mismatch"
    checks["cross_domain_refused"] = True

    # 6. forms/purchases: an auto-submitting POST form is blocked
    t.reset()
    run(bs._render_with_session(sid, t.url("shop.test", "/buy-form")))
    time.sleep(0.3)
    assert not [e for e in t.log() if e["method"] == "POST"]
    checks["form_submission_blocked"] = True

    # 7. SSRF still holds: internal redirect, internal sub-requests, internal start URLs
    t.reset()
    res = run(bs._render_with_session(sid, t.url("shop.test", "/internal-redirect")))
    # review 2026-12-29: the address-pinning proxy now refuses the internal hop itself (403 -> network_error), before
    # the worker's own after-the-fact check (unsafe_redirect) would see it; either way nothing internal is returned
    assert not res.ok and res.failure in ("unsafe_redirect", "network_error") and "INTERNAL-ONLY" not in res.text
    assert not any(e["path"] == "/secret" for e in t.log())
    # (a main-frame redirect hop is not seen by Playwright's route(); the hop's page is discarded, see the doc)
    checks["note_internal_redirect_hop_not_requested"] = not any(e["path"] == "/secret" for e in t.log())
    t.reset()
    res = run(bs._render_with_session(sid, t.url("shop.test", "/ssrf-sub")))
    time.sleep(0.3)
    assert not [e for e in t.log() if e["path"] in ("/ping", "/ping2")], t.log()
    for bad in (t.internal + "/", "http://169.254.169.254/latest/meta-data/", "http://127.0.0.1:8000/health"):
        r = c.post("/api/admin/browser-sessions/login", json={"start_url": bad}, headers=H)
        assert r.status_code == 400, bad
        assert run(worker_call(t, "/login/start", {"login_id": "lg_ssrftest01", "start_url": bad}))["failure"] in (
            "unsafe_address", "invalid_url")
    checks["ssrf_protections_hold"] = True

    # 8. expired: the worker refuses an expired session too
    exp = run(worker_call(t, "/render", {"url": t.url("shop.test", "/account"), "action": "render", "wait_s": 5,
                                         "use_authorized_session": True,
                                         "session": {"id": sid, "allowed_domains": ["shop.test"],
                                                     "expires": time.time() - 5, "storage_state": st}}))
    assert exp["failure"] == "session_expired"
    checks["expired_refused_by_worker"] = True

    # 9. revoke kills a live use immediately
    async def slow_then_revoke():
        task = asyncio.ensure_future(bs._render_with_session(sid, t.url("shop.test", "/slow")))
        for _ in range(100):
            await asyncio.sleep(0.1)
            if any(e["path"] == "/slow" for e in t.log()):
                break
        t0 = time.monotonic()
        rv = await bs.revoke(sid, "admin:test")
        res = await task
        return rv, res, time.monotonic() - t0
    t.reset()
    rv, res, took = run(slow_then_revoke())
    assert rv["closed_contexts"] == 1 and rv["blob_deleted"] and rv["worker_notified"], rv
    assert not res.ok and res.failure == "session_revoked" and not res.text, res
    assert took < 4, took  # the page needed 6 s; revoke ended it at once
    assert not os.path.exists(bs._blob_path(sid))
    assert run(bs._render_with_session(sid, t.url("shop.test", "/account"))).failure == "session_revoked"
    again = run(worker_call(t, "/render", {"url": t.url("shop.test", "/account"), "action": "render", "wait_s": 5,
                                           "use_authorized_session": True,
                                           "session": {"id": sid, "allowed_domains": ["shop.test"],
                                                       "expires": time.time() + 600, "storage_state": st}}))
    assert again["failure"] == "session_revoked"  # the worker refuses the id even with a replayed state
    checks["revoke_kills_live_use"] = True

    # 10. expired session at the app level (a second login) is refused and its blob deleted
    s2 = owner_logs_in(c, t)
    d = bs._load()
    d["sessions"][s2["id"]]["expires"] = int(time.time()) - 1
    bs._save(d)
    assert run(bs._render_with_session(s2["id"], t.url("shop.test", "/account"))).failure == "session_expired"
    assert not os.path.exists(bs._blob_path(s2["id"]))
    checks["expired_refused_by_app"] = True

    # 11. approval tier through AGOS Requests with the real worker
    s3 = owner_logs_in(c, t)
    tok = approvals.RUN_ID.set("run-approval")
    try:
        assert "سُجّل الطلب" in run(tools.read_with_session(t.url("shop.test", "/account")))
        rq = approvals.listing("pending")[0]
        r = c.post(f"/api/admin/requests/{rq['id']}/approve", headers=H)
        assert r.status_code == 200 and r.json()["request"]["status"] == "done", r.text
        assert "Welcome agos-owner-77" in run(tools.read_with_session(t.url("shop.test", "/account")))
    finally:
        approvals.RUN_ID.reset(tok)
    c.delete(f"/api/admin/browser-sessions/{s3['id']}", headers=H)
    checks["approval_tier_end_to_end"] = True

    wl = t.worker_logs()
    for secret in (site_mod.PASSWORD, site_mod.USER, site_mod.SESSION_COOKIE, site_mod.SSO_COOKIE):
        assert secret not in wl and secret not in caplog.text
    return checks
