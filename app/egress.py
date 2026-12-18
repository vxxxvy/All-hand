"""F3 (#579 review D6): the fixed destinations of AGOS's own non-tool egress (its persistence and key authority).

Tool effects go through the registry (app/tool_registry.py). AGOS's substrate (the run store, the effects ledger,
memory and the Telegram state on Supabase PostgREST, and the Vault KV anchor and Transit key authority) cannot,
since the registry writes its own usage lines, ledger rows and receipts to it. Instead, every one of those requests
goes through `infra_client()` / `check_infra()` here, which refuse BEFORE anything is sent unless:
- the host is a configured substrate destination: the host of SUPABASE_URL (app/store.URL) or AGOS_KMS_ADDR, or one
  the owner listed in INFRA_EGRESS_HOSTS (server environment; no request field and no agent can set any of these);
- the scheme is https; plain http only to a loopback address (a sidecar on the same host, e.g. CI's PostgREST);
- the URL carries no credentials.
tests/test_outbound_inventory.py pins every infra site to these factories; tests/test_outbound_refusals.py proves
the refusals with a recorder that stays empty.
"""
from __future__ import annotations

import ipaddress
import os
from urllib.parse import urlsplit

import httpx


class EgressRefused(httpx.TransportError):
    """A substrate request to a destination outside the configured ones: nothing was sent."""


def _host(url: str) -> str:
    return (urlsplit(url or "").hostname or "").lower()


def infra_hosts() -> frozenset[str]:
    from . import store  # noqa: PLC0415  (read at call time: the owner's configuration, not a module snapshot)
    hs = {_host(store.URL), _host(os.environ.get("AGOS_KMS_ADDR", ""))}
    hs |= {h.strip().lower() for h in os.environ.get("INFRA_EGRESS_HOSTS", "").split(",") if h.strip()}
    return frozenset(h for h in hs if h)


def _loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def check_infra(url: str) -> str:
    p = urlsplit(str(url or ""))
    host = (p.hostname or "").lower()
    if not host or p.username or p.password:
        raise EgressRefused("infra_egress:bad_url")
    if host not in infra_hosts():
        raise EgressRefused(f"infra_egress:host_not_allowed:{host[:60]}")
    if p.scheme != "https" and not (p.scheme == "http" and _loopback(host)):
        raise EgressRefused("infra_egress:https_required")
    return str(url)


async def _check_request(request: httpx.Request) -> None:
    check_infra(str(request.url))


def infra_client(**kw) -> httpx.AsyncClient:
    """httpx.AsyncClient for a substrate request: every request it sends is checked first (event hook)."""
    hooks = dict(kw.pop("event_hooks", None) or {})
    hooks["request"] = [_check_request, *hooks.get("request", [])]
    return httpx.AsyncClient(event_hooks=hooks, **kw)
