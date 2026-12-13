"""Deny-by-default egress proxy for isolated OSS workers (docs/environment/EGRESS_PROXY.md).

The proxy is the ONLY route out of a worker network namespace (deploy/netns/, nftables policy drop). It speaks
HTTP CONNECT only and lets a tunnel through when every check below passes, in this order; the first failure closes
the connection with a 403 or by dropping it, and writes one decision record (never payload bytes):

  1. request line is ``CONNECT host:port HTTP/1.1``, headers <= 8 KiB, read within the handshake timeout;
  2. ``host`` is a DNS name (IP literals in any notation are refused: dotted, decimal, hex, octal, IPv6, zone ids);
  3. ``host`` is in the task allowlist (exact match after lower-casing and stripping one trailing dot);
  4. ``port`` is in the allowed ports (default {443});
  5. the name is resolved ONCE; EVERY returned address must be public (``is_global``), outside the explicit deny
     list (metadata endpoints, CGNAT, NAT64/6to4/Teredo-embedded private v4, IPv4-mapped v6 ...). One bad record
     refuses the whole name: a rebinding answer cannot be mixed in;
  6. the upstream socket is opened to that vetted address, never to the name again (no second resolution);
  7. the client's first bytes must be a TLS ClientHello whose SNI equals ``host`` exactly; no SNI, a different SNI,
     a non-TLS protocol, or an Encrypted Client Hello extension (the real name would be hidden) is refused;
  8. only then is the ClientHello forwarded and the tunnel spliced, with an idle timeout and a byte cap.

What it cannot see (documented residual risk, EGRESS_PROXY.md section 5): the HTTP Host header inside TLS. True
domain fronting on a shared CDN front that is itself allowlisted is therefore not detectable without TLS
interception, which this design deliberately does not do.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import socket
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Iterable

MAX_HEADER = 8192
MAX_CLIENT_HELLO = 16384 + 5

# Ranges refused even if a future Python marks them global, plus the cloud metadata endpoints by address.
DENY_NETS = tuple(ipaddress.ip_network(n) for n in (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12",
    "192.0.0.0/24", "192.0.2.0/24", "192.88.99.0/24", "192.168.0.0/16", "198.18.0.0/15", "198.51.100.0/24",
    "203.0.113.0/24", "224.0.0.0/4", "240.0.0.0/4", "255.255.255.255/32",
    "100.100.100.200/32",   # Alibaba Cloud metadata
    "::/128", "::1/128", "::ffff:0:0/96", "64:ff9b::/96", "64:ff9b:1::/48", "100::/64", "2001::/32",
    "2001:db8::/32", "2002::/16", "fc00::/7", "fe80::/10", "fec0::/10", "ff00::/8",
    "fd00:ec2::254/128",    # AWS IMDS over IPv6
))

_LABEL = re.compile(r"^(?!-)[a-z0-9-]{1,63}(?<!-)$")


class Refused(Exception):
    def __init__(self, reason: str, status: int = 403):
        super().__init__(reason)
        self.reason, self.status = reason, status


def _embedded_v4(addr: ipaddress.IPv6Address) -> list[ipaddress.IPv4Address]:
    out = []
    if addr.ipv4_mapped:
        out.append(addr.ipv4_mapped)
    if addr.sixtofour:
        out.append(addr.sixtofour)
    if addr.teredo:
        out.extend(addr.teredo)
    if addr in ipaddress.ip_network("64:ff9b::/96"):
        out.append(ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF))
    return out


def address_allowed(ip: str) -> tuple[bool, str]:
    """(allowed, reason). Allowed only for globally routable unicast outside DENY_NETS (and its embedded v4)."""
    try:
        addr = ipaddress.ip_address(ip.split("%", 1)[0] if "%" not in ip else "invalid")
    except ValueError:
        return False, "address-unparseable"
    for net in DENY_NETS:
        if addr.version == net.version and addr in net:
            return False, f"address-denied:{net}"
    if isinstance(addr, ipaddress.IPv6Address):
        for v4 in _embedded_v4(addr):
            ok, why = address_allowed(str(v4))
            if not ok:
                return False, f"embedded-{why}"
    if not addr.is_global or addr.is_multicast or addr.is_reserved or addr.is_link_local or addr.is_loopback:
        return False, "address-not-global"
    return True, "ok"


def normalize_host(host: str) -> str:
    """A DNS name or Refused. IP literals in every notation are refused."""
    h = host.strip()
    if h.startswith("[") or ":" in h or "%" in h:
        raise Refused("ip-literal")
    h = h.lower()
    if h.endswith("."):
        h = h[:-1]
    if not h or len(h) > 253:
        raise Refused("bad-host")
    try:
        h.encode("ascii")
    except UnicodeEncodeError:
        raise Refused("non-ascii-host")  # IDNs must be allowlisted in their xn-- form
    labels = h.split(".")
    if len(labels) < 2 or not all(_LABEL.match(lb) for lb in labels):
        raise Refused("bad-host")
    # all-numeric / hex last label => inet_aton would treat it as an address (127.1, 0x7f.1, 2130706433.x)
    if re.fullmatch(r"(0x[0-9a-f]*|[0-9]+)", labels[-1]):
        raise Refused("ip-literal")
    return h


def parse_connect(head: bytes) -> tuple[str, int]:
    try:
        text = head.decode("ascii")
    except UnicodeDecodeError:
        raise Refused("non-ascii-request", 400)
    line = text.split("\r\n", 1)[0]
    m = re.fullmatch(r"CONNECT (\S+) HTTP/1\.[01]", line)
    if not m:
        raise Refused("not-connect", 405)
    authority = m.group(1)
    if authority.startswith("["):
        raise Refused("ip-literal")
    host, sep, port = authority.rpartition(":")
    if not sep or not port.isdigit() or not host:
        raise Refused("bad-authority", 400)
    p = int(port)
    if not 0 < p < 65536:
        raise Refused("bad-port", 400)
    return host, p


def parse_client_hello(data: bytes) -> dict:
    """{'complete': bool, 'sni': str|None, 'ech': bool}. Raises Refused for anything that is not a ClientHello."""
    if len(data) < 5:
        return {"complete": False}
    if data[0] != 0x16:
        raise Refused("not-tls")
    if data[1] != 0x03:
        raise Refused("not-tls")
    rec_len = int.from_bytes(data[3:5], "big")
    if rec_len > 16384 or rec_len < 4:
        raise Refused("bad-tls-record")
    if len(data) < 5 + rec_len:
        return {"complete": False}
    body = data[5:5 + rec_len]
    if body[0] != 0x01:
        raise Refused("not-client-hello")
    hs_len = int.from_bytes(body[1:4], "big")
    if hs_len + 4 > len(body):
        raise Refused("fragmented-client-hello")  # refusing is the fail-closed choice
    try:
        p = 4 + 2 + 32                                   # version, random
        p += 1 + body[p]                                 # session id
        p += 2 + int.from_bytes(body[p:p + 2], "big")    # cipher suites
        p += 1 + body[p]                                 # compression methods
        ext_end = p + 2 + int.from_bytes(body[p:p + 2], "big")
        p += 2
        sni, ech, seen = None, False, set()
        while p + 4 <= ext_end:
            etype = int.from_bytes(body[p:p + 2], "big")
            elen = int.from_bytes(body[p + 2:p + 4], "big")
            ext = body[p + 4:p + 4 + elen]
            if len(ext) != elen:
                raise Refused("bad-client-hello")
            if etype in seen:
                raise Refused("duplicate-extension")
            seen.add(etype)
            if etype == 0xFE0D:
                ech = True
            if etype == 0x0000:
                q = 2
                names = []
                while q + 3 <= len(ext):
                    ntype, nlen = ext[q], int.from_bytes(ext[q + 1:q + 3], "big")
                    if ntype == 0:
                        names.append(ext[q + 3:q + 3 + nlen].decode("ascii"))
                    q += 3 + nlen
                if len(names) != 1:
                    raise Refused("sni-count")
                sni = names[0]
            p += 4 + elen
    except (IndexError, UnicodeDecodeError):
        raise Refused("bad-client-hello")
    return {"complete": True, "sni": sni, "ech": ech}


Resolver = Callable[[str, int], Awaitable[list[str]]]
Opener = Callable[[str, int], Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]]]


async def system_resolver(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return sorted({i[4][0] for i in infos})


async def tcp_opener(ip: str, port: int):
    return await asyncio.open_connection(ip, port)


@dataclass
class ProxyConfig:
    allow_hosts: frozenset[str]
    allow_ports: frozenset[int] = frozenset({443})
    handshake_timeout: float = 10.0
    idle_timeout: float = 60.0
    max_bytes: int = 2 * 1024 ** 3
    max_connections: int = 64

    @classmethod
    def load(cls, path: str) -> "ProxyConfig":
        data = json.load(open(path, encoding="utf-8"))
        hosts = data.get("allow_hosts")
        if not isinstance(hosts, list) or not hosts:
            raise ValueError("allow_hosts must be a non-empty list")
        return cls(allow_hosts=frozenset(normalize_host(h) for h in hosts),
                   allow_ports=frozenset(int(p) for p in data.get("allow_ports", [443])))


@dataclass
class EgressProxy:
    config: ProxyConfig
    resolver: Resolver = system_resolver
    opener: Opener = tcp_opener
    log: Callable[[dict], None] = lambda rec: print(json.dumps(rec, sort_keys=True), flush=True)
    decisions: list = field(default_factory=list)
    _active: int = 0

    def _record(self, **rec):
        rec.setdefault("ts", round(time.time(), 3))
        self.decisions.append(rec)
        self.log(rec)

    async def vet(self, host: str, port: int) -> tuple[str, str]:
        """(normalized host, pinned ip) or Refused. Pure policy + one resolution."""
        h = normalize_host(host)
        if h not in self.config.allow_hosts:
            raise Refused("host-not-allowlisted")
        if port not in self.config.allow_ports:
            raise Refused("port-not-allowed")
        try:
            ips = await asyncio.wait_for(self.resolver(h, port), self.config.handshake_timeout)
        except Refused:
            raise
        except Exception:
            raise Refused("resolve-failed", 502)
        if not ips:
            raise Refused("resolve-empty", 502)
        for ip in ips:
            ok, why = address_allowed(ip)
            if not ok:
                raise Refused(f"resolved-{why}")
        return h, sorted(ips)[0]

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        if self._active >= self.config.max_connections:
            writer.close()
            return
        self._active += 1
        up_w = None
        host = ip = None
        try:
            try:
                head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), self.config.handshake_timeout)
            except asyncio.LimitOverrunError:
                raise Refused("header-too-large", 431)
            except (asyncio.IncompleteReadError, asyncio.TimeoutError):
                raise Refused("no-request", 400)
            if len(head) > MAX_HEADER:
                raise Refused("header-too-large", 431)
            host, port = parse_connect(head)
            host, ip = await self.vet(host, port)
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
            hello = b""
            info = {"complete": False}
            deadline = time.monotonic() + self.config.handshake_timeout
            while not info["complete"]:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or len(hello) > MAX_CLIENT_HELLO:
                    raise Refused("no-client-hello")
                try:
                    chunk = await asyncio.wait_for(reader.read(4096), remaining)
                except asyncio.TimeoutError:
                    raise Refused("no-client-hello")
                if not chunk:
                    raise Refused("no-client-hello")
                hello += chunk
                info = parse_client_hello(hello)
            if info["ech"]:
                raise Refused("ech-refused")
            if info["sni"] is None:
                raise Refused("sni-missing")
            if info["sni"].lower().rstrip(".") != host:
                raise Refused("sni-mismatch")
            try:
                up_r, up_w = await asyncio.wait_for(self.opener(ip, port), self.config.handshake_timeout)
            except Exception:
                raise Refused("upstream-failed", 502)
            self._record(decision="allow", host=host, ip=ip, port=port)
            up_w.write(hello)
            await up_w.drain()
            await self._splice(reader, writer, up_r, up_w)
        except Refused as r:
            self._record(decision="deny", reason=r.reason, host=host, ip=ip)
            try:
                if not writer.is_closing():
                    writer.write(f"HTTP/1.1 {r.status} Refused\r\nX-Egress-Reason: {r.reason}\r\n"
                                 f"Content-Length: 0\r\nConnection: close\r\n\r\n".encode())
                    await writer.drain()
            except Exception:
                pass
        except Exception as e:  # fail closed on anything unexpected
            self._record(decision="deny", reason=f"internal:{type(e).__name__}", host=host, ip=ip)
        finally:
            self._active -= 1
            for w in (writer, up_w):
                if w is not None:
                    try:
                        w.close()
                    except Exception:
                        pass

    async def _splice(self, cr, cw, ur, uw):
        total = 0

        async def pump(src, dst):
            nonlocal total
            while True:
                data = await asyncio.wait_for(src.read(65536), self.config.idle_timeout)
                if not data:
                    break
                total += len(data)
                if total > self.config.max_bytes:
                    raise Refused("byte-cap")
                dst.write(data)
                await dst.drain()
            try:
                dst.write_eof()
            except Exception:
                pass

        tasks = [asyncio.ensure_future(pump(cr, uw)), asyncio.ensure_future(pump(ur, cw))]
        try:
            await asyncio.gather(*tasks)
        except Exception:
            for t in tasks:
                t.cancel()

    async def serve(self, host: str, port: int):
        return await asyncio.start_server(self.handle, host, port, limit=MAX_HEADER)


def main(argv: Iterable[str] | None = None) -> int:
    import argparse
    p = argparse.ArgumentParser(prog="python -m app.egress_proxy")
    p.add_argument("--config", required=True, help="JSON: {allow_hosts: [...], allow_ports: [443]}")
    p.add_argument("--listen", default="127.0.0.1:3128")
    a = p.parse_args(list(argv) if argv is not None else None)
    lh, _, lp = a.listen.rpartition(":")
    proxy = EgressProxy(ProxyConfig.load(a.config))

    async def run():
        srv = await proxy.serve(lh, int(lp))
        async with srv:
            await srv.serve_forever()

    asyncio.run(run())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
