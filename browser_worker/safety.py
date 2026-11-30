"""Pure safety rules of the browser worker (no Playwright import, so CI tests them directly)."""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import os
import socket
import time
from urllib.parse import urlparse

# ------------------------------------------------------------------ address safety (same rule as app/tools.py)
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_BLOCKED_V6 = (ipaddress.ip_network("2002::/16"), ipaddress.ip_network("2001::/32"), ipaddress.ip_network("64:ff9b:1::/48"))
_host_cache: dict[str, tuple[float, bool]] = {}
# Test-only escape hatch for the local end-to-end test (docker network with fake sites). It accepts ONLY names under
# the reserved ".test" TLD (RFC 6761), which can never be real public sites, so it cannot open a path to db, gateway,
# metadata or LAN addresses even if it were set by mistake; /health reports it. Never set in production.
TEST_ALLOW_HOSTS = frozenset(h.strip().lower() for h in os.environ.get("BROWSER_TEST_ALLOW_HOSTS", "").split(",")
                             if h.strip().lower().endswith(".test") and h.strip().count(".") >= 1)


def ip_is_public(ip) -> bool:
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped:
            return ip_is_public(ip.ipv4_mapped)
        if ip in _NAT64:
            return ip_is_public(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
        if any(ip in n for n in _BLOCKED_V6):
            return False
    return not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast
                or ip.is_unspecified or not ip.is_global)


def host_is_public(host: str | None) -> bool:
    """True only if EVERY address of the host is public. Cached for 60 s."""
    if not host:
        return False
    host = host.strip("[]").lower()
    if host in TEST_ALLOW_HOSTS:
        return True
    now = time.monotonic()
    hit = _host_cache.get(host)
    if hit and now - hit[0] < 60:
        return hit[1]
    try:
        ipaddress.ip_address(host)
        infos = [(None, None, None, None, (host, 0))]
    except ValueError:
        try:
            infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
        except (socket.gaierror, UnicodeError, ValueError):
            _host_cache[host] = (now, False)
            return False
    ok = bool(infos)
    for info in infos:
        try:
            if not ip_is_public(ipaddress.ip_address(str(info[4][0]).split("%")[0])):
                ok = False
                break
        except ValueError:
            ok = False
            break
    _host_cache[host] = (now, ok)
    return ok


def url_is_allowed(url: str) -> bool:
    p = urlparse(url or "")
    if p.scheme in ("data", "blob", "about"):
        return True  # in-page resources with no network destination
    if p.scheme not in ("http", "https", "ws", "wss") or p.username or p.password:
        return False
    return host_is_public(p.hostname)


# ------------------------------------------------------------------ signature (same as app/research/browser.py)
def sign(secret: str, body: bytes, ts: int) -> str:
    return hmac.new(secret.encode(), str(ts).encode() + b"." + body, hashlib.sha256).hexdigest()


def verify_signature(secret: str, body: bytes, ts: int, sig: str, now: float | None = None, skew: int = 120) -> bool:
    if not secret or abs((now or time.time()) - ts) > skew:
        return False
    return hmac.compare_digest(sign(secret, body, ts), sig or "")


# ------------------------------------------------------------------ human-gate detection (never solved here)
CAPTCHA_MARKERS = ("g-recaptcha", "recaptcha/api", "hcaptcha.com", "h-captcha", "cf-challenge", "challenges.cloudflare.com",
                   "cf-turnstile", "px-captcha", "_px3", "captcha-delivery.com", "geo.captcha-delivery",
                   "/errors/validatecaptcha", "Enter the characters you see below", "أدخل الأحرف التي تراها",
                   "Verify you are human", "تحقق من أنك إنسان", "Are you a robot", "I'm not a robot",
                   "Checking your browser", "Just a moment...", "Access to this page has been denied",
                   "Pardon Our Interruption", "Request unsuccessful. Incapsula")
MFA_MARKERS = ("one-time code", "verification code", "رمز التحقق", "two-step verification", "التحقق بخطوتين",
               "authenticator app", "approve the sign-in", "number matching")
LOGIN_URL_HINTS = ("/login", "/signin", "/sign-in", "/ap/signin", "/account/login", "/auth", "accounts.google.com")


def detect_gate(url: str, html: str, text: str, has_password: bool) -> str | None:
    low_html = html[:400_000]
    if any(m.lower() in low_html.lower() for m in CAPTCHA_MARKERS):
        # a real product/article page can mention "captcha" in a script; require a thin page or a challenge title
        if len(text.strip()) < 2500 or any(t in low_html for t in ("Just a moment", "cf-challenge", "px-captcha",
                                                                   "validateCaptcha", "captcha-delivery")):
            return "captcha"
    low_text = text.lower()
    if has_password and any(m in low_text for m in MFA_MARKERS):
        return "mfa"
    if has_password and (any(h in url.lower() for h in LOGIN_URL_HINTS) or len(text.strip()) < 3000):
        return "login"
    return None



# A 200 page that is really the site's "sorry, something went wrong / you were blocked" page: not content.
SOFT_BLOCK_TITLES = ("نعتذر", "Sorry! Something went wrong!", "Access Denied", "Attention Required!", "403 Forbidden",
                     "Robot Check", "Service Unavailable")
SOFT_BLOCK_TEXT = ("حدث خطأ أثناء محاولتنا لمعالجة طلبك", "Sorry! Something went wrong", "You don't have permission to access",
                   "Request blocked", "has been blocked", "Reference #")


def soft_block(title: str, text: str) -> bool:
    t, body = (title or "").strip(), (text or "")[:4000]
    if len((text or "").strip()) > 3000:
        return False
    return t in SOFT_BLOCK_TITLES or any(m in body for m in SOFT_BLOCK_TEXT)
