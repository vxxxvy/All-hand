"""Interfaces the orchestrator depends on, injected at start-up (directive of all-us, 2026-12-31, phase 0).

vxxxvy/All-hand keeps only the orchestrator and the algorithms it calls directly; tests/test_import_contract.py fails
when a module of that set imports anything else. What lives outside (the owner's channels, the vault, the key
authority, egress, the service entry points) implements one of these Protocols and installs itself here when it is
imported (All-hand-apps imports it at start-up).

Every default fails closed: an interface that nobody installed behaves as "absent" (no owner channel is reachable;
the runtime is production unless AGOS_ENV names a non-production environment).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import contextvars
import os
from types import MappingProxyType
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


# ---- freeze (directive 5, §1.1) ----------------------------------------------------------------------------------
# app/boot.py ends with freeze(). Until then the interfaces below are installed by the modules that own them; after
# it every install_* and register_* raises RuntimeError("ports frozen") and writes the audit event
# ports_frozen_install, and every accessor hands out the object recorded at the freeze: a replacement made through
# the module attribute (ports._VAULT = fake, ports._POLICIES[...] = fake) is compared by id, audited once as
# ports_tampered, and not used. This is the treatment of D-0088 (a decision name re-bound: detected, then refused)
# applied to the injection surface of phase 0. One late install is accepted: app/main.py, the entry point, imports
# app/boot.py first, so its run table arrives after the freeze; it is accepted once while none is installed, then
# frozen (install_run_table). Limit, said plainly: code in the process can still rewrite _FROZEN itself; the freeze
# closes the public install surface and makes a swap of an installed object visible, it is not a sandbox (D-0088).
_FROZEN: dict | None = None


def frozen() -> bool:
    return _FROZEN is not None


def freeze() -> None:
    """Record every installed interface and registry and refuse any later install (idempotent)."""
    global _FROZEN
    if _FROZEN is not None:
        return
    _FROZEN = {"key_authority": _KEY_AUTHORITY, "vault": _VAULT, "owner_channel": _OWNER_CHANNEL,
               "run_table": _RUN_TABLE, "builtin_tools": _BUILTIN_TOOLS, "owner_action_caller": _OWNER_ACTION_GLOBALS,
               "policies": dict(_POLICIES), "approval_kinds": dict(_APPROVAL_KINDS), "tool_sources": dict(_TOOL_SOURCES)}


def _audit(event: str, detail: str) -> None:
    try:
        from . import tool_registry  # noqa: PLC0415  CORE -> CORE, at call time
        tool_registry.audit(event, "", "system", detail, run_id="")
    except Exception:  # noqa: BLE001  the refusal stands even when the audit cannot be written
        pass


def _refuse_if_frozen(what: str, name: str = "") -> None:
    if _FROZEN is None:
        return
    _audit("ports_frozen_install", f"{what}({name})" if name else what)
    raise RuntimeError("ports frozen")


_TAMPER_SEEN: set = set()


def _tampered(port: str) -> None:
    if port not in _TAMPER_SEEN:
        _TAMPER_SEEN.add(port)
        _audit("ports_tampered", f"{port}: the installed object is not the one recorded at the freeze")


def _frozen_port(port: str, current):
    if _FROZEN is None:
        return current
    rec = _FROZEN[port]
    if current is not rec:
        _tampered(port)
    return rec


def _frozen_entry(registry: str, current: dict, name: str):
    if _FROZEN is None:
        return current.get(name)
    rec = _FROZEN[registry].get(name)
    if current.get(name) is not rec:
        _tampered(f"{registry}[{name}]")
    return rec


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
    _refuse_if_frozen("register_policy", name)
    _POLICIES[name] = fn


def policy(name: str):
    """The registered rule of ``name``, or None (nobody registered it: the caller refuses). Frozen: the rule
    recorded at the freeze (a rule planted in _POLICIES afterwards is audited and not used)."""
    return _frozen_entry("policies", _POLICIES, name)


# ---- approval kinds -----------------------------------------------------------------------------------------------
# An approval kind whose payload is checked by a module outside the orchestrator set (account.register -> accounts,
# browser.session_read -> browser_sessions, tool.promote -> toolsmith, whatsapp.send -> whatsapp) registers its
# handlers here when that module is imported (All-hand-apps imports it at start-up, app/boot.py). approvals.py never
# imports it. Fail closed: a kind nobody registered is refused by approvals.create (ApprovalError
# "kind_not_installed"), and a stopped account.register whose outcome reader is absent is recovered as in_doubt.
_APPROVAL_KINDS: dict = {}
_APPROVAL_HOOKS = ("validate", "title", "outcome", "mark_in_doubt")


def register_approval_kind(kind: str, **hooks) -> None:
    """Install the handlers of approval ``kind``. ``validate(payload) -> payload`` is required; ``title(payload)``,
    ``outcome(op_id)`` and ``mark_in_doubt(op_id, why)`` are optional. Only a kind of approvals.KINDS is accepted."""
    from . import approvals  # noqa: PLC0415  CORE -> CORE
    if kind not in approvals.KINDS:
        raise ValueError(f"unknown approval kind: {kind!r}")
    unknown = set(hooks) - set(_APPROVAL_HOOKS)
    if unknown:
        raise ValueError(f"unknown approval hooks: {sorted(unknown)}")
    if not callable(hooks.get("validate")):
        raise TypeError("an approval kind needs a callable validate")
    for k, fn in hooks.items():
        if not callable(fn):
            raise TypeError(f"approval hook {k} must be callable")
    _refuse_if_frozen("register_approval_kind", kind)
    _APPROVAL_KINDS[kind] = dict(hooks)


def approval_kind(kind: str) -> dict | None:
    """The registered handlers of ``kind``, or None (nobody registered it: the caller refuses)."""
    return _frozen_entry("approval_kinds", _APPROVAL_KINDS, kind)


# ---- KeyAuthority -------------------------------------------------------------------------------------------------
# app/key_authority.py (All-hand-apps) installs itself here at import. The orchestrator signs and verifies receipts,
# seals and policies only through key_authority(). Nothing installed: every call raises KeyAuthorityError, so a
# durable receipt is never written or accepted unsigned (receipts.signer answers ReceiptUnavailable), and a keyed
# effects ledger refuses rather than run unkeyed. The three pure pieces the orchestrator also needs on its own (the
# canonical JSON, the environment name bound into every seal, the local HMAC signer) live here; app/key_authority.py
# re-exports them unchanged.
class KeyAuthorityError(Exception):
    """The key authority cannot do it (absent, refused, unreachable). app/key_authority.py's is a subclass."""


def canon(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str).encode()


def env_name() -> str:
    """The environment name bound into every AAD. AGOS_KEY_AAD_ENV pins it on its own: a server that ran with AGOS_ENV
    unset wrote AAD "dev"; when it now sets AGOS_ENV=production (review 2026-12-29: production must be explicit) it
    keeps AGOS_KEY_AAD_ENV=dev so existing ciphertexts still open (scripts/deploy.sh says so before it changes anything)."""
    return (os.environ.get("AGOS_KEY_AAD_ENV", "").strip() or os.environ.get("AGOS_ENV", "dev").strip() or "dev")


class LocalIntegrity:
    """Legacy: HMAC-SHA256 under a key derived from the KEK. Same tags as before this module (hex)."""
    name = "legacy-kek"

    def __init__(self, key: bytes):
        self._k = key

    def mac(self, msg: bytes) -> str:
        return hmac.new(self._k, msg, hashlib.sha256).hexdigest()

    def verify(self, msg: bytes, tag: str) -> bool:
        return hmac.compare_digest(str(tag or ""), self.mac(msg))

    def key_id(self) -> str:
        return self.name


class _NoKeyAuthority:
    def __getattr__(self, attr):
        raise KeyAuthorityError("kms_not_configured")


_NO_KEY_AUTHORITY = _NoKeyAuthority()
_KEY_AUTHORITY = None


def install_key_authority(ka) -> None:
    global _KEY_AUTHORITY
    if ka is not None and not all(callable(getattr(ka, n, None)) for n in ("integrity", "external", "domain_key")):
        raise TypeError("the key authority must implement integrity, external and domain_key")
    _refuse_if_frozen("install_key_authority")
    _KEY_AUTHORITY = ka


def key_authority():
    ka = _frozen_port("key_authority", _KEY_AUTHORITY)
    return ka if ka is not None else _NO_KEY_AUTHORITY


# ---- Vault --------------------------------------------------------------------------------------------------------
# app/vault.py (All-hand-apps) installs itself here at import. The orchestrator reads secrets, redacts the values the
# vault handled and derives subkeys only through vault(). Nothing installed: the vault is absent, which is what the
# code already handled as "vault off" (no value is known, so nothing to redact; read None; exists False; put and
# subkey raise VaultError, so a keyed ledger refuses rather than run unkeyed).
class VaultError(Exception):
    """The vault cannot do it (absent, refused, unreachable). app/vault.py's VaultError is a subclass."""


@runtime_checkable
class Vault(Protocol):
    def redact(self, text): ...

    def read(self, name: str, principal: str, purpose: str) -> str | None: ...

    def exists(self, name: str) -> bool: ...

    def put(self, name: str, value: str, actor: str = "owner", **kw): ...

    def subkey(self, info: bytes) -> bytes: ...


class _NoVault:
    def redact(self, text):
        return text  # no vault in this process: it handled no value

    def read(self, name, principal, purpose):
        return None

    def exists(self, name):
        return False

    def put(self, name, value, actor="owner", **kw):
        raise VaultError("no vault installed")

    def subkey(self, info):
        raise VaultError("no vault installed")


_NO_VAULT = _NoVault()
_VAULT = None


def install_vault(v) -> None:
    global _VAULT
    if v is not None and not all(callable(getattr(v, n, None)) for n in ("redact", "read", "exists", "put", "subkey")):
        raise TypeError("the vault must implement redact, read, exists, put and subkey")
    _refuse_if_frozen("install_vault")
    _VAULT = v


def vault():
    v = _frozen_port("vault", _VAULT)
    return v if v is not None else _NO_VAULT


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
    _refuse_if_frozen("install_owner_action_caller")
    _OWNER_ACTION_GLOBALS = module_globals


def owner_action_caller() -> dict | None:
    return _frozen_port("owner_action_caller", _OWNER_ACTION_GLOBALS)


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
    _refuse_if_frozen("install_owner_channel")
    _OWNER_CHANNEL = channel


def owner_channel() -> OwnerChannel | None:
    return _frozen_port("owner_channel", _OWNER_CHANNEL)


def owner_reachable() -> bool:
    """True only when an installed channel is enabled and linked to the owner. No channel: False (ask_owner is not
    offered at all, as before when Telegram was off)."""
    ch = owner_channel()
    if ch is None:
        return False
    try:
        return bool(ch.enabled()) and bool(ch.link())
    except Exception:  # noqa: BLE001  a broken channel is an absent channel
        return False


# ---- RunTable -----------------------------------------------------------------------------------------------------
# The live runs of the service (RUNS, TASKS, the concurrency cap, launch of a resumed run) belong to its entry point,
# app/main.py (All-hand-apps), which installs itself here at import. The auto-resumer (app/resumer.py) reads them only
# through run_table(). Nothing installed: the resumer starts nothing (fail closed) and says why in its status.
RUN_TABLE_ATTRS = ("RUNS", "TASKS", "MAX_CONCURRENT_RUNS", "_running", "_resumable", "RunRequest", "launch",
                   "ContinuationTaken")
_RUN_TABLE = None


def install_run_table(table) -> None:
    """Install the service's run table (an object with every name of RUN_TABLE_ATTRS), or None to remove it."""
    global _RUN_TABLE
    if table is not None:
        missing = [a for a in RUN_TABLE_ATTRS if not hasattr(table, a)]
        if missing:
            raise TypeError(f"run table lacks {missing}")
    if _FROZEN is not None and table is not None and _FROZEN["run_table"] is None and _RUN_TABLE is None:
        # the one late install: app/main.py (the entry point) imports app/boot.py first, so its run table comes
        # after the freeze. Accepted once, while none is installed, then frozen like the rest (as
        # install_owner_action_caller: a second install is refused)
        _RUN_TABLE = table
        _FROZEN["run_table"] = table
        return
    _refuse_if_frozen("install_run_table")
    _RUN_TABLE = table


def run_table():
    """The installed run table, or None (nothing installed: no run is started)."""
    return _frozen_port("run_table", _RUN_TABLE)


# ---- ToolSource ---------------------------------------------------------------------------------------------------
# The tools that do not ship with the orchestrator come from three sources outside it: MCP servers (app/mcp_client.py),
# promoted generated tools (app/toolsmith.py) and discovered tools (app/tool_loader.py). Each installs itself here at
# import (app/boot.py); tool_registry and tool_contract never import them. Fail closed: a source nobody installed adds
# no tool, admits no tool (listed answers why not), and executes nothing.
TOOL_SOURCES = ("mcp", "generated", "discovered")  # the order in which their tools are offered (unchanged)
_TOOL_SOURCE_HOOKS = {"registered_tools", "execute", "listed", "timeout_s"}
_TOOL_SOURCES: dict = {}


def register_tool_source(kind: str, **hooks) -> None:
    """Install source ``kind`` of TOOL_SOURCES. ``registered_tools() -> list`` and ``execute(spec, args) -> str`` are
    required; ``listed(spec) -> dict | None`` (runtime admission) and ``timeout_s() -> float`` are optional."""
    if kind not in TOOL_SOURCES:
        raise ValueError(f"unknown tool source: {kind!r}")
    unknown = set(hooks) - _TOOL_SOURCE_HOOKS
    if unknown:
        raise ValueError(f"unknown tool source hooks: {sorted(unknown)}")
    for k in ("registered_tools", "execute"):
        if not callable(hooks.get(k)):
            raise TypeError(f"a tool source needs a callable {k}")
    for k, fn in hooks.items():
        if not callable(fn):
            raise TypeError(f"tool source hook {k} must be callable")
    _refuse_if_frozen("register_tool_source", kind)
    _TOOL_SOURCES[kind] = dict(hooks)


def tool_source(kind: str) -> dict | None:
    """The installed hooks of source ``kind``, or None (nothing installed: no tool of it exists or runs)."""
    return _frozen_entry("tool_sources", _TOOL_SOURCES, kind)


# ---- workspace of the current run ---------------------------------------------------------------------------------
# The name of the workspace the tools of the current run use. Moved from app/sandbox.py unchanged (same name, same
# default): app/sandbox.py re-exports this very object, so setting either name sets the same variable. The registry
# carries it into an approved call without importing the sandbox.
WORKSPACE: contextvars.ContextVar[str] = contextvars.ContextVar("sandbox_workspace", default="adhoc")


# ---- BuiltinTools ---------------------------------------------------------------------------------------------------
# The builtin tools (app/tools.py: search, page reads, the calculator, the sandbox, ...) live outside the orchestrator
# set. Their fixed vocabulary, which the orchestrator parses or sets, lives here and app/tools.py re-exports these very
# objects: the marks of a builtin's text output, the execution and network tool names, the gateway error, and the goal
# that searches are checked against (moved unchanged). Everything else is reached through builtin_tools(), which
# app/tools.py installs at import (an explicit adapter: each name is read from app/tools.py at call time, so a
# monkeypatched attribute there is what the orchestrator sees). Nothing installed: no builtin exists or runs, nothing is
# allowed to execute, no address is public, a loosening of the tool policy is refused (local code is assumed to run),
# and every helper raises BuiltinToolsUnavailable.
PAGE_MARK = "[الصفحة: "
READ_MARK = "[قُرئت: "
EXEC_TOOLS = ("run_python", "run_shell", "write_file", "read_file")
NET_TOOLS = ("web_search", "fetch_url", "research_sources", "world_bank")
SEARCH_GOAL: contextvars.ContextVar[str] = contextvars.ContextVar("agos_search_goal", default="")


class NotThroughGateway(RuntimeError):
    """A builtin tool was asked to run outside the tool registry's gateway (tool_registry.execute / call_data)."""


class BuiltinToolsUnavailable(RuntimeError):
    """app/tools.py is not installed (ports.install_builtin_tools)."""


BUILTIN_TOOLS_ATTRS = ("TOOLS", "DATA", "BROWSER_STATS", "call_builtin", "local_exec_enabled", "exec_allowed",
                       "fetch_meta", "search_meta", "_resolve_public", "_result_line", "_clip", "excerpt",
                       "_calc_eval")


class _NoBuiltinTools:
    __slots__ = ()
    TOOLS = MappingProxyType({})
    DATA = MappingProxyType({})

    @property
    def BROWSER_STATS(self) -> dict:
        return {}

    async def call_builtin(self, name, args) -> str:
        return f"خطأ: الأدوات المدمجة غير مثبّتة؛ لم يُنفَّذ '{name}'."

    def local_exec_enabled(self) -> bool:
        return True  # fail closed: assume untrusted code runs as this uid, so only tightenings are honoured

    def exec_allowed(self, tool, can_exec) -> bool:
        return False

    def fetch_meta(self, result, asked="") -> dict:
        return {}

    def search_meta(self, result) -> dict:
        return {}

    def _resolve_public(self, host):
        return None  # no address is public

    def _calc_eval(self, node, env):
        raise ValueError("builtin tools not installed")  # the caller treats it as "no exact value"

    def _unavailable(self, *a, **k):
        raise BuiltinToolsUnavailable("builtin tools not installed")

    _result_line = _clip = excerpt = _unavailable


_NO_BUILTIN_TOOLS = _NoBuiltinTools()
_BUILTIN_TOOLS = None


def install_builtin_tools(bt) -> None:
    """Install the builtin tools (an object with every name of BUILTIN_TOOLS_ATTRS), or None to remove them."""
    global _BUILTIN_TOOLS
    if bt is not None:
        missing = [a for a in BUILTIN_TOOLS_ATTRS if not hasattr(bt, a)]
        if missing:
            raise TypeError(f"builtin tools lack {missing}")
    _refuse_if_frozen("install_builtin_tools")
    _BUILTIN_TOOLS = bt


def builtin_tools():
    """The installed builtin tools, or the fail-closed default."""
    bt = _frozen_port("builtin_tools", _BUILTIN_TOOLS)
    return bt if bt is not None else _NO_BUILTIN_TOOLS
