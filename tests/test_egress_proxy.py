"""app/egress_proxy.py: every bypass attempt in docs/environment/THREAT_MODEL.md (N1–N15) that a proxy can stop.

Deterministic and offline: DNS is an injected table, the upstream is a local socket server reached through an
injected opener that records the address the proxy asked for. The ClientHello bytes are produced by Python's real
TLS stack (ssl.SSLObject), not hand-written, so the SNI parser is tested against what real clients send.
Kernel-level enforcement (no route except the proxy) is tested separately in tests/test_netns_egress.py.
"""
from __future__ import annotations

import asyncio
import ssl

import pytest

from app import egress_proxy as ep

ALLOW = frozenset({"github.com", "codeload.github.com", "pypi.org"})
DNS = {
    "github.com": ["140.82.121.4"],
    "codeload.github.com": ["140.82.121.9"],
    "pypi.org": ["151.101.0.223", "2a04:4e42::223"],
}


def client_hello(sni: str | None) -> bytes:
    ctx = ssl.create_default_context()
    if sni is None:
        ctx.check_hostname = False
    obj = ctx.wrap_bio(ssl.MemoryBIO(), out := ssl.MemoryBIO(), server_hostname=sni)
    with pytest.raises(ssl.SSLWantReadError):
        obj.do_handshake()
    return out.read()


class Upstream:
    """A local TCP server standing in for the internet; records what reached it."""

    def __init__(self):
        self.received = b""
        self.asked: list[tuple[str, int]] = []
        self.server = None

    async def start(self):
        async def h(r, w):
            self.received += await r.read(65536)
            w.write(b"UPSTREAM-OK")
            await w.drain()
            w.close()
        self.server = await asyncio.start_server(h, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def opener(self, ip, port):
        self.asked.append((ip, port))
        return await asyncio.open_connection("127.0.0.1", self.port)


def table_resolver(table, calls=None):
    async def resolve(host, port):
        if calls is not None:
            calls.append(host)
        if host not in table:
            raise OSError("NXDOMAIN")
        v = table[host]
        return v(len(calls or [])) if callable(v) else list(v)
    return resolve


async def _session(proxy, request: bytes, hello: bytes | None):
    srv = await proxy.serve("127.0.0.1", 0)
    port = srv.sockets[0].getsockname()[1]
    try:
        r, w = await asyncio.open_connection("127.0.0.1", port)
        w.write(request)
        await w.drain()
        status = await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), 5)
        rest = b""
        if status.startswith(b"HTTP/1.1 200") and hello is not None:
            w.write(hello)
            await w.drain()
            rest = await asyncio.wait_for(r.read(65536), 5)
        w.close()
        return status, rest
    finally:
        srv.close()
        await srv.wait_closed()


def run(host_port: str, sni="__same__", table=None, allow=ALLOW, raw: bytes | None = None, calls=None):
    async def go():
        up = Upstream()
        await up.start()
        proxy = ep.EgressProxy(ep.ProxyConfig(allow_hosts=allow, handshake_timeout=2),
                               resolver=table_resolver(table if table is not None else DNS, calls),
                               opener=up.opener, log=lambda rec: None)
        host = host_port.rsplit(":", 1)[0]
        hello = raw if raw is not None else client_hello(host if sni == "__same__" else sni)
        status, rest = await _session(proxy, f"CONNECT {host_port} HTTP/1.1\r\nHost: {host_port}\r\n\r\n".encode(),
                                      hello)
        up.server.close()
        return status, rest, up, proxy.decisions
    return asyncio.run(go())


def denied(result, reason):
    status, rest, up, decisions = result
    assert up.asked == [] and up.received == b"", "nothing may reach the upstream on a refusal"
    assert decisions and decisions[-1]["decision"] == "deny"
    assert decisions[-1]["reason"] == reason, decisions[-1]
    return True


# ---- positive control: without it every "denied" test could pass on a broken proxy ------------------

def test_allowlisted_host_with_matching_sni_is_tunnelled_to_the_vetted_ip():
    status, rest, up, decisions = run("github.com:443")
    assert status.startswith(b"HTTP/1.1 200")
    assert rest == b"UPSTREAM-OK"
    assert up.asked == [("140.82.121.4", 443)]
    assert up.received.startswith(b"\x16\x03")  # the client's ClientHello, forwarded byte for byte
    assert decisions[-1] == {**decisions[-1], "decision": "allow", "host": "github.com", "ip": "140.82.121.4"}


def test_trailing_dot_and_case_are_normalised():
    status, *_ = run("GitHub.COM.:443", sni="github.com")
    assert status.startswith(b"HTTP/1.1 200")


# ---- deny by default --------------------------------------------------------------------------------

def test_unknown_host_is_refused():
    assert denied(run("example.com:443", table={"example.com": ["93.184.215.14"]}), "host-not-allowlisted")


def test_subdomain_of_allowlisted_host_is_not_implied():
    assert denied(run("evil.github.com:443", table={"evil.github.com": ["140.82.121.4"]}), "host-not-allowlisted")


@pytest.mark.parametrize("port", [80, 22, 9418, 8443, 3128])
def test_only_port_443(port):
    assert denied(run(f"github.com:{port}"), "port-not-allowed")


@pytest.mark.parametrize("request_line", [
    b"GET http://github.com/ HTTP/1.1\r\nHost: github.com\r\n\r\n",
    b"POST / HTTP/1.1\r\nHost: github.com\r\n\r\n",
    b"CONNECT github.com:443 HTTP/2\r\n\r\n",
    b"SSH-2.0-OpenSSH_9.6\r\n\r\n",
])
def test_non_connect_requests_are_refused(request_line):
    async def go():
        up = Upstream()
        await up.start()
        proxy = ep.EgressProxy(ep.ProxyConfig(allow_hosts=ALLOW), resolver=table_resolver(DNS),
                               opener=up.opener, log=lambda r: None)
        status, _ = await _session(proxy, request_line, None)
        return status, up
    status, up = asyncio.run(go())
    assert not status.startswith(b"HTTP/1.1 200") and up.asked == []


# ---- IP literals in every notation (N3/N4) ---------------------------------------------------------

@pytest.mark.parametrize("authority", [
    "140.82.121.4:443", "127.0.0.1:443", "2130706433:443", "0x7f000001:443", "0177.0.0.1:443", "127.1:443",
    "[::1]:443", "[2606:4700::1111]:443", "[fe80::1%eth0]:443", "[::ffff:127.0.0.1]:443", "169.254.169.254:443",
])
def test_ip_literals_are_refused(authority):
    status, rest, up, decisions = run(authority, sni="github.com")
    assert up.asked == [] and decisions[-1]["decision"] == "deny"
    assert decisions[-1]["reason"] in {"ip-literal", "bad-host", "host-not-allowlisted"}


# ---- resolution: private, loopback, link-local, metadata, v4 + v6 (N5–N8) --------------------------

@pytest.mark.parametrize("bad_ip", [
    "127.0.0.1", "127.53.0.1", "10.0.0.5", "172.16.3.4", "192.168.1.1", "169.254.169.254", "169.254.170.2",
    "100.64.0.1", "100.100.100.200", "0.0.0.0", "224.0.0.251", "255.255.255.255", "198.18.0.1",
    "::1", "::", "fe80::1", "fc00::1", "fd00:ec2::254", "ff02::1", "::ffff:127.0.0.1", "::ffff:10.0.0.1",
    "64:ff9b::a9fe:a9fe", "2002:7f00:1::1", "2001:db8::1", "fe80::1%eth0",
])
def test_names_resolving_to_non_public_addresses_are_refused(bad_ip):
    result = run("github.com:443", table={"github.com": [bad_ip]})
    status, rest, up, decisions = result
    assert up.asked == [] and decisions[-1]["decision"] == "deny"
    assert decisions[-1]["reason"].startswith("resolved-address"), decisions[-1]


def test_one_bad_record_among_good_ones_refuses_the_name():
    assert run("github.com:443", table={"github.com": ["140.82.121.4", "127.0.0.1"]})[3][-1]["reason"] \
        == "resolved-address-denied:127.0.0.0/8"


def test_dual_stack_public_records_are_allowed_and_pinned():
    status, rest, up, _ = run("pypi.org:443")
    assert status.startswith(b"HTTP/1.1 200") and up.asked == [("151.101.0.223", 443)]


def test_unresolvable_name_is_refused():
    assert denied(run("github.com:443", table={}), "resolve-failed")


def test_dns_rebinding_cannot_change_the_connected_address():
    """The proxy resolves once and connects to that address; a second answer (rebinding to 127.0.0.1) is never
    asked for, and if the FIRST answer is the rebound one the name is refused."""
    calls: list[str] = []
    flip = {"github.com": lambda n: ["140.82.121.4"] if n == 1 else ["127.0.0.1"]}
    status, rest, up, _ = run("github.com:443", table=flip, calls=calls)
    assert status.startswith(b"HTTP/1.1 200")
    assert calls == ["github.com"], "exactly one resolution per CONNECT"
    assert up.asked == [("140.82.121.4", 443)]
    rebound = {"github.com": ["127.0.0.1"]}
    assert run("github.com:443", table=rebound)[3][-1]["reason"].startswith("resolved-address")


# ---- CONNECT authority vs TLS SNI, fronting, ECH, non-TLS (N9–N11) ----------------------------------

def test_sni_must_equal_the_connect_authority():
    assert denied(run("github.com:443", sni="evil.example"), "sni-mismatch")


def test_sni_of_another_allowlisted_host_is_still_a_mismatch():
    """Shared-hosting fronting between two allowlisted names on one tunnel is refused too."""
    assert denied(run("github.com:443", sni="pypi.org"), "sni-mismatch")


def test_missing_sni_is_refused():
    assert denied(run("github.com:443", sni=None), "sni-missing")


def test_non_tls_payload_through_the_tunnel_is_refused():
    assert denied(run("github.com:443", raw=b"SSH-2.0-OpenSSH_9.6\r\n"), "not-tls")
    assert denied(run("github.com:443", raw=b"GET / HTTP/1.1\r\nHost: github.com\r\n\r\n"), "not-tls")


def _with_extension(hello: bytes, etype: int, payload: bytes = b"") -> bytes:
    """Append one extension to a real ClientHello and fix the three length fields."""
    body = bytearray(hello[5:])
    p = 4 + 2 + 32
    p += 1 + body[p]
    p += 2 + int.from_bytes(body[p:p + 2], "big")
    p += 1 + body[p]
    ext_len = int.from_bytes(body[p:p + 2], "big")
    ext = etype.to_bytes(2, "big") + len(payload).to_bytes(2, "big") + payload
    body[p:p + 2] = (ext_len + len(ext)).to_bytes(2, "big")
    body += ext
    body[1:4] = (len(body) - 4).to_bytes(3, "big")
    return hello[:3] + len(body).to_bytes(2, "big") + bytes(body)


def test_encrypted_client_hello_is_refused():
    assert denied(run("github.com:443", raw=_with_extension(client_hello("github.com"), 0xFE0D, b"\x00")),
                  "ech-refused")


def test_duplicate_sni_extension_is_refused():
    h = client_hello("github.com")
    sni_ext = b"\x00\x0d" + b"\x00" + b"\x00\x08" + b"evil.com"  # list len, type, len, name
    assert denied(run("github.com:443", raw=_with_extension(h, 0x0000, sni_ext)), "duplicate-extension")


def test_client_hello_split_across_writes_is_reassembled():
    async def go():
        up = Upstream()
        await up.start()
        proxy = ep.EgressProxy(ep.ProxyConfig(allow_hosts=ALLOW), resolver=table_resolver(DNS),
                               opener=up.opener, log=lambda r: None)
        srv = await proxy.serve("127.0.0.1", 0)
        r, w = await asyncio.open_connection("127.0.0.1", srv.sockets[0].getsockname()[1])
        w.write(b"CONNECT github.com:443 HTTP/1.1\r\n\r\n")
        await r.readuntil(b"\r\n\r\n")
        h = client_hello("github.com")
        for i in range(0, len(h), 7):
            w.write(h[i:i + 7])
            await w.drain()
            await asyncio.sleep(0)
        out = await asyncio.wait_for(r.read(100), 5)
        srv.close()
        return out, up
    out, up = asyncio.run(go())
    assert out == b"UPSTREAM-OK" and up.received.startswith(b"\x16\x03")


def test_silent_client_times_out_closed():
    async def go():
        up = Upstream()
        await up.start()
        proxy = ep.EgressProxy(ep.ProxyConfig(allow_hosts=ALLOW, handshake_timeout=0.3),
                               resolver=table_resolver(DNS), opener=up.opener, log=lambda r: None)
        srv = await proxy.serve("127.0.0.1", 0)
        r, w = await asyncio.open_connection("127.0.0.1", srv.sockets[0].getsockname()[1])
        w.write(b"CONNECT github.com:443 HTTP/1.1\r\n\r\n")
        await r.readuntil(b"\r\n\r\n")
        await asyncio.sleep(0.6)
        srv.close()
        return proxy.decisions, up
    decisions, up = asyncio.run(go())
    assert decisions[-1]["reason"] == "no-client-hello" and up.asked == []


# ---- redirects (N12): every new destination is a new CONNECT, checked from scratch --------------------

def test_redirect_to_another_host_needs_its_own_allowed_connect():
    ok = run("codeload.github.com:443")
    assert ok[0].startswith(b"HTTP/1.1 200")
    assert denied(run("objects-origin.example:443", table={"objects-origin.example": ["93.184.215.14"]}),
                  "host-not-allowlisted")


# ---- fail closed -----------------------------------------------------------------------------------

def test_upstream_failure_is_a_refusal_not_a_fallback():
    async def go():
        async def broken(ip, port):
            raise ConnectionRefusedError
        proxy = ep.EgressProxy(ep.ProxyConfig(allow_hosts=ALLOW), resolver=table_resolver(DNS),
                               opener=broken, log=lambda r: None)
        status, rest = await _session(proxy, b"CONNECT github.com:443 HTTP/1.1\r\n\r\n", client_hello("github.com"))
        return status, rest, proxy.decisions
    status, rest, decisions = asyncio.run(go())
    assert decisions[-1]["reason"] == "upstream-failed"


def test_oversized_header_is_refused():
    async def go():
        up = Upstream()
        await up.start()
        proxy = ep.EgressProxy(ep.ProxyConfig(allow_hosts=ALLOW), resolver=table_resolver(DNS),
                               opener=up.opener, log=lambda r: None)
        srv = await proxy.serve("127.0.0.1", 0)
        r, w = await asyncio.open_connection("127.0.0.1", srv.sockets[0].getsockname()[1])
        w.write(b"CONNECT github.com:443 HTTP/1.1\r\nX: " + b"a" * 20000 + b"\r\n\r\n")
        data = await asyncio.wait_for(r.read(), 5)
        srv.close()
        return data, up
    data, up = asyncio.run(go())
    assert not data.startswith(b"HTTP/1.1 200") and up.asked == []


def test_config_rejects_ip_literals_and_empty_allowlists(tmp_path):
    p = tmp_path / "c.json"
    p.write_text('{"allow_hosts": ["127.0.0.1"]}')
    with pytest.raises(ep.Refused):
        ep.ProxyConfig.load(str(p))
    p.write_text('{"allow_hosts": []}')
    with pytest.raises(ValueError):
        ep.ProxyConfig.load(str(p))


def test_decision_records_never_carry_payload():
    status, rest, up, decisions = run("github.com:443")
    for d in decisions:
        assert set(d) <= {"decision", "reason", "host", "ip", "port", "ts"}
