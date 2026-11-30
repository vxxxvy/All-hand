"""Registrable-domain (eTLD+1) rules for authorized browser sessions. Pure Python, no Playwright import.

The same file is used by the app (app/research/domains.py is a byte-identical copy; a test checks they match), so
the app and the worker always agree on which domain a session belongs to.

- `registrable("www.amazon.sa") == "amazon.sa"`, `registrable("x.github.io") == "x.github.io"` (the Public Suffix
  List, including its private section, is bundled by `publicsuffixlist`; nothing is downloaded at runtime).
- A public suffix itself ("com", "co.uk", "github.io"), an IP address, "localhost" or a single label is never a
  valid session domain.
- `filter_storage_state` keeps only the cookies and localStorage origins that belong to the allowed domains, so a
  session captured after a single sign-on hop (e.g. accounts.example-sso.com) carries nothing for the SSO domain.
"""
from __future__ import annotations

import ipaddress
from urllib.parse import urlparse

from publicsuffixlist import PublicSuffixList

_PSL = PublicSuffixList()
MAX_DOMAINS = 5


def _norm_host(host: str | None) -> str | None:
    h = (host or "").strip().strip(".").lower()
    if not h or len(h) > 253:
        return None
    try:
        h = h.encode("idna").decode("ascii")
    except UnicodeError:
        return None
    return h


def registrable(host: str | None) -> str | None:
    """The eTLD+1 of a host name, or None for IPs, public suffixes, single labels and invalid names."""
    h = _norm_host(host)
    if not h or "." not in h:
        return None
    try:
        ipaddress.ip_address(h.strip("[]"))
        return None  # sessions are never bound to raw addresses
    except ValueError:
        pass
    return _PSL.privatesuffix(h)


def url_domain(url: str) -> str | None:
    p = urlparse(url or "")
    if p.scheme not in ("http", "https"):
        return None
    return registrable(p.hostname)


def normalize_allowed(domains) -> list[str]:
    """Validates the owner's list of allowed domains; each must already be a registrable domain (eTLD+1)."""
    if isinstance(domains, str):
        domains = [d for d in domains.replace(",", " ").split() if d]
    out: list[str] = []
    for d in domains or []:
        h = _norm_host(str(d))
        reg = registrable(h)
        if not reg or reg != h:
            raise ValueError(f"bad_domain:{str(d)[:80]}")
        if reg not in out:
            out.append(reg)
    if not out or len(out) > MAX_DOMAINS:
        raise ValueError("bad_domain_count")
    return out


def host_allowed(host: str | None, allowed) -> bool:
    reg = registrable(host)
    return bool(reg) and reg in set(allowed or ())


def url_allowed(url: str, allowed) -> bool:
    p = urlparse(url or "")
    return p.scheme in ("http", "https") and not p.username and not p.password and host_allowed(p.hostname, allowed)


def cookie_allowed(cookie: dict, allowed) -> bool:
    return host_allowed(str(cookie.get("domain") or "").lstrip("."), allowed)


def filter_storage_state(state: dict | None, allowed) -> dict:
    """Only what belongs to the allowed domains survives: cookies by their Domain, localStorage by origin host."""
    state = state or {}
    cookies = [c for c in state.get("cookies") or [] if isinstance(c, dict) and cookie_allowed(c, allowed)]
    origins = [o for o in state.get("origins") or []
               if isinstance(o, dict) and url_allowed(str(o.get("origin") or ""), allowed)]
    return {"cookies": cookies, "origins": origins}
