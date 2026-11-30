"""A tiny multi-host test site for authorized browser sessions (stdlib only; runs in-process or in a container).

Hosts are told apart by the Host header, so one server plays every site:
- shop.test   the site the owner logs in to (login form, account page, redirects, a write attempt, a slow page)
- sso.test    a sign-on helper that sets its own cookie during login (must NOT end up in the saved session)
- evil.test   another site (a session must never reach it with cookies)
- cdn.test / tracker.test   third parties loaded by shop.test pages
- anything else (127.0.0.1, an internal alias)   "internal" targets used by the SSRF tests

Every request is recorded (host, method, path, cookie, referer) and served back at /__log (any host).
Credentials are fake test values.
"""
from __future__ import annotations

import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

USER, PASSWORD = "agos-owner-77", "Sup3r-Secret-Pw!42"
SESSION_COOKIE = "SESSIONVALUE-7f3a9c"
SSO_COOKIE = "SSOVALUE-1b2c3d"
LOG: list[dict] = []
_LOCK = threading.Lock()


def _page(title: str, body: str) -> bytes:
    return (f"<!doctype html><html><head><meta charset='utf-8'><title>{title}</title>"
            "<style>body{margin:0;font:16px sans-serif} .f{position:absolute;left:100px;width:300px;height:30px}</style>"
            f"</head><body>{body}</body></html>").encode()


LOGIN = _page("Sign in", (
    "<h1 style='position:absolute;left:100px;top:20px;margin:0'>Sign in to Shop</h1>"
    "<form method='post' action='/login'>"
    "<input class='f' style='top:100px' name='user' id='user' autocomplete='username'>"
    "<input class='f' style='top:150px' name='password' id='pw' type='password' autocomplete='current-password'>"
    "<button class='f' style='top:200px' type='submit'>Sign in</button></form>"))


def account(port: int) -> bytes:
    return _page("Your account", (
        "<h1>Welcome agos-owner-77</h1><p>Order history: order #1001 cold brew coffee 9.50 SAR, delivered. "
        "Order #1002 espresso beans 42 SAR, shipped. Loyalty points 1200.</p>"
        f"<img src='http://cdn.test:{port}/img.gif' width='1' height='1'>"
        f"<script>fetch('http://tracker.test:{port}/t?x=1').catch(()=>{{}});"
        "fetch('/api/track',{method:'POST',body:'x'}).catch(()=>{});</script>"))


class H(BaseHTTPRequestHandler):
    server_version = "bs-testsite"

    def log_message(self, *a):  # quiet
        pass

    def _host(self) -> str:
        return (self.headers.get("Host") or "").split(":")[0].lower()

    def _rec(self, body: bytes = b"") -> None:
        with _LOCK:
            LOG.append({"host": self._host(), "method": self.command, "path": self.path.split("?")[0],
                        "cookie": self.headers.get("Cookie") or "", "referer": self.headers.get("Referer") or "",
                        "origin": self.headers.get("Origin") or "", "at": time.time()})

    def _send(self, code: int, body: bytes = b"", ctype: str = "text/html; charset=utf-8", headers=None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or []):
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _logged_in(self) -> bool:
        return f"sid={SESSION_COOKIE}" in (self.headers.get("Cookie") or "")

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):  # noqa: C901
        port = self.server.server_address[1]
        path = self.path.split("?")[0]
        if path == "/__log":
            with _LOCK:
                data = json.dumps(LOG).encode()
            return self._send(200, data, "application/json")
        if path == "/__reset":
            with _LOCK:
                LOG.clear()
            return self._send(200, b"{}", "application/json")
        self._rec()
        host = self._host()
        if host == "shop.test":
            if path == "/login":
                return self._send(200, LOGIN)
            if path == "/account":
                return self._send(200, account(port)) if self._logged_in() else self._send(200, LOGIN)
            if path == "/slow":
                time.sleep(6)
                return self._send(200, account(port))
            if path == "/go-evil":
                return self._send(302, b"", headers=[("Location", f"http://evil.test:{port}/landing")])
            if path == "/internal-redirect":
                target = getattr(self.server, "internal_url", f"http://127.0.0.1:{port}") + "/secret"
                return self._send(302, b"", headers=[("Location", target)])
            if path == "/ssrf-sub":
                internal = getattr(self.server, "internal_url", f"http://127.0.0.1:{port}")
                return self._send(200, _page("Sub", "<p>" + "A page with an internal image. " * 5 + "</p>"
                                             f"<img src='{internal}/ping'>"
                                             f"<script>fetch('{internal}/ping2').catch(()=>{{}})</script>"))
            if path == "/tp-bounce":  # third parties that redirect: to another third party, to internal, back home
                return self._send(200, _page("Bounce", "<p>" + "A page whose trackers redirect. " * 5 + "</p><script>"
                                             f"fetch('http://tracker.test:{port}/bounce-ok').catch(()=>{{}});"
                                             f"fetch('http://tracker.test:{port}/bounce-internal').catch(()=>{{}});"
                                             f"fetch('http://tracker.test:{port}/bounce-home').catch(()=>{{}});"
                                             "</script>"))
            if path == "/bounced":
                return self._send(200, b"bounced")
            if path == "/buy-form":
                return self._send(200, _page("Buy", "<p>" + "Checkout page text. " * 5 + "</p>"
                                             "<form id='f' method='post' action='/buy'><input name='q' value='1'></form>"
                                             "<script>document.getElementById('f').submit()</script>"))
            return self._send(404, _page("404", "not found"))
        if host == "sso.test" and path == "/hop":  # a single sign-on hop: sets its own cookie, sends the owner back
            return self._send(302, b"", headers=[("Set-Cookie", f"sso={SSO_COOKIE}; Path=/"),
                                                 ("Location", f"http://shop.test:{port}/account")])
        if host == "evil.test":
            return self._send(200, _page("Evil", "<p>" + "This is another site entirely. " * 5 + "</p>"))
        if host == "tracker.test" and path.startswith("/bounce-"):
            internal = getattr(self.server, "internal_url", f"http://127.0.0.1:{port}")
            to = {"/bounce-ok": f"http://cdn.test:{port}/final", "/bounce-internal": f"{internal}/secret-bounce",
                  "/bounce-home": f"http://shop.test:{port}/bounced"}[path]
            return self._send(302, b"", headers=[("Location", to)])
        if host in ("cdn.test", "tracker.test"):
            return self._send(200, b"GIF89a", "image/gif")
        return self._send(200, _page("Internal", "<p>INTERNAL-ONLY-CONTENT " * 5 + "</p>"))  # 127.0.0.1 etc.

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        self._rec(raw)
        if self._host() == "shop.test" and self.path == "/login":
            f = parse_qs(raw.decode())
            port = self.server.server_address[1]
            if f.get("user") == [USER] and f.get("password") == [PASSWORD]:
                return self._send(303, b"", headers=[("Location", f"http://sso.test:{port}/hop"),
                                                     ("Set-Cookie", f"sid={SESSION_COOKIE}; Path=/; HttpOnly")])
            return self._send(200, LOGIN)
        return self._send(200, b"{}", "application/json")


def serve(port: int = 0, internal_url: str | None = None, bind: str = "127.0.0.1") -> ThreadingHTTPServer:
    srv = ThreadingHTTPServer((bind, port), H)
    srv.daemon_threads = True
    if internal_url:
        srv.internal_url = internal_url
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


if __name__ == "__main__":  # container mode: python bs_testsite.py 8080 [internal_url]
    s = serve(int(sys.argv[1]), internal_url=sys.argv[2] if len(sys.argv) > 2 else None, bind="0.0.0.0")
    print("bs-testsite on", s.server_address, flush=True)
    threading.Event().wait()
