"""Address-pinning forward proxy for Chromium (independent review 2026-12-29, high: DNS rebinding).

Before this proxy, the route guard resolved a page's host in Python and checked that it was public, then
``route.continue_()`` let Chromium resolve the SAME name again by itself. A name with a short TTL could answer a
public address to the check and 127.0.0.1 / 169.254.169.254 / a LAN address to Chromium (DNS rebinding).

Now Chromium is launched with this proxy as its only route (``--proxy-server`` + ``<-loopback>``, so even loopback is
not bypassed) and never resolves a name itself. For every connection the proxy:

  1. reads one request head (``CONNECT host:port`` for https/wss, or an absolute-form ``GET http://host/...``);
  2. refuses userinfo and anything that is not http(s)/ws(s);
  3. resolves the name ONCE; EVERY returned address must pass ``safety.ip_is_public`` (one private record refuses
     the whole name, so a mixed answer cannot slip through);
  4. opens the upstream socket to that vetted address, never to the name again (no second resolution);
  5. splices bytes, with an idle timeout. Plain http is one request per connection (``Connection: close``), so a
     reused proxy connection can never carry a request for another host to the first host's address.

``TEST_ALLOW_HOSTS`` (``*.test`` names only, see safety.py) skips step 3 for the local end-to-end test.
"""
from __future__ import annotations

import asyncio
import ipaddress
import socket
from urllib.parse import urlsplit

import safety

MAX_HEAD = 16384
HEAD_TIMEOUT_S = 15
IDLE_TIMEOUT_S = 120
STATS = {"tunnels": 0, "refused": 0}


def resolve_vetted(host: str, port: int) -> tuple[str, int] | None:
    """Resolve once and return ONE address every record of which is public, or None. Never resolves twice."""
    host = (host or "").strip("[]").lower().rstrip(".")
    if not host or not 0 < port < 65536:
        return None
    try:
        lit = ipaddress.ip_address(host)
        infos = [(socket.AF_INET6 if lit.version == 6 else socket.AF_INET, None, None, None, (host, port))]
    except ValueError:
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
        except (socket.gaierror, UnicodeError, ValueError, OSError):
            return None
    if not infos:
        return None
    test_host = host in safety.TEST_ALLOW_HOSTS
    first = None
    for info in infos:
        try:
            ip = ipaddress.ip_address(str(info[4][0]).split("%")[0])
        except ValueError:
            return None
        if not test_host and not safety.ip_is_public(ip):
            return None  # one bad record refuses the whole name
        first = first or (str(ip), port)
    return first


def parse_head(head: bytes) -> tuple[str, str, int, bytes] | None:
    """-> (kind, host, port, head to send upstream) ; kind is 'connect' or 'http'. None = refuse."""
    try:
        text = head.decode("latin-1")
    except Exception:  # noqa: BLE001
        return None
    lines = text.split("\r\n")
    parts = lines[0].split(" ")
    if len(parts) != 3 or not parts[2].startswith("HTTP/1."):
        return None
    method, target, version = parts
    if method.upper() == "CONNECT":
        hp = urlsplit("//" + target)
        if hp.username or hp.password or not hp.hostname:
            return None
        try:
            port = hp.port or 443
        except ValueError:
            return None
        return "connect", hp.hostname, port, b""
    u = urlsplit(target)
    if u.scheme not in ("http", "ws") or not u.hostname or u.username or u.password:
        return None
    try:
        port = u.port or 80
    except ValueError:
        return None
    path = u.path or "/"
    if u.query:
        path += "?" + u.query
    out = [f"{method} {path} {version}"]
    for ln in lines[1:]:
        if not ln:
            continue
        k = ln.split(":", 1)[0].strip().lower()
        if k in ("proxy-connection", "connection", "keep-alive", "proxy-authorization"):
            continue
        out.append(ln)
    out.append("Connection: close")
    return "http", u.hostname, port, ("\r\n".join(out) + "\r\n\r\n").encode("latin-1")


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
    try:
        while True:
            data = await asyncio.wait_for(reader.read(65536), IDLE_TIMEOUT_S)
            if not data:
                break
            writer.write(data)
            await writer.drain()
    except (asyncio.TimeoutError, ConnectionError, OSError):
        pass
    finally:
        try:
            writer.close()
        except Exception:  # noqa: BLE001
            pass


async def _refuse(writer: asyncio.StreamWriter, code: bytes = b"403 Forbidden"):
    STATS["refused"] += 1
    try:
        writer.write(b"HTTP/1.1 " + code + b"\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        await writer.drain()
    except Exception:  # noqa: BLE001
        pass
    writer.close()


async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
    try:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), HEAD_TIMEOUT_S)
    except (asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError):
        return await _refuse(writer, b"400 Bad Request")
    parsed = parse_head(head)
    if not parsed:
        return await _refuse(writer, b"400 Bad Request")
    kind, host, port, upstream_head = parsed
    addr = await asyncio.to_thread(resolve_vetted, host, port)
    if not addr:
        return await _refuse(writer)
    try:
        ur, uw = await asyncio.wait_for(asyncio.open_connection(addr[0], addr[1]), 15)  # the vetted IP, not the name
    except (asyncio.TimeoutError, OSError):
        return await _refuse(writer, b"502 Bad Gateway")
    STATS["tunnels"] += 1
    if kind == "connect":
        writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        await writer.drain()
    else:
        uw.write(upstream_head)
        await uw.drain()
    await asyncio.gather(_pipe(reader, uw), _pipe(ur, writer))


async def start(host: str = "127.0.0.1", port: int = 0) -> asyncio.base_events.Server:
    return await asyncio.start_server(handle, host, port, limit=MAX_HEAD)


def launch_options(server) -> dict:
    """Playwright launch kwargs that make the proxy Chromium's only route (loopback included)."""
    port = server.sockets[0].getsockname()[1]
    return {"proxy": {"server": f"http://127.0.0.1:{port}", "bypass": "<-loopback>"}}
