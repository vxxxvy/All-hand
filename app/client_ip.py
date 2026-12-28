"""The client's address, for lockouts and rate limits (audit M-1).

`cf-connecting-ip` is set by Cloudflare, but anyone can send it. It is trusted only when the TCP peer is a trusted
proxy: AGOS_TRUSTED_PROXIES, a comma-separated list of addresses or networks (default `127.0.0.1,::1`, the
cloudflared tunnel on the same host, which is the production setup). Any other peer is the client itself, whatever
headers it sends.
"""
from __future__ import annotations

import ipaddress
import os


def _trusted() -> list:
    out = []
    for part in (os.environ.get("AGOS_TRUSTED_PROXIES") or "127.0.0.1,::1").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            out.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            continue
    return out


def trusted_peer(host: str | None) -> bool:
    try:
        ip = ipaddress.ip_address((host or "").strip())
    except ValueError:
        return False
    return any(ip in n for n in _trusted())


def client_ip(request) -> str:
    peer = request.client.host if getattr(request, "client", None) else None
    if trusted_peer(peer):
        h = (request.headers.get("cf-connecting-ip") or "").strip()
        if h:
            try:
                return str(ipaddress.ip_address(h))
            except ValueError:
                pass
    return peer or "?"


_PROXY_HEADERS = ("cf-connecting-ip", "cf-ray", "cf-ipcountry", "x-forwarded-for", "x-real-ip", "forwarded",
                  "true-client-ip", "cdn-loop")


def local_cli(request) -> bool:
    """A request made on the server itself (docker compose exec ... python -c, scripts/deploy.sh): the TCP peer is the
    loopback address and no proxy header is present. Report 9, H-4: traffic through the Cloudflare tunnel also comes
    from 127.0.0.1, but Cloudflare always adds cf-connecting-ip and cf-ray, which the caller cannot remove."""
    peer = request.client.host if getattr(request, "client", None) else None
    try:
        if not ipaddress.ip_address((peer or "").strip()).is_loopback:
            return False
    except ValueError:
        return False
    return not any(request.headers.get(h) for h in _PROXY_HEADERS)
