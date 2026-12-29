"""Independent review 2026-12-29 (high): the browser worker checked a host, then let Chromium resolve it again.

browser_worker/pinproxy.py now resolves every name once, checks every address, and connects to that same address.
These tests use a resolver that answers a public address first and 127.0.0.1 afterwards (the rebinding attack),
and a local HTTP server on 127.0.0.1 that must never be reached.
"""
from __future__ import annotations

import asyncio
import glob
import os
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.join(ROOT, "browser_worker"))
import pinproxy  # noqa: E402

PUBLIC = "93.184.215.14"


class _Secret(BaseHTTPRequestHandler):
    hits = 0

    def do_GET(self):  # noqa: N802
        type(self).hits += 1
        body = b"INTERNAL-SECRET"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


@pytest.fixture
def secret_server():
    _Secret.hits = 0
    srv = HTTPServer(("127.0.0.1", 0), _Secret)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield srv.server_address[1]
    srv.shutdown()


@pytest.fixture
def rebinding_dns(monkeypatch):
    """rebind.example answers PUBLIC on the first lookup and 127.0.0.1 on every later one."""
    calls = {"n": 0}
    real = socket.getaddrinfo

    def fake(host, port, *a, **k):
        if str(host).rstrip(".").lower() in ("rebind.example", "local.example", "mixed.example"):
            p = int(port or 0)
            if host.startswith("local"):
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", p))]
            if host.startswith("mixed"):
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC, p)),
                        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", p))]
            calls["n"] += 1
            ip = PUBLIC if calls["n"] == 1 else "127.0.0.1"
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, p))]
        return real(host, port, *a, **k)

    monkeypatch.setattr(socket, "getaddrinfo", fake)
    return calls


def test_private_and_mixed_answers_are_refused(rebinding_dns):
    assert pinproxy.resolve_vetted("local.example", 80) is None
    assert pinproxy.resolve_vetted("mixed.example", 443) is None  # one bad record refuses the whole name
    for lit in ("127.0.0.1", "169.254.169.254", "10.0.0.1", "::1", "::ffff:127.0.0.1", "0.0.0.0"):
        assert pinproxy.resolve_vetted(lit, 80) is None, lit
    assert pinproxy.resolve_vetted("rebind.example", 443) == (PUBLIC, 443)


def test_parse_head_refuses_userinfo_and_other_schemes():
    assert pinproxy.parse_head(b"CONNECT u:p@a.example:443 HTTP/1.1\r\n\r\n") is None
    assert pinproxy.parse_head(b"GET ftp://a.example/ HTTP/1.1\r\n\r\n") is None
    assert pinproxy.parse_head(b"GET /relative HTTP/1.1\r\n\r\n") is None
    kind, host, port, head = pinproxy.parse_head(
        b"GET http://a.example:8080/x?q=1 HTTP/1.1\r\nHost: a.example\r\nProxy-Connection: keep-alive\r\n\r\n")
    assert (kind, host, port) == ("http", "a.example", 8080)
    assert head.startswith(b"GET /x?q=1 HTTP/1.1\r\n") and b"Connection: close" in head
    assert b"Proxy-Connection" not in head


def _exchange(port: int, raw: bytes) -> bytes:
    s = socket.create_connection(("127.0.0.1", port), timeout=10)
    s.sendall(raw)
    out = b""
    try:
        while chunk := s.recv(65536):
            out += chunk
    except socket.timeout:
        pass
    s.close()
    return out


@pytest.fixture
def proxy_port():
    loop = asyncio.new_event_loop()
    ready = threading.Event()
    box = {}

    def run():
        asyncio.set_event_loop(loop)
        box["srv"] = loop.run_until_complete(pinproxy.start())
        ready.set()
        loop.run_forever()

    t = threading.Thread(target=run, daemon=True)
    t.start()
    ready.wait(5)
    yield box["srv"].sockets[0].getsockname()[1]
    loop.call_soon_threadsafe(loop.stop)


def test_rebinding_name_connects_only_to_the_vetted_address(rebinding_dns, secret_server, proxy_port, monkeypatch):
    """The proxy resolves ONCE: the second (private) answer is never used, so the secret server is never reached."""
    seen = []
    real_open = asyncio.open_connection

    async def spy(host, port, *a, **k):
        seen.append(host)
        if host == PUBLIC:  # stand-in for the real public site: refuse fast, nothing to fetch offline
            raise OSError("offline test")
        return await real_open(host, port, *a, **k)

    monkeypatch.setattr(asyncio, "open_connection", spy)
    out = _exchange(proxy_port, f"GET http://rebind.example:{secret_server}/ HTTP/1.1\r\nHost: x\r\n\r\n".encode())
    assert b"INTERNAL-SECRET" not in out and _Secret.hits == 0
    assert seen == [PUBLIC] and rebinding_dns["n"] == 1


def test_loopback_and_private_names_get_403(rebinding_dns, secret_server, proxy_port):
    for raw in (f"GET http://local.example:{secret_server}/ HTTP/1.1\r\n\r\n",
                f"GET http://127.0.0.1:{secret_server}/ HTTP/1.1\r\n\r\n",
                f"CONNECT 127.0.0.1:{secret_server} HTTP/1.1\r\n\r\n",
                f"CONNECT local.example:{secret_server} HTTP/1.1\r\n\r\n",
                f"CONNECT mixed.example:{secret_server} HTTP/1.1\r\n\r\n"):
        out = _exchange(proxy_port, raw.encode())
        assert out.startswith(b"HTTP/1.1 403"), (raw, out[:60])
    assert _Secret.hits == 0


def test_worker_routes_every_context_through_the_proxy():
    src = open(os.path.join(ROOT, "browser_worker", "worker.py"), encoding="utf-8").read()
    ses = open(os.path.join(ROOT, "browser_worker", "sessions.py"), encoding="utf-8").read()
    assert src.count("chromium.launch(") == 1 and "**proxy_opts()" in src  # one launch path, always with the proxy
    assert src.count("new_context(") == 1 and "**proxy_opts(), **extra" in src
    assert ses.count("new_context(") == 1 and "**worker.proxy_opts()" in ses
    assert "disable_non_proxied_udp" in src
    assert "<-loopback>" in open(os.path.join(ROOT, "browser_worker", "pinproxy.py"), encoding="utf-8").read()
    assert "pinproxy.py" in open(os.path.join(ROOT, "browser_worker", "Dockerfile"), encoding="utf-8").read()


def _chromium():
    pw = pytest.importorskip("playwright.async_api")
    exe = sorted(glob.glob(os.path.expanduser("~/.cache/ms-playwright/chromium-*/chrome-linux*/chrome")))
    return pw, (exe[-1] if exe else None)


def test_real_chromium_cannot_reach_loopback_through_the_proxy(secret_server):
    """End to end with a real Chromium launched exactly like the worker: 127.0.0.1 is not bypassed, so it is refused."""
    pw, exe = _chromium()

    async def main():
        srv = await pinproxy.start()
        async with pw.async_playwright() as p:
            try:
                b = await p.chromium.launch(headless=True, executable_path=exe, **pinproxy.launch_options(srv))
            except Exception as e:  # noqa: BLE001
                pytest.skip(f"no runnable Chromium here: {e}")
            ctx = await b.new_context(**pinproxy.launch_options(srv))
            page = await ctx.new_page()
            body = ""
            try:
                r = await page.goto(f"http://127.0.0.1:{secret_server}/", timeout=10_000)
                body = await page.content() if r else ""
            except Exception:  # noqa: BLE001
                pass
            api = await ctx.request.get(f"http://127.0.0.1:{secret_server}/", fail_on_status_code=False)
            status, text = api.status, await api.text()
            await b.close()
        srv.close()
        return body, status, text

    body, status, text = asyncio.run(main())
    assert "INTERNAL-SECRET" not in body and "INTERNAL-SECRET" not in text
    assert _Secret.hits == 0 and status == 403
