"""tools.fetch_raw falls back to the Chromium worker only when the plain reader could not read the page, never for
internal addresses or robots.txt, and a CAPTCHA/login wall reported by the worker is surfaced, not solved."""
import asyncio
import os
import sys

import pytest

from app import tools
from app.research import browser

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "browser_worker"))
import safety  # noqa: E402
from gateway_helper import admitted  # noqa: E402

SECRET = "test-secret-not-real"
SHELL = b"<html><head><script src='/app.js'></script></head><body><div id='root'></div></body></html>"
RENDERED = ("<html><head><title>Coffee</title></head><body><h1>Cold brew coffee 250 ml</h1>"
            "<p>Price 9.50 SAR, in stock. " + "Product details and ingredients. " * 12 + "</p></body></html>")

@pytest.fixture(autouse=True)
def _net_admitted():
    """F3 (#579): these unit tests call network leaves (fetch_raw, search providers, research sources) directly; the
    leaves refuse outside a registry-admitted read builtin, so the test runs as that builtin (tests/gateway_helper.py).
    The refusal itself is tested in tests/test_outbound_refusals.py."""
    with admitted('fetch_url'):
        yield



def run(c):
    return asyncio.run(c)


def raw(status=200, body=SHELL, ctype="text/html; charset=utf-8", ok=True, error=None):
    return {"ok": ok, "error": error, "status": status if ok else None, "url": "", "ctype": ctype, "charset": "utf-8",
            "body": body, "truncated": False, "headers": {}}


@pytest.fixture
def worker(monkeypatch):
    pages = {"https://shop.example/p": {"html": RENDERED, "text": "Cold brew coffee 250 ml Price 9.50 SAR"},
             "https://gate.example/p": {"gate": "captcha"}}
    monkeypatch.setenv("BROWSER_WORKER_URL", "http://browser:8000")
    monkeypatch.setenv("BROWSER_WORKER_SECRET", SECRET)
    monkeypatch.setattr(tools, "_resolve_public", lambda h: "93.184.216.34")
    real = browser.BrowserClient
    monkeypatch.setattr(browser, "BrowserClient", lambda: real(transport=browser.mock_worker(pages, SECRET)))
    calls = []

    def plain(answer):
        async def f(url, timeout=20.0):
            calls.append(url)
            return {**answer, "url": url}
        monkeypatch.setattr(tools, "fetch_raw_httpx", f)
    return plain


def test_js_shell_is_rendered_and_labelled(worker):
    worker(raw())
    out = run(tools.fetch_raw("https://shop.example/p"))
    assert out["via"] == "browser" and out["browser"]["reason"] == "js_shell" and b"9.50 SAR" in out["body"]
    rd = run(tools.read_url("https://shop.example/p", main_text=False))
    assert rd["method"].startswith("chromium+") and "9.50" in rd["text"] and not rd.get("failure")
    assert any(n.startswith("browser:js_shell:ok") for n in rd["notes"])


@pytest.mark.parametrize("answer,reason", [(raw(403, b"denied"), "http_403"), (raw(429, b"slow"), "http_429"),
                                           (raw(ok=False, error="خطأ: ReadTimeout"), "timeout"),
                                           (raw(ok=False, error="خطأ: ConnectError"), "network_error")])
def test_blocked_or_failed_reads_use_the_browser(worker, answer, reason):
    worker(answer)
    out = run(tools.fetch_raw("https://shop.example/p"))
    assert out["via"] == "browser" and out["browser"]["reason"] == reason


def test_readable_page_does_not_use_the_browser(worker):
    worker(raw(body=RENDERED.encode()))
    out = run(tools.fetch_raw("https://shop.example/p"))
    assert "via" not in out and "browser" not in out


@pytest.mark.parametrize("err", ["خطأ: لا يُسمح بالوصول إلى العناوين الداخلية.", "خطأ: رابط غير صالح."])
def test_unsafe_or_invalid_urls_never_reach_the_browser(worker, err):
    worker(raw(ok=False, error=err))
    out = run(tools.fetch_raw("http://10.0.0.1/"))
    assert "browser" not in out and not out["ok"]


def test_robots_txt_never_uses_the_browser(worker):
    worker(raw(403, b"no"))
    assert "browser" not in run(tools.fetch_raw("https://shop.example/robots.txt"))


def test_captcha_is_handed_to_the_owner_not_solved(worker):
    worker(raw(ok=False, error="خطأ: ConnectError"))
    rd = run(tools.read_url("https://gate.example/p", main_text=False))
    assert rd["failure"] == "access_wall" and rd["wall"] == "challenge" and not rd["text"]


def test_not_configured_keeps_plain_answer(worker, monkeypatch):
    monkeypatch.delenv("BROWSER_WORKER_URL")
    worker(raw())
    out = run(tools.fetch_raw("https://shop.example/p"))
    assert "browser" not in out and out["body"] == SHELL


# ------------------------------------------------------------------ worker-side rules (browser_worker/safety.py)
def test_worker_blocks_private_and_non_http_targets(monkeypatch):
    for u in ("http://127.0.0.1/", "http://169.254.169.254/latest", "http://192.168.0.135:8443/", "file:///etc/passwd",
              "http://[::1]/", "http://user:pw@example.com/", "ftp://example.com/"):
        assert not safety.url_is_allowed(u), u


def test_worker_signature_rejects_forged_and_replayed():
    body, ts = b'{"url":"https://a.example"}', 1_700_000_000
    sig = browser.sign(SECRET, body, ts)  # the client signs exactly as the worker verifies
    assert safety.verify_signature(SECRET, body, ts, sig, now=ts + 5)
    assert not safety.verify_signature(SECRET, body, ts, sig, now=ts + 500)
    assert not safety.verify_signature("other", body, ts, sig, now=ts)
    assert not safety.verify_signature(SECRET, body + b" ", ts, sig, now=ts)
    assert not safety.verify_signature("", body, ts, browser.sign("", body, ts), now=ts)  # unset secret never passes


def test_worker_gate_detection():
    u = "https://shop.example/p"
    assert safety.detect_gate(u, "<div class='g-recaptcha'></div>", "Verify you are human", False) == "captcha"
    assert safety.detect_gate("https://shop.example/login", "<form></form>", "Sign in", True) == "login"
    assert safety.detect_gate(u, "<form></form>", "Enter the verification code we sent", True) == "mfa"
    assert safety.detect_gate(u, RENDERED, "Cold brew coffee 250 ml Price 9.50 SAR " * 30, False) is None


def test_worker_soft_block_pages_are_not_content():
    assert safety.soft_block("نعتذر", "نعتذر! حدث خطأ أثناء محاولتنا لمعالجة طلبك.")  # amazon.sa error page
    assert safety.soft_block("Access Denied", "You don't have permission to access this server. Reference #18.x")
    assert not safety.soft_block("Coffee", "Cold brew coffee 250 ml Price 9.50 SAR " * 100)


def test_site_that_refuses_the_browser_is_reported_blocked(monkeypatch):
    async def plain(url, timeout=20.0):
        return {**raw(ok=False, error="خطأ: ReadTimeout"), "url": url}

    async def render(self, req):
        return browser.BrowserResult(False, req.url, failure="blocked_by_site")
    monkeypatch.setenv("BROWSER_WORKER_URL", "http://browser:8000")
    monkeypatch.setenv("BROWSER_WORKER_SECRET", SECRET)
    monkeypatch.setattr(tools, "fetch_raw_httpx", plain)
    monkeypatch.setattr(browser.BrowserClient, "render", render)
    rd = run(tools.read_url("https://edge.example/p", main_text=False))
    assert rd["failure"] == "blocked" and any("blocked_by_site" in n for n in rd["notes"])


def test_shell_the_browser_could_not_open_is_blocked_not_empty(monkeypatch):
    async def plain(url, timeout=20.0):
        return {**raw(), "url": url}

    async def render(self, req):
        return browser.BrowserResult(False, req.url, failure="blocked_by_site")
    monkeypatch.setenv("BROWSER_WORKER_URL", "http://browser:8000")
    monkeypatch.setenv("BROWSER_WORKER_SECRET", SECRET)
    monkeypatch.setattr(tools, "fetch_raw_httpx", plain)
    monkeypatch.setattr(browser.BrowserClient, "render", render)
    assert run(tools.read_url("https://edge.example/p", main_text=False))["failure"] == "blocked"
