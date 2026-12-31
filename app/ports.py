"""Interfaces the orchestrator depends on, injected at start-up (directive of all-us, 2026-12-31, phase 0).

vxxxvy/All-hand keeps only the orchestrator and the algorithms it calls directly; tests/test_import_contract.py fails
when a module of that set imports anything else. What lives outside (the owner's channels, the vault, the key
authority, egress, the service entry points) implements one of these Protocols and installs itself here when it is
imported (All-hand-apps imports it at start-up).

Every default fails closed: an interface that nobody installed behaves as "absent" (no owner channel is reachable;
the runtime is production unless AGOS_ENV names a non-production environment).
"""

from __future__ import annotations

import os
from typing import Protocol, runtime_checkable

# ---- RuntimeMode ------------------------------------------------------------------------------------------------
# Moved from app/bootstrap.py unchanged (independent review 2026-12-29, high): an UNSET or empty AGOS_ENV is
# production. app/bootstrap.py re-exports both names, so existing callers and monkeypatches keep working.
PROD_ENVS = ("production", "prod")


def production() -> bool:
    """Fail-safe: an UNSET or empty AGOS_ENV is production. Only an explicit non-production name (dev, test,
    staging, ...) turns the production guarantees off."""
    v = os.environ.get("AGOS_ENV", "").strip().lower()
    return not v or v in PROD_ENVS


# ---- OwnerChannel -----------------------------------------------------------------------------------------------
@runtime_checkable
class OwnerChannel(Protocol):
    """A channel that reaches the owner (app/telegram.py). ``enabled()``: the channel is configured; ``link()``: the
    linked owner, or None."""

    def enabled(self) -> bool: ...

    def link(self) -> dict | None: ...


_OWNER_CHANNEL: OwnerChannel | None = None


def install_owner_channel(channel: OwnerChannel | None) -> None:
    global _OWNER_CHANNEL
    if channel is not None and not isinstance(channel, OwnerChannel):
        raise TypeError("owner channel must implement enabled() and link()")
    _OWNER_CHANNEL = channel


def owner_channel() -> OwnerChannel | None:
    return _OWNER_CHANNEL


def owner_reachable() -> bool:
    """True only when an installed channel is enabled and linked to the owner. No channel: False (ask_owner is not
    offered at all, as before when Telegram was off)."""
    ch = _OWNER_CHANNEL
    if ch is None:
        return False
    try:
        return bool(ch.enabled()) and bool(ch.link())
    except Exception:  # noqa: BLE001  a broken channel is an absent channel
        return False
