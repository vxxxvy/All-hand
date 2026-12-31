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


# ---- contract policies ------------------------------------------------------------------------------------------
# A builtin tool's own security rule (tool_contract.POLICIES) lives next to the state it reads, in a module outside the
# orchestrator set (telegram, admin, accounts, browser_sessions, mcp_client). That module registers the rule here when
# it is imported (All-hand-apps imports it at start-up); tool_contract.policy_check never imports it (review of #647
# by all-us, round 2, item 5.2). A rule nobody registered refuses (fail closed): policy_check answers policy_refused.
_POLICIES: dict = {}


def register_policy(name: str, fn) -> None:
    """Install the rule of the contract policy ``name``. Only a name of tool_contract.POLICIES is accepted."""
    from . import tool_contract  # noqa: PLC0415  CORE -> CORE
    if name not in tool_contract.POLICIES:
        raise ValueError(f"unknown contract policy: {name!r}")
    if not callable(fn):
        raise TypeError("a contract policy must be callable")
    _POLICIES[name] = fn


def policy(name: str):
    """The registered rule of ``name``, or None (nobody registered it: the caller refuses)."""
    return _POLICIES.get(name)


# ---- the owner-action caller -------------------------------------------------------------------------------------
# tool_registry.run_owner_action runs only when called from app/admin.py's own code (its module globals). admin.py
# installs its globals here at import, once; tool_registry no longer looks the module up by name (sys.modules,
# review of #647, round 2, item 5.1). Nothing installed: no frame matches, every owner action is refused.
_OWNER_ACTION_GLOBALS: dict | None = None


def install_owner_action_caller(module_globals: dict) -> None:
    global _OWNER_ACTION_GLOBALS
    if not isinstance(module_globals, dict):
        raise TypeError("the owner-action caller is a module globals dict")
    if _OWNER_ACTION_GLOBALS is not None and _OWNER_ACTION_GLOBALS is not module_globals:
        raise RuntimeError("the owner-action caller is already installed")
    _OWNER_ACTION_GLOBALS = module_globals


def owner_action_caller() -> dict | None:
    return _OWNER_ACTION_GLOBALS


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
