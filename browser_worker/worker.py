"""AGOS Browser Worker: a real Chromium (Playwright) behind the signed contract in app/research/browser.py.

Runs as its own container on the private network of the agos stack (no host port). The app sends
`POST /render` with a JSON BrowserRequest, signed with HMAC-SHA256 (`x-agos-ts`, `x-agos-signature`).

What it does:
- Opens public http(s) pages in a fresh, isolated browser context per request (no cookies carried over).
- Waits for JavaScript-rendered content, scrolls to trigger lazy loading, returns the rendered HTML, the visible
  text, the final URL, the HTTP status, the page title and the reading time (UTC). `screenshot_text` also returns
  a JPEG screenshot as evidence.
- Every request the page makes (sub-resources, redirects, XHR) is checked against the same public-address rule as
  the app: private, loopback, link-local, metadata and reserved addresses are aborted, so a page cannot make the
  worker reach the server's LAN or other services.

What it never does (enforced here, whatever the caller asks):
- No CAPTCHA solving, no MFA bypass, no login or paywall circumvention. A challenge, CAPTCHA or login wall is
  detected and returned as `needs_human` (captcha | login | mfa) for the owner to handle.
- No form filling, no clicks on consent/login/purchase controls (read-only actions only in this version).
- Logged-in pages only through an authorized session the owner created by logging in himself (sessions.py,
  docs/research/BROWSER_SESSIONS.md): read-only (GET/HEAD), bound to its registrable domains, revocable at once.
- No secrets in logs: only host, status, timing and failure class are logged.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import time
from datetime import datetime, timezone
from urllib.parse import urljoin, urlparse

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from playwright.async_api import Error as PWError
from playwright.async_api import TimeoutError as PWTimeout
from playwright.async_api import async_playwright

SECRET = os.environ.get("BROWSER_WORKER_SECRET", "")
MAX_CONCURRENCY = int(os.environ.get("BROWSER_MAX_CONCURRENCY", "2"))
MAX_WAIT_S = 30
NAV_TIMEOUT_MS = int(os.environ.get("BROWSER_NAV_TIMEOUT_MS", "35000"))
MAX_HTML = 3_000_000
MAX_TEXT = 500_000
ACTIONS = ("render", "screenshot_text")
UA = os.environ.get("BROWSER_UA", "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
                                  "Chrome/160.0.0.0 Safari/537.36")
LOCALE = os.environ.get("BROWSER_LOCALE", "ar-SA")
# "chromium" = Chromium's own (new) headless mode, the same browser a person runs; no stealth patches are applied.
CHANNEL = os.environ.get("BROWSER_CHANNEL", "chromium")
LAUNCH_ARGS = ["--disable-dev-shm-usage", "--disable-extensions", "--disable-background-networking", "--disable-sync",
               "--no-first-run", "--disable-features=Translate,MediaRouter",
               # WebRTC must not open UDP around the proxy (pinproxy.py is the only route out)
               "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
               "--webrtc-ip-handling-policy=disable_non_proxied_udp"]

log = logging.getLogger("agos.browser")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
app = FastAPI(title="AGOS Browser Worker", docs_url=None, redoc_url=None, openapi_url=None)
STATE: dict = {"pw": None, "browser": None, "sem": None, "started": time.time(),
               "stats": {"requests": 0, "ok": 0, "failed": 0, "needs_human": 0, "blocked_subrequests": 0}}

from safety import TEST_ALLOW_HOSTS, detect_gate, host_is_public, soft_block, url_is_allowed, verify_signature  # noqa: E402
import domains  # noqa: E402
import pinproxy  # noqa: E402
import sessions  # noqa: E402


def proxy_opts() -> dict:
    """Chromium never resolves a name itself: every connection goes through pinproxy (review 2026-12-29, rebinding)."""
    return pinproxy.launch_options(STATE["proxy"])


async def _launch():
    return await STATE["pw"].chromium.launch(channel=CHANNEL or None, headless=True, args=LAUNCH_ARGS, **proxy_opts())

app.include_router(sessions.router)
if TEST_ALLOW_HOSTS:
    log.warning("TEST MODE: BROWSER_TEST_ALLOW_HOSTS=%s (only *.test names; never set this in production)",
                ",".join(sorted(TEST_ALLOW_HOSTS)))

# ------------------------------------------------------------------ lifecycle
@app.on_event("startup")
async def _startup():
    STATE["sem"] = asyncio.Semaphore(MAX_CONCURRENCY)
    STATE["proxy"] = await pinproxy.start()
    STATE["pw"] = await async_playwright().start()
    STATE["browser"] = await _launch()
    log.info("browser ready: chromium %s, concurrency %s", STATE["browser"].version, MAX_CONCURRENCY)


@app.on_event("shutdown")
async def _shutdown():
    try:
        await STATE["browser"].close()
        await STATE["pw"].stop()
    except Exception:  # noqa: BLE001
        pass


async def _ensure_browser():
    b = STATE.get("browser")
    if b is None or not b.is_connected():
        log.warning("browser disconnected; relaunching")
        STATE["browser"] = await _launch()
    return STATE["browser"]


@app.get("/health")
async def health():
    b = STATE.get("browser")
    return {"status": "ok" if b is not None and b.is_connected() else "degraded",
            "chromium": b.version if b is not None else None, "uptime_s": round(time.time() - STATE["started"]),
            "concurrency": MAX_CONCURRENCY, "actions": list(ACTIONS), "stats": STATE["stats"],
            "sessions": sessions.health(), "test_allow_hosts": sorted(TEST_ALLOW_HOSTS),
            "address_pinning_proxy": dict(pinproxy.STATS)}


def _fail(url: str, failure: str, status: int | None = None, needs_human: str | None = None, notes=None, **extra):
    STATE["stats"]["failed"] += 1
    if needs_human:
        STATE["stats"]["needs_human"] += 1
    return {"ok": False, "url": url, "status": status, "html": "", "text": "", "failure": failure,
            "needs_human": needs_human, "notes": notes or [], **extra}


@app.post("/render")
async def render(request: Request):
    body = await request.body()
    try:
        ts = int(request.headers.get("x-agos-ts", "0"))
    except ValueError:
        ts = 0
    if not verify_signature(SECRET, body, ts, request.headers.get("x-agos-signature", "")):
        return JSONResponse({"ok": False, "failure": "bad_signature"}, status_code=401)
    try:
        req = json.loads(body)
    except ValueError:
        return JSONResponse({"ok": False, "failure": "bad_json"}, status_code=400)
    STATE["stats"]["requests"] += 1
    url = str(req.get("url") or "")
    action = req.get("action") or "render"
    wait_s = float(req.get("wait_s") or 10)
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname or p.username or p.password:
        return _fail(url, "invalid_url")
    if action not in ACTIONS:
        return _fail(url, "action_not_allowed")
    if not 0 < wait_s <= MAX_WAIT_S:
        return _fail(url, "bad_wait")
    session = None
    if req.get("use_authorized_session"):
        # only a session the owner created by logging in himself, sent by the app for this exact domain
        session = req.get("session")
        why = sessions.check_session(session, url, action)
        if why:
            return _fail(url, why, needs_human="login" if why in ("session_missing", "session_expired") else None)
    if not await asyncio.to_thread(host_is_public, p.hostname):
        return _fail(url, "unsafe_address")
    async with STATE["sem"]:
        t0 = time.monotonic()
        res = await _render(url, action, wait_s, session)
        res["elapsed_s"] = round(time.monotonic() - t0, 2)
    log.info("render host=%s ok=%s status=%s failure=%s human=%s session=%s %.1fs", p.hostname, res.get("ok"),
             res.get("status"), res.get("failure"), res.get("needs_human"), "yes" if session else "no", res["elapsed_s"])
    return res


# headers never forwarded to a third party from a session page (cookies there are filtered out anyway)
THIRD_PARTY_DROP = frozenset({"referer", "origin", "cookie", "host", "content-length"})
THIRD_PARTY_MAX_HOPS = 5


async def _render(url: str, action: str, wait_s: float, session: dict | None = None) -> dict:
    browser = await _ensure_browser()
    sid = str(session["id"]) if session else ""
    allowed = domains.normalize_allowed(session["allowed_domains"]) if session else []
    extra = {}
    if session:  # the owner's session, re-filtered here so nothing for another domain can be loaded into the context
        extra["storage_state"] = domains.filter_storage_state(session.get("storage_state"), allowed)
    ctx = await browser.new_context(user_agent=UA, locale=LOCALE, timezone_id="Asia/Riyadh",
                                    viewport={"width": 1366, "height": 900}, java_script_enabled=True,
                                    accept_downloads=False, service_workers="block",
                                    extra_http_headers={"Accept-Language": f"{LOCALE},ar;q=0.9,en;q=0.8"},
                                    **proxy_opts(), **extra)
    if session:
        sessions.register(sid, ctx)  # revoke closes it immediately
        sessions.STATS["session_renders"] += 1
    blocked = {"n": 0}
    flags = {"cross_domain": False, "writes": 0}
    want_images = action == "screenshot_text"

    async def guard(route):
        r = route.request
        if not await asyncio.to_thread(url_is_allowed, r.url):
            blocked["n"] += 1
            STATE["stats"]["blocked_subrequests"] += 1
            return await route.abort("blockedbyclient")
        if session:
            if r.method.upper() not in sessions.READ_METHODS:  # read-only: no form posts, purchases or posting
                flags["writes"] += 1
                sessions.STATS["blocked_writes"] += 1
                return await route.abort("blockedbyclient")
            same = domains.url_allowed(r.url, allowed)
            if not same and r.is_navigation_request() and r.frame.parent_frame is None:
                flags["cross_domain"] = True  # the logged-in tab never leaves the session's domains
                sessions.STATS["blocked_cross_domain"] += 1
                return await route.abort("blockedbyclient")
            if not same:  # third-party sub-request: no session cookie, no Referer/Origin pointing at the private page
                if not want_images and r.resource_type in ("image", "media", "font"):
                    return await route.abort()
                return await _third_party(route)
        if not want_images and r.resource_type in ("image", "media", "font"):
            return await route.abort()
        return await route.continue_()

    async def _third_party(route):
        # route.continue_(headers=...) cannot remove Referer/Origin reliably: depending on the Chromium build, an
        # emptied or omitted header is re-added after interception (seen with Playwright 1.65). So the request is
        # re-issued by Playwright's own HTTP client with an explicit header set and the response handed to the page.
        # max_redirects=0: a 3xx goes back to the page, so the next hop passes through this guard (SSRF + domain).
        # Redirects are followed here, hop by hop, because Chromium follows a fulfilled 3xx without calling the
        # route handler again: each hop must be a public address and must not lead back into the session's
        # domains (route.fetch would attach the session cookies regardless of SameSite).
        r = route.request
        hdrs = {k: v for k, v in (await r.all_headers()).items()
                if k.lower() not in THIRD_PARTY_DROP and not k.startswith(":")}
        target = r.url
        try:
            for _hop in range(THIRD_PARTY_MAX_HOPS + 1):
                resp = await route.fetch(url=target, headers=hdrs, max_redirects=0, timeout=15_000)
                loc = resp.headers.get("location") if 300 <= resp.status < 400 else None
                if not loc:
                    return await route.fulfill(response=resp)
                target = urljoin(target, loc)
                if domains.url_allowed(target, allowed) or not await asyncio.to_thread(url_is_allowed, target):
                    blocked["n"] += 1
                    STATE["stats"]["blocked_subrequests"] += 1
                    return await route.abort("blockedbyclient")
        except Exception:  # noqa: BLE001 - a failed third-party asset must not fail the page
            return await route.abort()
        return await route.abort()  # too many hops

    await ctx.route("**/*", guard)
    page = await ctx.new_page()
    page.on("dialog", lambda d: asyncio.ensure_future(d.dismiss()))
    page.on("popup", lambda pg: asyncio.ensure_future(pg.close()))
    # ctx.route does not see redirect hops (Playwright calls it for the first URL only), so every redirect target
    # is collected here and re-checked; a page reached through an internal address is discarded, not returned.
    redirects: list[str] = []
    nav_hops: list[str] = []

    def on_request(r):
        if r.redirected_from is not None:
            redirects.append(r.url)
            if r.is_navigation_request() and r.frame.parent_frame is None:
                nav_hops.append(r.url)
    page.on("request", on_request)
    notes: list[str] = []
    status = None
    try:
        try:
            resp = await page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
            status = resp.status if resp else None
        except PWTimeout:
            notes.append("domcontentloaded_timeout")
            if not (await page.content()).strip():
                return _fail(url, "timeout", notes=notes)
        # let scripts render: network idle (bounded), then scroll to trigger lazy content
        try:
            await page.wait_for_load_state("networkidle", timeout=int(wait_s * 1000))
        except PWTimeout:
            notes.append("networkidle_not_reached")
        for _ in range(3):
            try:
                await page.mouse.wheel(0, 1400)
                await page.wait_for_timeout(500)
            except PWError:
                break
        try:
            await page.wait_for_load_state("networkidle", timeout=3000)
        except PWTimeout:
            pass
        html = await page.content()
        try:
            text = await page.inner_text("body", timeout=5000)
        except PWError:
            text = ""
        try:
            has_password = await page.locator("input[type=password]:visible").count() > 0
        except PWError:
            has_password = False
        final_url = page.url
        for hop in redirects + [final_url]:
            if not await asyncio.to_thread(url_is_allowed, hop):
                STATE["stats"]["blocked_subrequests"] += 1
                return _fail(url, "unsafe_redirect", notes=notes + ["redirect to a non-public address"])
        if session:
            if sessions.is_revoked(sid):
                return _fail(url, "session_revoked")
            if flags["cross_domain"] or any(not domains.url_allowed(h, allowed) for h in nav_hops + [final_url]):
                sessions.STATS["blocked_cross_domain"] += 1
                return _fail(url, "session_cross_domain_redirect", notes=notes + ["page left the session's domains"])
            if flags["writes"]:
                notes.append(f"blocked_writes:{flags['writes']}")
        title = await page.title()
        gate = detect_gate(final_url, html, text, has_password)
        read_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        if gate and session and gate == "login":
            return _fail(final_url, "session_logged_out", status=status, needs_human="login", notes=notes, title=title,
                         read_at=read_at)
        if gate:
            shot = await _shot(page) if action == "screenshot_text" else None
            return _fail(final_url, f"{gate}_required", status=status, needs_human=gate, notes=notes,
                         title=title, read_at=read_at, screenshot_jpeg_b64=shot)
        if soft_block(title, text):
            return _fail(final_url, "blocked_by_site", status=status, notes=notes + ["site error/block page"],
                         title=title, read_at=read_at)
        if status and status >= 400:
            return _fail(final_url, f"http_{status}", status=status, notes=notes, title=title, read_at=read_at,
                         text=text[:4000])
        if len(text.strip()) < 40:
            return _fail(final_url, "empty_render", status=status, notes=notes, title=title, read_at=read_at)
        if session and sessions.is_revoked(sid):
            return _fail(url, "session_revoked")
        STATE["stats"]["ok"] += 1
        out = {"ok": True, "url": final_url, "status": status or 200, "html": html[:MAX_HTML], "text": text[:MAX_TEXT],
               "failure": None, "needs_human": None, "title": title, "read_at": read_at, "notes": notes,
               "blocked_subrequests": blocked["n"], "method": "chromium"}
        if action == "screenshot_text":
            out["screenshot_jpeg_b64"] = await _shot(page)
        return out
    except PWError as e:
        if session and sessions.is_revoked(sid):
            return _fail(url, "session_revoked")  # revoke closed this context mid-render
        if session and flags["cross_domain"]:
            return _fail(url, "session_cross_domain_redirect", notes=notes + ["page left the session's domains"])
        msg = str(e).split("\n")[0][:200]
        kind = "timeout" if "Timeout" in msg else ("network_error" if "net::" in msg else "browser_error")
        if "ERR_HTTP2_PROTOCOL_ERROR" in msg or "ERR_CONNECTION_RESET" in msg:
            kind = "blocked_by_site"  # the site's edge refuses automated clients; reported, not worked around
        return _fail(url, kind, status=status, notes=notes + [msg])
    finally:
        if session:
            sessions.unregister(sid, ctx)
        try:
            await ctx.close()
        except PWError:
            pass


async def _shot(page) -> str | None:
    try:
        return base64.b64encode(await page.screenshot(type="jpeg", quality=60, full_page=False)).decode()
    except PWError:
        return None
