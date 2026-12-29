"""Authorized browser sessions, worker side.

Two things live here:

1. Owner-driven live login (`/login/*`). The app (owner-authenticated) asks the worker to open a fresh, isolated
   browser context on a start URL. The owner sees periodic JPEG frames of that page and his clicks and keystrokes
   are relayed to it. He types his password into the real site himself and solves any CAPTCHA or 2FA himself; this
   code never fills a form, never reads a field value and never logs an input event (only a count). When he clicks
   "save and authorize", `storage_state()` is captured, filtered to the allowed registrable domains, returned to the
   app over the private network (the app encrypts it at once) and the context is closed.

2. Session-bound renders. `/render` with `use_authorized_session` + `session` opens a context from the stored
   state for one read-only render (see worker._render): GET/HEAD only, the main frame may never leave the allowed
   domains (a cross-domain redirect drops the page), cross-site sub-requests lose Referer/Origin, and the browser's
   own cookie scoping keeps the session cookies off every other domain. Every live context is registered under its
   session id, so `/sessions/revoke` closes them immediately and refuses any later use of that id.

Every endpoint is HMAC-signed exactly like `/render` (ts + body); ids are in the signed body, never in the path.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import time
from urllib.parse import urlparse

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from playwright.async_api import Error as PWError

import domains
from safety import host_is_public, url_is_allowed, verify_signature

router = APIRouter()
log = logging.getLogger("agos.browser.sessions")
MAX_LOGINS = int(os.environ.get("BROWSER_MAX_LOGINS", "2"))
LOGIN_IDLE_S = int(os.environ.get("BROWSER_LOGIN_IDLE_S", "600"))
LOGIN_MAX_S = int(os.environ.get("BROWSER_LOGIN_MAX_S", "1800"))
VIEW = {"width": 1280, "height": 800}
MAX_EVENTS, MAX_TEXT, MAX_SCROLL = 60, 512, 3000
KEY_RE = re.compile(r"^(?:(?:Control|Shift|Alt|Meta)\+){0,3}[A-Za-z0-9]{1,12}$")
ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
READ_METHODS = ("GET", "HEAD")

LOGINS: dict[str, dict] = {}
ACTIVE: dict[str, set] = {}
REVOKED: dict[str, float] = {}
STATS = {"logins_started": 0, "logins_saved": 0, "logins_closed": 0, "session_renders": 0, "revoked_contexts": 0,
         "blocked_writes": 0, "blocked_cross_domain": 0}
_reaper: dict = {"task": None}


def health() -> dict:
    return {"live_logins": len(LOGINS), "live_session_contexts": sum(len(v) for v in ACTIVE.values()),
            "revoked_ids": len(REVOKED), "stats": dict(STATS)}


# ------------------------------------------------------------------ request plumbing
async def _signed(request: Request):
    import worker  # the running app module (uvicorn loads "worker:app")
    body = await request.body()
    try:
        ts = int(request.headers.get("x-agos-ts", "0"))
    except ValueError:
        ts = 0
    if not verify_signature(worker.SECRET, body, ts, request.headers.get("x-agos-signature", "")):
        return None, JSONResponse({"ok": False, "failure": "bad_signature"}, status_code=401)
    try:
        d = json.loads(body)
    except ValueError:
        return None, JSONResponse({"ok": False, "failure": "bad_json"}, status_code=400)
    return (d if isinstance(d, dict) else {}), None


def _err(failure: str, code: int = 200) -> JSONResponse:
    return JSONResponse({"ok": False, "failure": failure}, status_code=code)


def _login(d: dict):
    lid = str(d.get("login_id") or "")
    return LOGINS.get(lid) if ID_RE.match(lid) else None


def _page(L: dict):
    pages = [p for p in L["ctx"].pages if not p.is_closed()]
    return pages[-1] if pages else None  # the newest tab (a sign-in popup) is the one the owner sees


async def _close_login(lid: str) -> None:
    L = LOGINS.pop(lid, None)
    if L:
        STATS["logins_closed"] += 1
        try:
            await L["ctx"].close()
        except PWError:
            pass


async def _reap_loop() -> None:
    while LOGINS:
        await asyncio.sleep(15)
        now = time.monotonic()
        for lid, L in list(LOGINS.items()):
            if now - L["touched"] > LOGIN_IDLE_S or now - L["created"] > LOGIN_MAX_S or L.get("unsafe"):
                await _close_login(lid)
    _reaper["task"] = None


def _public_url(url: str) -> bool:
    p = urlparse(url or "")
    return p.scheme in ("http", "https") and bool(p.hostname) and not p.username and not p.password


# ------------------------------------------------------------------ live login
@router.post("/login/start")
async def login_start(request: Request):
    d, bad = await _signed(request)
    if bad:
        return bad
    import worker
    lid, url = str(d.get("login_id") or ""), str(d.get("start_url") or "")
    if not ID_RE.match(lid) or lid in LOGINS:
        return _err("bad_login_id")
    if not _public_url(url):
        return _err("invalid_url")
    if not await asyncio.to_thread(host_is_public, urlparse(url).hostname):
        return _err("unsafe_address")
    if len(LOGINS) >= MAX_LOGINS:
        return _err("too_many_logins")
    browser = await worker._ensure_browser()
    ctx = await browser.new_context(user_agent=worker.UA, locale=worker.LOCALE, timezone_id="Asia/Riyadh",
                                    viewport=VIEW, accept_downloads=False, service_workers="block",
                                    extra_http_headers={"Accept-Language": f"{worker.LOCALE},ar;q=0.9,en;q=0.8"},
                                    **worker.proxy_opts())
    L = {"ctx": ctx, "created": time.monotonic(), "touched": time.monotonic(), "unsafe": False}

    async def guard(route):
        if not await asyncio.to_thread(url_is_allowed, route.request.url):
            worker.STATE["stats"]["blocked_subrequests"] += 1
            return await route.abort("blockedbyclient")
        return await route.continue_()

    async def check_hop(url: str):
        # redirect hops bypass ctx.route: an internal hop ends the whole login (the owner sees why)
        if not await asyncio.to_thread(url_is_allowed, url):
            L["unsafe"] = True
            try:
                await ctx.close()
            except PWError:
                pass

    def on_request(r):
        if r.redirected_from is not None:
            asyncio.ensure_future(check_hop(r.url))

    await ctx.route("**/*", guard)
    ctx.on("request", on_request)
    LOGINS[lid] = L
    STATS["logins_started"] += 1
    if _reaper["task"] is None:
        _reaper["task"] = asyncio.ensure_future(_reap_loop())
    page = await ctx.new_page()
    page.on("dialog", lambda dl: asyncio.ensure_future(dl.dismiss()))
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=worker.NAV_TIMEOUT_MS)
    except PWError:
        pass  # the owner sees whatever loaded and can retry; the error text is not returned (it may echo input)
    log.info("login start id=%s host=%s", lid[:8], urlparse(url).hostname)
    return {"ok": not L["unsafe"], "login_id": lid, "failure": "unsafe_redirect" if L["unsafe"] else None}


@router.post("/login/frame")
async def login_frame(request: Request):
    d, bad = await _signed(request)
    if bad:
        return bad
    L = _login(d)
    if not L:
        return _err("login_not_found")
    if L.get("unsafe"):
        await _close_login(str(d.get("login_id")))
        return _err("unsafe_redirect")
    page = _page(L)
    if page is None:
        return _err("page_closed")
    shot = title = None
    for attempt in range(3):  # a frame requested mid-navigation can fail transiently ("context was destroyed")
        try:
            shot = await page.screenshot(type="jpeg", quality=55, full_page=False, timeout=8000)
            title = await page.title()
            break
        except PWError:
            if attempt == 2 or page.is_closed():
                return _err("frame_failed")
            try:
                await page.wait_for_load_state("domcontentloaded", timeout=3000)
            except PWError:
                await asyncio.sleep(0.3)
    p = urlparse(page.url)
    return {"ok": True, "jpeg_b64": base64.b64encode(shot).decode(), "title": title[:200],
            "url": f"{p.scheme}://{p.hostname or ''}{p.path or ''}"[:300],  # no query: it can carry tokens
            "width": VIEW["width"], "height": VIEW["height"], "tabs": len([x for x in L["ctx"].pages if not x.is_closed()])}


@router.post("/login/input")
async def login_input(request: Request):
    """Relays the owner's events. Never logged, never echoed back; a failed event is reported as a count only."""
    import worker
    d, bad = await _signed(request)
    if bad:
        return bad
    L = _login(d)
    if not L:
        return _err("login_not_found")
    page = _page(L)
    if page is None:
        return _err("page_closed")
    events = d.get("events") or []
    if not isinstance(events, list) or len(events) > MAX_EVENTS:
        return _err("bad_events")
    L["touched"] = time.monotonic()
    done = failed = 0
    for ev in events:
        if not isinstance(ev, dict):
            failed += 1
            continue
        t = ev.get("t")
        try:
            if t == "click":
                x = max(0, min(VIEW["width"] - 1, int(ev.get("x", 0))))
                y = max(0, min(VIEW["height"] - 1, int(ev.get("y", 0))))
                await page.mouse.click(x, y)
            elif t == "key":
                key = str(ev.get("key") or "")
                if not KEY_RE.match(key):
                    failed += 1
                    continue
                await page.keyboard.press(key)
            elif t == "text":
                text = str(ev.get("text") or "")
                if not text or len(text) > MAX_TEXT:
                    failed += 1
                    continue
                await page.keyboard.type(text)
            elif t == "scroll":
                await page.mouse.wheel(0, max(-MAX_SCROLL, min(MAX_SCROLL, int(ev.get("dy", 0)))))
            elif t == "goto":
                url = str(ev.get("url") or "")
                if not _public_url(url) or not await asyncio.to_thread(host_is_public, urlparse(url).hostname):
                    failed += 1
                    continue
                await page.goto(url, wait_until="domcontentloaded", timeout=worker.NAV_TIMEOUT_MS)
            elif t == "back":
                await page.go_back(timeout=worker.NAV_TIMEOUT_MS)
            else:
                failed += 1
                continue
            done += 1
        except (PWError, ValueError, TypeError):
            failed += 1  # the exception text can contain the typed key or text: it is dropped, not logged
        page = _page(L) or page
    return {"ok": True, "done": done, "failed": failed}


@router.post("/login/save")
async def login_save(request: Request):
    """Captures storage_state, keeps only the allowed domains, closes the context. The state goes to the app only."""
    d, bad = await _signed(request)
    if bad:
        return bad
    lid = str(d.get("login_id") or "")
    L = _login(d)
    if not L:
        return _err("login_not_found")
    try:
        allowed = domains.normalize_allowed(d.get("allowed_domains") or [])
    except ValueError:
        return _err("bad_domains")
    if L.get("unsafe"):
        await _close_login(lid)
        return _err("unsafe_redirect")
    try:
        state = await L["ctx"].storage_state()
    except PWError:
        await _close_login(lid)
        return _err("capture_failed")
    kept = domains.filter_storage_state(state, allowed)
    dropped = len(state.get("cookies") or []) - len(kept["cookies"])
    await _close_login(lid)
    STATS["logins_saved"] += 1
    log.info("login saved id=%s cookies=%d origins=%d dropped=%d", lid[:8], len(kept["cookies"]), len(kept["origins"]),
             dropped)
    return {"ok": True, "storage_state": kept, "cookies": len(kept["cookies"]), "origins": len(kept["origins"]),
            "dropped_cookies": dropped}


@router.post("/login/cancel")
async def login_cancel(request: Request):
    d, bad = await _signed(request)
    if bad:
        return bad
    lid = str(d.get("login_id") or "")
    existed = lid in LOGINS
    await _close_login(lid)
    return {"ok": True, "closed": existed}


# ------------------------------------------------------------------ revoke
async def revoke(session_id: str) -> int:
    REVOKED[session_id] = time.time()
    if len(REVOKED) > 5000:  # bounded memory; the app refuses revoked ids anyway (blob deleted)
        for k in sorted(REVOKED, key=REVOKED.get)[:1000]:
            REVOKED.pop(k, None)
    n = 0
    for ctx in list(ACTIVE.pop(session_id, set())):
        try:
            await ctx.close()
        except PWError:
            pass
        n += 1
    STATS["revoked_contexts"] += n
    return n


@router.post("/sessions/revoke")
async def sessions_revoke(request: Request):
    d, bad = await _signed(request)
    if bad:
        return bad
    sid = str(d.get("session_id") or "")
    if not ID_RE.match(sid):
        return _err("bad_session_id")
    n = await revoke(sid)
    log.info("session revoked id=%s closed_contexts=%d", sid[:8], n)
    return {"ok": True, "closed_contexts": n}


# ------------------------------------------------------------------ session-bound render helpers (used by worker)
def check_session(session, url: str, action: str) -> str | None:
    """Why this session may not be used for this URL, or None. Checked before any context is created."""
    if not isinstance(session, dict):
        return "session_missing"
    sid = str(session.get("id") or "")
    if not ID_RE.match(sid):
        return "session_missing"
    if sid in REVOKED:
        return "session_revoked"
    try:
        exp = float(session.get("expires") or 0)
    except (TypeError, ValueError):
        exp = 0
    if exp <= time.time():
        return "session_expired"
    try:
        allowed = domains.normalize_allowed(session.get("allowed_domains") or [])
    except ValueError:
        return "session_bad_domains"
    if not domains.url_allowed(url, allowed):
        return "session_domain_mismatch"
    if not isinstance(session.get("storage_state"), dict):
        return "session_missing"
    return None


def register(sid: str, ctx) -> None:
    ACTIVE.setdefault(sid, set()).add(ctx)


def unregister(sid: str, ctx) -> None:
    s = ACTIVE.get(sid)
    if s is not None:
        s.discard(ctx)
        if not s:
            ACTIVE.pop(sid, None)


def is_revoked(sid: str) -> bool:
    return sid in REVOKED
