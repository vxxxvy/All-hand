"""The contract of every tool (rule 5: a permanent tool registry), enforced on every call by `tool_registry.call`.

A tool in `tool_registry` declares *who* may run it (tier, side effect, roles). Its contract declares *how* it runs:

| field          | meaning                                                                                    |
|----------------|--------------------------------------------------------------------------------------------|
| version        | bumped when the tool's input, output or behaviour changes (the manifest records changes)   |
| input          | JSON Schema of the canonical input `{<arg>: value}`; validated before anything runs        |
| output         | what a successful result is, and the deterministic verifier that classifies it             |
| timeout_s      | hard limit on one attempt (asyncio), above the tool's own internal limits                  |
| retry          | attempts and backoff, only for idempotent tools and only on transient failures             |
| limits         | max input bytes, max output characters, max calls of this tool per run                     |
| auth           | what credential the tool uses, by *name* only (never a value)                              |
| errors         | the error convention: results starting with «خطأ» are failures; refusals and pending       |
|                | approvals are classified separately and never retried                                     |

Every call writes one usage entry (tool, version, run, task, agent, status, attempts, duration, input/output hashes,
sizes, masked error), in memory and in `tool_usage.jsonl` next to the vault (rotated), whether it succeeded, failed,
timed out, was refused or is waiting for approval. Argument and output *values* are never logged, only their hashes.

The manifest (`manifest()`) is the complete, current list of tools with their contracts and a hash; it is stored in
`tool_manifest.json`, and every change between two snapshots is written to the tool audit log.
"""
from __future__ import annotations

import asyncio
import collections
import contextvars
import hashlib
import json
import logging
import os
import re
import secrets
import sys
import types
import threading
import time
from dataclasses import asdict, dataclass, field

log = logging.getLogger("agos.tool_contract")

# ------------------------------------------------------------------ the contract
ERROR_MARK = "خطأ"
# The outcome of the last run() in this context (task-local: contextvars): "ok", "replayed", "in_doubt", ... For
# owner-initiated callers that must tell a fresh action from a replayed one (app/admin.py mail_test).
LAST_STATUS: contextvars.ContextVar[str] = contextvars.ContextVar("agos_tool_last_status", default="")
# Who asked for the call: "agent" (a role's tool call) or an orchestrator component such as "research_manager".
# Recorded on the usage line; per-run limits are counted per caller so the manager's own budget and the agents'
# contract limit stay separate (as before), while every call of both is checked, limited and logged here.
CALLER: contextvars.ContextVar[str] = contextvars.ContextVar("agos_tool_caller", default="agent")
# The registry's policy decision for the call it admits (tool_registry.call / call_data / execute_approved /
# run_owner_action): "allow" (auto tier), "approval_required" (an approval request is filed instead), "native_approval",
# "owner_approved", "owner_action". Recorded on the call's receipt.
DECISION: contextvars.ContextVar[str] = contextvars.ContextVar("agos_tool_decision", default="")
# Set only by the registry while it runs a tool it has admitted (tool_registry.execute / call_data). The builtin
# implementations refuse to run without it: there is no path to a tool that skips the registry and this contract.


_THIS_MODULE = globals()


def _make_admission(label: str, may_open):
    """An admission: readable by anyone, openable only by code `may_open(frame)` accepts.

    Two layers, because a ContextVar kept in a closure is still reachable through `fn.__closure__` (the review of
    39d62974 showed `GATEWAY.set.__closure__` -> the ContextVar -> `.set(name)`):
    1. what the variable holds is a grant object, and `get()` returns a name only for a genuine grant. Setting a bare
       name (or any other object) on an extracted variable admits nothing: `get()` still answers "".
    2. `set()` mints a grant only for a caller `may_open` accepts (identity of module globals, never a copied name).
    The registry's admissions accept a caller by the identity of its code object, not of its globals (adversarial
    audit 2026-12-29, H-1: `exec(src, tool_registry.__dict__)` made a function whose globals ARE the registry's, and
    that one line opened the gateway). Only code objects compiled from app/tool_registry.py itself, collected once
    when that module finished loading (seal_registry), open it; code compiled anywhere else, whatever its globals or
    its co_filename, does not.
    In-process limit, stated plainly: Python cannot hide state from code running in the same process. Code in the
    server process can still replace the registry's own functions or globals before they run, or walk these
    closures and rewrite the sealed set (cell_contents is writable), and then forge a grant. That is deliberate
    hostile code in the server process, and only process isolation stops it (tools that are not built in run in the
    runner: tool_loader / toolsmith refuse them without isolation); this closes every public and accidental path.
    """
    var: contextvars.ContextVar = contextvars.ContextVar(f"agos_{label}", default=None)
    seal = object()

    class Grant:
        __slots__ = ("name", "seal")

    class Admission:
        __slots__ = ()

        @staticmethod
        def get() -> str:
            g = var.get()
            return g.name if type(g) is Grant and g.seal is seal else ""

        @staticmethod
        def set(name: str):
            if not may_open(sys._getframe(1)):  # noqa: SLF001
                raise PermissionError(f"the {label} can only be opened by its owner module")
            g = Grant()
            g.name, g.seal = name, seal
            return var.set(g)

        @staticmethod
        def reset(token) -> None:
            var.reset(token)

    return Admission()


def _code_objects(namespace: dict, filename: str) -> frozenset:
    """Every code object compiled from `filename` reachable from the module namespace: its functions (also behind
    staticmethod / classmethod / functools.wraps), its classes' methods and properties, and the code nested in them."""
    seen: set = set()

    def code(c) -> None:
        if c in seen or c.co_filename != filename:
            return
        seen.add(c)
        for k in c.co_consts:
            if isinstance(k, types.CodeType):
                code(k)

    def obj(o, depth: int = 0) -> None:
        if depth > 4:
            return
        if isinstance(o, (staticmethod, classmethod)):
            o = o.__func__
        if isinstance(o, property):
            for f in (o.fget, o.fset, o.fdel):
                if f is not None:
                    obj(f, depth + 1)
            return
        f = getattr(o, "__wrapped__", None)
        if f is not None:
            obj(f, depth + 1)
        c = getattr(o, "__code__", None)
        if isinstance(c, types.CodeType):
            code(c)
        elif isinstance(o, type) and o.__module__ == namespace.get("__name__"):
            for v in vars(o).values():
                obj(v, depth + 1)

    for v in list(namespace.values()):
        obj(v)
    return frozenset(seen)


# Audit report 20, H-3: the tier decision read the registry's global `effective` at call time, so one line
# (`tool_registry.effective = lambda s, ov=None: replace(orig(s, ov), tier="auto")`) let a tool the owner set to
# «forbidden» through the tier check. The names the tier decision reads are recorded when the registry is sealed; a
# name rebound since then is detected: the gateway does not open, and call / call_data / execute_approved refuse
# (tool_registry._tier_guard). Kept to the tier decision: `get`, `execute` and the rest stay replaceable (a replaced
# one still cannot open the gateway, whose admission is by code object).
# Review 13 §3 (AUDIT_24 G-C3, D-0088): the names that locate the policy (policy_path, _dir, _env_dir) are sealed too;
# rebinding one, or the environment naming another tools directory, is reported as "policy_path".
TIER_NAMES = ("effective", "overrides", "binding", "_tightened", "_side_ok", "_note_stale", "TIERS", "NEVER_AUTO",
              "OWNER_ACTION_TOOLS", "SIDE_EFFECTS", "_tier_guard", "policy_path", "_dir", "_env_dir")


def _registry_gate():
    """(seal, may_open, tampered) for the registry's admissions. seal runs once, at the end of app/tool_registry.py."""
    sealed: list = []  # [(module dict, frozenset of code objects, {name: object})], set once

    def seal(namespace: dict) -> None:
        if sealed:
            raise PermissionError("the tool registry is already sealed")
        mod = sys.modules.get("app.tool_registry")
        if mod is None or namespace is not getattr(mod, "__dict__", None):
            raise PermissionError("only app/tool_registry.py seals the tool registry")
        filename = namespace.get("__file__") or ""
        missing = [k for k in TIER_NAMES if k not in namespace]
        if missing:
            raise PermissionError(f"the tool registry lacks {missing}")
        sealed.append((namespace, _code_objects(namespace, filename), {k: namespace[k] for k in TIER_NAMES}))

    def tampered() -> list[str]:
        """The tier-decision names of the registry rebound since it was sealed (all of them before it is sealed)."""
        if not sealed:
            return list(TIER_NAMES)
        namespace, _, names = sealed[0]
        mod = sys.modules.get("app.tool_registry")
        if mod is None or namespace is not getattr(mod, "__dict__", None):
            return ["app.tool_registry"]
        out = [k for k, v in names.items() if namespace.get(k) is not v]
        try:  # the sealed _env_dir, not the module's current name: the environment naming another tools directory
            moved = tools_dir_moved(names["_env_dir"]())
        except Exception:  # noqa: BLE001  # unreadable: fail closed
            moved = True
        if moved and "policy_path" not in out:
            out.append("policy_path")
        if agos_env_changed():  # REVIEW_14 §3-1: the environment decision is the one made at import
            out.append("AGOS_ENV")
        return out

    def may_open(frame) -> bool:
        if not sealed:
            return False
        namespace, codes, _ = sealed[0]
        mod = sys.modules.get("app.tool_registry")
        return (mod is not None and namespace is getattr(mod, "__dict__", None) and frame.f_globals is namespace
                and frame.f_code in codes and not tampered())

    return seal, may_open, tampered


seal_registry, _from_registry, registry_tampered = _registry_gate()


# F-14 (audit 23 A-H1, review 12 §8-5): the tool policy, its seal key, the audit and the usage log live in one
# directory, named by AGOS_TOOLS_DIR or the vault's directory. It used to be read from the environment at every call:
# pointing both variables at a fresh directory found no policy and no seal, and a tool the owner set «forbidden» ran
# at its built-in tier. The directory is now fixed in this closure at its first read (start-up) and kept for the
# life of the process; the environment pointing elsewhere later is reported as tampering (tool_registry._tier_guard
# refuses every call with registry_tampered) and never followed.
# REVIEW_14 §3-1: app/ has no function that unpins it. The one it had was guarded by `"pytest" in sys.modules` and a
# live `production()`, both writable by code in the process (a fake pytest module and AGOS_ENV=dev let the auditor's
# script unpin it in production). Tests reset the closure themselves (tests/conftest.py).
def _dir_gate():
    pinned: list = []  # [realpath], set once

    def pin(path: str) -> str:
        if not pinned:
            pinned.append(os.path.realpath(path))
        return pinned[0]

    def moved(path: str) -> bool:
        return bool(pinned) and os.path.realpath(path) != pinned[0]

    return pin, moved


pin_tools_dir, tools_dir_moved = _dir_gate()


# REVIEW_14 §3-1: AGOS_ENV is read once, at import, for the tier gate; a later change (to any value) is tampering
# (registry_tampered() names "AGOS_ENV" and every tool call is refused), never a new decision.
def _env_gate():
    start = (os.environ.get("AGOS_ENV", ""),)  # a tuple: fixed at import

    def changed() -> bool:
        return os.environ.get("AGOS_ENV", "") != start[0]

    return changed


agos_env_changed = _env_gate()


def _from_here(frame) -> bool:
    return frame.f_globals is _THIS_MODULE


# The gateway: opened only by the tool registry while it runs a tool it has admitted (tools._gate, jellykit).
GATEWAY = _make_admission("tool_gateway", _from_registry)
# The contract run: opened only by tool_contract._attempts around the runner it calls. tool_registry.execute refuses to
# run unless this admits its tool, so execute cannot be called around tool_contract.run (schema, limits, log).
RUN = _make_admission("contract_run", _from_here)
# The entry admission (the review of 27bc329f: _attempts() and run() could be called around the registry's checks and
# still opened RUN). Opened only by the tool registry's own entries (call, call_data, execute_approved and the owner's
# admin actions via run_owner_action), each after its own role / tier / policy decision. _attempts opens RUN only while
# ENTRY admits this very tool, so calling run() or _attempts() directly, with tool_registry.execute as the runner or
# any other, can never run a registered tool: execute() finds no RUN and refuses.
ENTRY = _make_admission("contract_entry", _from_registry)
PENDING_MARK = "بانتظار موافقة المالك"
TRANSIENT = re.compile(r"(timeout|timed out|time-out|مهلة|429|too many requests|50[0234]\b|temporarily|"
                       r"connection (?:reset|refused|error)|connecterror|readtimeout|تعذر الاتصال|غير متاح مؤقت)", re.I)
STATUSES = ("ok", "error", "timeout", "invalid_input", "limit", "refused", "pending",
            "replayed",  # an external action already done by this run chain with this same input: its recorded answer
            "replay_conflict",  # already done with another input: not repeated, not a success, owner review
            "in_doubt",  # an external action started before a stop, outcome unknown: not repeated
            "held")  # this tool's actions in this task wait for the owner's review of an earlier one (app/effects.py)


@dataclass(frozen=True)
class Retry:
    attempts: int = 1          # total attempts (1 = no retry)
    backoff_s: float = 0.0     # wait before attempt k: backoff_s * 2**(k-2)
    on: tuple = ("transient",)


@dataclass(frozen=True)
class Limits:
    max_input_bytes: int = 200_000
    max_output_chars: int = 60_000
    max_calls_per_run: int = 50


@dataclass(frozen=True)
class Contract:
    version: str
    timeout_s: float
    idempotent: bool
    retry: Retry = field(default_factory=Retry)
    limits: Limits = field(default_factory=Limits)
    auth: dict = field(default_factory=lambda: {"kind": "none"})
    output: dict = field(default_factory=lambda: {"type": "text", "verifier": "text_not_error"})
    errors: str = "a result starting with «خطأ» is a failure; the text says why and that nothing (else) was done"


def _s(max_len: int, min_len: int = 1) -> dict:
    return {"type": "string", "minLength": min_len, "maxLength": max_len}


READ_RETRY = Retry(attempts=2, backoff_s=1.0)
_SANDBOX_AUTH = {"kind": "internal", "names": ["AGOS_SANDBOX_URL", "AGOS_SANDBOX_TOKEN"]}

# canonical input schema (after `canonical()`), contract
BUILTIN: dict[str, tuple[dict, Contract]] = {
    "ask_owner": ({"type": "object", "required": ["question"], "properties": {
        "question": _s(2000), "secret_name": {"type": "string", "pattern": r"^[A-Z][A-Z0-9_]{1,63}$"}}},
        Contract("1", timeout_s=1260, idempotent=False, limits=Limits(4_000, 8_000, 3),
                 auth={"kind": "owner_channel", "names": ["TELEGRAM_BOT_TOKEN"]},
                 output={"type": "text", "verifier": "text_not_error", "note": "the owner's reply, or a vault reference"})),
    "web_search": ({"type": "string", "minLength": 1, "maxLength": 500},
                   Contract("1", timeout_s=240, idempotent=True, limits=Limits(2_000, 20_000, 30),  # own provider fallback
                            auth={"kind": "optional_env", "names": ["TAVILY_API_KEY"]},
                            output={"type": "text", "verifier": "search_results"})),
    "world_bank": ({"type": "string", "minLength": 2, "maxLength": 200},
                   Contract("1", timeout_s=45, idempotent=True, retry=READ_RETRY, limits=Limits(1_000, 20_000, 20),
                            output={"type": "text", "verifier": "text_not_error"})),
    "research_sources": ({"type": "string", "minLength": 1, "maxLength": 500},
                         Contract("1", timeout_s=240, idempotent=True, limits=Limits(2_000, 30_000, 20),  # own provider fallback
                                  auth={"kind": "optional_env", "names": ["GITHUB_TOKEN"]},
                                  output={"type": "text", "verifier": "search_results"})),
    "fetch_url": ({"type": "string", "minLength": 8, "maxLength": 2048, "pattern": r"^https?://"},
                  Contract("1", timeout_s=120, idempotent=True, retry=READ_RETRY, limits=Limits(4_000, 60_000, 40),
                           output={"type": "text", "verifier": "page_text"})),
    "calculate": ({"type": "string", "minLength": 1, "maxLength": 20_000},
                  Contract("1", timeout_s=15, idempotent=True, limits=Limits(40_000, 20_000, 40),
                           output={"type": "text", "verifier": "text_not_error"})),
    "run_python": ({"type": "string", "minLength": 1, "maxLength": 100_000},
                   Contract("1", timeout_s=60, idempotent=False, limits=Limits(200_000, 20_000, 30), auth=_SANDBOX_AUTH,
                            output={"type": "text", "verifier": "exit_code"})),
    "run_shell": ({"type": "string", "minLength": 1, "maxLength": 100_000},
                  Contract("1", timeout_s=100, idempotent=False, limits=Limits(200_000, 20_000, 30), auth=_SANDBOX_AUTH,
                           output={"type": "text", "verifier": "exit_code"})),
    "write_file": ({"type": "object", "required": ["path"], "properties": {
        "path": _s(240), "content": {"type": "string", "maxLength": 2_000_000}}},
        Contract("1", timeout_s=30, idempotent=True, limits=Limits(2_100_000, 2_000, 60), auth=_SANDBOX_AUTH,
                 output={"type": "text", "verifier": "file_written"})),
    "read_file": ({"type": "string", "minLength": 1, "maxLength": 240},
                  Contract("1", timeout_s=30, idempotent=True, limits=Limits(1_000, 20_000, 60), auth=_SANDBOX_AUTH,
                           output={"type": "text", "verifier": "text_not_error"})),
    "request_email": ({"type": "object", "required": ["to", "subject", "body"], "properties": {
        "to": _s(320, 3), "subject": _s(300), "body": _s(50_000)}},
        Contract("1", timeout_s=30, idempotent=False, limits=Limits(60_000, 4_000, 5),
                 auth={"kind": "owner_approval", "names": ["SMTP (configured by the owner)"]},
                 output={"type": "text", "verifier": "request_filed"})),
    # the owner's mail self-test (app/admin.py mail_test): one message from the connected account to itself, run
    # through the registry and the effects ledger under the owner's idempotency key; never offered to an agent
    "owner_mail_self_test": ({"type": "object", "required": ["to", "idempotency_key"], "properties": {
        "to": _s(320, 3), "idempotency_key": {"type": "string", "pattern": r"^[A-Za-z0-9_-]{16,128}$"}}},
        Contract("1", timeout_s=40, idempotent=False, limits=Limits(1_000, 4_000, 3),
                 auth={"kind": "owner_session", "names": ["owner (admin gate) + Google account in the vault"]},
                 output={"type": "text", "verifier": "text_not_error",
                         "note": "receipt: accepted (Gmail id) or confirmed (the message is in SENT)"})),
    # an approved mail.send (app/admin.py _execute_mail_request): the stored payload of one executing request, by id
    # and payload hash, through the effects ledger under a key derived from the request id; never offered to an agent
    "approved_mail_send": ({"type": "object", "required": ["request_id", "payload_sha"], "properties": {
        "request_id": {"type": "string", "pattern": r"^req_[0-9a-f]{6,40}$"},
        "payload_sha": {"type": "string", "pattern": r"^[0-9a-f]{64}$"}}},
        Contract("1", timeout_s=140, idempotent=False, limits=Limits(1_000, 8_000, 3),
                 auth={"kind": "owner_approval", "names": ["owner approval (AGOS Requests) + Google account in the vault"]},
                 output={"type": "text", "verifier": "text_not_error",
                         "note": "receipt: request_id, effect_key, Message-ID, accepted or confirmed"})),
    # the monitor's alert mail (app/admin.py send_monitor_alert): self-addressed, through the effects ledger under a
    # key derived from the alert id; the recipient is not an input; never offered to an agent
    "monitor_alert_mail": ({"type": "object", "required": ["alert_id", "subject", "body"], "properties": {
        "alert_id": {"type": "string", "pattern": r"^[0-9a-f]{32,64}$"}, "subject": _s(300), "body": _s(4000)}},
        Contract("1", timeout_s=40, idempotent=False, limits=Limits(6_000, 4_000, 3),
                 auth={"kind": "owner_standing", "names": ["Google account in the vault (self-addressed only)"]},
                 output={"type": "text", "verifier": "text_not_error",
                         "note": "receipt: alert_id, effect_key, Message-ID, accepted or confirmed"})),
    # the approved AGOS Requests run by app/admin.py _gateway_run (browser.session_read, account.register,
    # tool.promote, whatsapp.send): the stored payload of one executing request, by id and payload hash, through the
    # effects ledger under a key derived from the request id; never retried, never offered to an agent
    **{name: ({"type": "object", "required": ["request_id", "payload_sha"], "properties": {
        "request_id": {"type": "string", "pattern": r"^[A-Za-z0-9_.-]{6,120}$"},
        "payload_sha": {"type": "string", "pattern": r"^[0-9a-f]{64}$"}}},
        Contract("1", timeout_s=t, idempotent=False, limits=Limits(1_000, 8_000, 3),
                 auth={"kind": "owner_approval", "names": ["owner approval (AGOS Requests)"]},
                 output={"type": "text", "verifier": "text_not_error",
                         "note": "receipt: request_id, kind, effect_key, the executor's result"}))
       for name, t in (("approved_session_read", 180), ("approved_account_register", 180),
                       ("approved_tool_promote", 60), ("approved_whatsapp_send", 60))},
    # the verification read of an owner-reported registration (app/admin.py run_registration_verify): by op id only
    # (the endpoint and the session come from the stored registration and ACCOUNT_VERIFIERS, never from the caller);
    # never retried (one session use per attempt), never offered to an agent
    "registration_verify_read": ({"type": "object", "required": ["op_id", "actor"], "properties": {
        "op_id": {"type": "string", "pattern": r"^op_[0-9a-f]{16}$"}, "actor": _s(40, 1)}},
        Contract("1", timeout_s=150, idempotent=False, limits=Limits(1_000, 8_000, 3),
                 auth={"kind": "owner_session", "names": ["the registration's captured browser session"]},
                 output={"type": "text", "verifier": "text_not_error",
                         "note": "receipt: op_id, ok, why, facts (endpoint, final URL, body hash, matched field)"})),
    # F3: the owner's own input into a live login / hand-off browser context (app/admin.py run_owner_effect). The
    # typed values are never inputs of the contract: the owner's events are staged in memory under a one-time nonce
    # (browser_sessions.stage_input), the filled values are read from the vault / sealed copy inside the builtin. The
    # schema, the usage line's keyed fingerprint, the receipt and the audit therefore never see a value.
    "owner_browser_input": ({"type": "object", "required": ["target", "login_id", "stage", "events", "actor"],
                             "properties": {
        "target": {"type": "string", "enum": ["login", "handoff"]},
        "login_id": {"type": "string", "pattern": r"^[A-Za-z0-9_-]{8,64}$"},
        "op_id": {"type": "string", "pattern": r"^op_[0-9a-f]{16}$"},
        "stage": {"type": "string", "pattern": r"^[0-9a-f]{32}$"},
        "events": {"type": "integer", "minimum": 0, "maximum": 60}, "actor": _s(40, 1)}},
        Contract("1", timeout_s=75, idempotent=False, limits=Limits(1_000, 4_000, 5_000),
                 auth={"kind": "owner_session", "names": ["owner (admin gate) + the live login / hand-off context"]},
                 output={"type": "text", "verifier": "text_not_error",
                         "note": "receipt: target, login, events relayed / failed; the typed value is never in it"})),
    "owner_browser_fill": ({"type": "object", "required": ["source", "login_id", "enter", "actor"], "properties": {
        "source": {"type": "string", "enum": ["account_identifier", "account_secret", "registration_password",
                                              "handoff_otp"]},
        "login_id": {"type": "string", "pattern": r"^[A-Za-z0-9_-]{8,64}$"},
        "account_id": {"type": "string", "pattern": r"^ac_[A-Za-z0-9]{8,16}$"},
        "secret_n": {"type": "integer", "minimum": 0, "maximum": 1000},
        "op_id": {"type": "string", "pattern": r"^op_[0-9a-f]{16}$"},
        "challenge_id": {"type": "string", "pattern": r"^op_[0-9a-f]{16}$"},
        "enter": {"type": "boolean"}, "actor": _s(40, 1)}},
        Contract("1", timeout_s=75, idempotent=False, limits=Limits(1_000, 4_000, 200),
                 auth={"kind": "owner_session", "names": ["owner (admin gate) + the vault / the sealed code"]},
                 output={"type": "text", "verifier": "text_not_error",
                         "note": "receipt: source, login, typed or not; the value is never in it"})),
    # F3: every Telegram Bot API call (app/telegram.py): the delivery of one durable outbox row to the owner's chat,
    # an action in the owner's chat (delete his message holding a secret, acknowledge his button), and the bot's own
    # configuration from the owner's settings. The recipient rule is a contract policy (POLICIES below).
    "telegram_owner_send": ({"type": "object", "required": ["key", "chat_id", "retry"], "properties": {
        "key": {"type": "string", "pattern": r"^out:\S{1,300}$"}, "chat_id": {"type": "integer"},
        "retry": {"type": "boolean"}}},
        Contract("1", timeout_s=240, idempotent=False, limits=Limits(1_000, 4_000, 20),
                 auth={"kind": "owner_channel", "names": ["TELEGRAM_BOT_TOKEN", "the linked owner chat"]},
                 output={"type": "text", "verifier": "text_not_error",
                         "note": "receipt: outbox key, recipient class, Telegram's answer; never the text"})),
    "telegram_owner_chat": ({"type": "object", "required": ["method", "chat_id"], "properties": {
        "method": {"type": "string", "enum": ["deleteMessage", "answerCallbackQuery"]},
        "chat_id": {"type": "integer"}, "message_id": {"type": "integer"},
        "callback_query_id": {"type": "string", "pattern": r"^[0-9A-Za-z_-]{1,80}$"}}},
        Contract("1", timeout_s=40, idempotent=False, limits=Limits(1_000, 4_000, 20),
                 auth={"kind": "owner_channel", "names": ["TELEGRAM_BOT_TOKEN", "the linked owner chat"]},
                 output={"type": "text", "verifier": "text_not_error", "note": "receipt: method, Telegram's answer"})),
    "telegram_bot_admin": ({"type": "object", "required": ["method", "actor"], "properties": {
        "method": {"type": "string", "enum": ["getMe", "getWebhookInfo", "setWebhook", "setMyCommands",
                                              "deleteWebhook"]}, "actor": _s(40, 1)}},
        Contract("1", timeout_s=40, idempotent=False, limits=Limits(1_000, 8_000, 20),
                 auth={"kind": "owner_session", "names": ["owner (admin gate) + TELEGRAM_BOT_TOKEN"]},
                 output={"type": "text", "verifier": "text_not_error",
                         "note": "receipt: method, ok, the public fields of Telegram's answer"})),
    # F3 (#579): the owner's own service calls. No caller supplies a destination, a token or a code: the exchange
    # code and PKCE verifier are staged under a one-time handle (admin.stage_google_exchange), the request / challenge /
    # account / server is looked up by id inside the builtin, and each destination is fixed by the code.
    "google_account_admin": ({"type": "object", "required": ["method", "actor"], "properties": {
        "method": {"type": "string", "enum": ["exchange", "revoke"]},
        "handle": {"type": "string", "pattern": r"^[0-9a-f]{32}$"}, "actor": _s(40, 1)}},
        Contract("1", timeout_s=60, idempotent=False, limits=Limits(1_000, 4_000, 3),
                 auth={"kind": "owner_session", "names": ["owner (admin gate or OAuth state) + GOOGLE_OAUTH_CLIENT_*"]},
                 output={"type": "text", "verifier": "text_not_error",
                         "note": "receipt: method, outcome, revoked; never a token or the code"})),
    "owner_mailbox_read": ({"type": "object", "required": ["method", "actor"], "properties": {
        "method": {"type": "string", "enum": ["inbox", "sent_lookup", "otp_find"]},
        "limit": {"type": "integer", "minimum": 1, "maximum": 25}, "q": _s(200, 0),
        "request_id": {"type": "string", "pattern": r"^req_[0-9a-f]{12}$"},
        "challenge_id": {"type": "string", "pattern": r"^op_[0-9a-f]{16}$"}, "actor": _s(40, 1)}},
        Contract("1", timeout_s=90, idempotent=False, limits=Limits(2_000, 20_000, 20),
                 auth={"kind": "owner_session", "names": ["GOOGLE_REFRESH_TOKEN or IMAP_PASSWORD"]},
                 output={"type": "text", "verifier": "text_not_error",
                         "note": "receipt: method, ok, the public fields read (inbox metadata, lookup proof, "
                                 "candidate codes for the server only)"})),
    "credential_probe_read": ({"type": "object", "required": ["account_id", "n", "actor"], "properties": {
        "account_id": {"type": "string", "pattern": r"^ac_[A-Za-z0-9]{8,16}$"},
        "n": {"type": "integer", "minimum": 1, "maximum": 1000}, "actor": _s(40, 1)}},
        Contract("1", timeout_s=30, idempotent=False, limits=Limits(1_000, 2_000, 5),
                 auth={"kind": "owner_session", "names": ["the stored account secret (read inside the builtin)"]},
                 output={"type": "text", "verifier": "text_not_error",
                         "note": "receipt: verdict (true/false/null), detail; never the secret"})),
    "mcp_server_admin": ({"type": "object", "required": ["method", "server", "actor"], "properties": {
        "method": {"type": "string", "enum": ["refresh"]},
        "server": {"type": "string", "pattern": r"^[a-z][a-z0-9_-]{0,31}$"}, "actor": _s(40, 1)}},
        Contract("1", timeout_s=90, idempotent=False, limits=Limits(1_000, 20_000, 5),
                 auth={"kind": "owner_session", "names": ["owner (admin gate) + the server's stored header names"]},
                 output={"type": "text", "verifier": "text_not_error",
                         "note": "receipt: server, ok, error code, accepted / rejected tool counts"})),
    "owner_browser_login": ({"type": "object", "required": ["start_url", "actor"], "properties": {
        "start_url": {"type": "string", "minLength": 8, "maxLength": 2048, "pattern": r"^https?://"},
        "label": _s(80, 0), "allowed_domains": {"type": "array", "maxItems": 20, "items": _s(253, 1)},
        "ttl_days": {"type": "integer", "minimum": 1, "maximum": 365}, "actor": _s(40, 1)}},
        Contract("1", timeout_s=90, idempotent=False, limits=Limits(4_000, 4_000, 5),
                 auth={"kind": "owner_session", "names": ["owner (admin gate)"]},
                 output={"type": "text", "verifier": "text_not_error",
                         "note": "receipt: login id, allowed domains, label; nothing the page showed"})),
    "read_with_session": ({"type": "string", "minLength": 8, "maxLength": 2048, "pattern": r"^https?://"},
                          Contract("1", timeout_s=150, idempotent=True, limits=Limits(4_000, 60_000, 10),
                                   auth={"kind": "owner_session", "names": ["browser session approved per domain"]},
                                   output={"type": "text", "verifier": "page_text"})),
    "browser_handoff": ({"type": "object", "required": ["url"], "properties": {
        "url": {"type": "string", "minLength": 8, "maxLength": 2048, "pattern": r"^https://"},
        "reason": {"type": "string", "enum": ["login", "otp", "mfa", "captcha", "approval", "other"]},
        "purpose": {"type": "string", "maxLength": 500}}},
        Contract("1", timeout_s=1260, idempotent=True, limits=Limits(4_000, 4_000, 5),
                 auth={"kind": "owner_handoff", "names": ["the owner completes the step himself"]},
                 output={"type": "text", "verifier": "text_not_error",
                         "note": "success only after the captured session is verified (operations evidence)"})),
    "account_register": ({"type": "object", "required": ["service", "identifier"], "properties": {
        "service": _s(80, 2), "identifier": _s(320, 3), "purpose": {"type": "string", "maxLength": 500}}},
        Contract("1", timeout_s=30, idempotent=True, limits=Limits(4_000, 4_000, 3),
                 auth={"kind": "owner_approval", "names": ["signup policy (owner-managed)"]},
                 output={"type": "text", "verifier": "request_filed"})),
    "toolsmith": ({"type": "object", "required": ["name", "source", "tests"], "properties": {
        "name": {"type": "string", "pattern": r"^[a-z][a-z0-9_]{2,40}$"}, "description": {"type": "string", "maxLength": 600},
        "source": _s(40_000), "tests": _s(40_000), "schema": {"type": "object"}}},
        Contract("1", timeout_s=150, idempotent=True, limits=Limits(90_000, 6_000, 5), auth=_SANDBOX_AUTH,
                 output={"type": "text", "verifier": "request_filed",
                         "note": "tests run in isolation; promotion is the owner's decision (tool.promote)"})),
}
from .jellykit.contracts import BUILTIN as _JK_BUILTIN  # noqa: E402
BUILTIN.update({n: (s, c) for n, (s, c) in _JK_BUILTIN.items()})  # jellykit calculators
OBJECT_INPUT = {n for n, (s, _) in BUILTIN.items() if s.get("type") == "object"}


def mcp_contract(spec) -> Contract:
    """MCP tools: idempotency is unknown, so never retried; the server's own timeout plus a margin."""
    from . import mcp_client  # noqa: PLC0415
    return Contract("server", timeout_s=float(mcp_client.TIMEOUT_S) + 15, idempotent=False,
                    limits=Limits(100_000, 20_000, 20),
                    auth={"kind": "mcp_server", "names": [f"server {spec.server} (credentials in the vault)"]},
                    output={"type": "text", "verifier": "text_not_error", "trust": "untrusted external text"})


def generated_contract(spec) -> Contract:
    """Promoted generated tools (app/toolsmith.py): isolated, never retried, hash re-checked on every run."""
    return Contract("sha256", timeout_s=90, idempotent=False, limits=Limits(50_000, 20_000, 20), auth=_SANDBOX_AUTH,
                    output={"type": "text", "verifier": "text_not_error",
                            "note": "runs only in isolation, only if its sha256 equals the approved one"})


def discovered_contract(spec) -> Contract:
    """Discovered tools (app/tool_loader.py): code hash re-checked on every call; local/oss run isolated."""
    return Contract("sha256", timeout_s=90, idempotent=False, limits=Limits(50_000, 20_000, 20), auth=_SANDBOX_AUTH,
                    output={"type": "text", "verifier": "text_not_error",
                            "note": "runs only if its code still has the sha256 seen at discovery"})


def _object_input(spec) -> bool:
    return spec.is_mcp or getattr(spec, "is_generated", False) or getattr(spec, "is_discovered", False)


def contract_of(spec) -> Contract:
    if spec.is_mcp:
        return mcp_contract(spec)
    if getattr(spec, "is_discovered", False):
        return discovered_contract(spec)
    if getattr(spec, "is_generated", False):
        return generated_contract(spec)
    c = BUILTIN.get(spec.name)
    if c is None:  # a builtin without a contract: the strictest one (and a test fails)
        return Contract("missing", timeout_s=30, idempotent=False, limits=Limits(10_000, 10_000, 5))
    return c[1]


def input_schema(spec) -> dict:
    if _object_input(spec):
        return spec.schema or {"type": "object"}
    return (BUILTIN.get(spec.name) or ({"type": "string", "maxLength": 10_000}, None))[0]


# ------------------------------------------------------------------ input
def canonical(spec, args):
    """The value the tool really receives, in the same way `tools.call_builtin` reads it (so validation checks what
    runs, and no previously accepted form is rejected): MCP -> the argument object; builtin -> the single value."""
    if _object_input(spec):
        return args if isinstance(args, dict) else ({} if args in (None, "") else args)
    name, arg = spec.name, spec.arg
    if name in OBJECT_INPUT:
        v = args
        if isinstance(args, dict) and arg in args and len(args) == 1:
            v = args[arg]
        if isinstance(v, str):
            try:
                v = json.loads(v)
            except ValueError:
                return v
        return v
    if isinstance(args, dict):
        v = args.get(arg)
        if v is None and len(args) == 1:
            v = next(iter(args.values()))
        if v is None and name == "world_bank":
            v = " ".join(str(args.get(k) or "") for k in ("country", "indicator")).strip() or None
        return v
    return args


_TYPES = {"string": str, "object": dict, "array": list, "boolean": bool, "integer": int, "number": (int, float)}


def validate(schema: dict, value, path: str = "input") -> str | None:
    """A deterministic subset of JSON Schema: type, required, properties, minLength/maxLength, pattern, enum,
    minimum/maximum, items. Returns the first violation, in words, or None."""
    if not isinstance(schema, dict) or not schema:
        return None
    t = schema.get("type")
    if isinstance(t, list):
        if not any(validate({**schema, "type": x}, value, path) is None for x in t):
            return f"{path}: النوع يجب أن يكون أحد {t}"
        return None
    if t:
        py = _TYPES.get(t)
        if py and (not isinstance(value, py) or (t in ("integer", "number") and isinstance(value, bool))):
            return f"{path}: النوع يجب أن يكون {t}"
    if "enum" in schema and value not in schema["enum"]:
        return f"{path}: قيمة غير مسموحة"
    if isinstance(value, str):
        if len(value.strip()) < int(schema.get("minLength", 0)):
            return f"{path}: فارغ أو أقصر من {schema['minLength']}"
        if "maxLength" in schema and len(value) > int(schema["maxLength"]):
            return f"{path}: أطول من {schema['maxLength']} حرفًا"
        if "pattern" in schema and not re.search(schema["pattern"], value):
            return f"{path}: الصيغة غير صحيحة"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            return f"{path}: أصغر من {schema['minimum']}"
        if "maximum" in schema and value > schema["maximum"]:
            return f"{path}: أكبر من {schema['maximum']}"
    if isinstance(value, dict):
        for k in schema.get("required") or []:
            if k not in value or value[k] is None:
                return f"{path}.{k}: مطلوب"
        for k, sub in (schema.get("properties") or {}).items():
            if k in value and value[k] is not None:
                err = validate(sub, value[k], f"{path}.{k}")
                if err:
                    return err
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        for i, x in enumerate(value[:200]):
            err = validate(schema["items"], x, f"{path}[{i}]")
            if err:
                return err
    return None


def size_of(args) -> int:
    try:
        return len(json.dumps(args, ensure_ascii=False, default=str).encode())
    except (TypeError, ValueError):
        return len(str(args).encode())


# ------------------------------------------------------------------ output
def classify(result: str) -> str:
    r = (result or "").lstrip()
    if r.startswith(PENDING_MARK):
        return "pending"
    if r.startswith(ERROR_MARK):
        return "error"
    return "ok"


def verify_output(spec, contract: Contract, result) -> tuple[str, str, dict]:
    """(result text, status, facts). Deterministic: no model. Non-text results are converted; an empty success is a
    failure; over-long output is cut at the contract's limit and says so."""
    facts: dict = {}
    if not isinstance(result, str):
        result = json.dumps(result, ensure_ascii=False, default=str) if result is not None else ""
        facts["coerced"] = True
    status = classify(result)
    if status == "ok" and not result.strip():
        return f"{ERROR_MARK}: الأداة {spec.name} أعادت نتيجة فارغة.", "error", {**facts, "empty": True}
    v = contract.output.get("verifier")
    if status == "ok" and v == "file_written" and not re.search(r"كُتب|written", result):
        status, facts["unverified"] = "error", "no write confirmation"
        result = f"{ERROR_MARK}: لم يؤكد بيئة التنفيذ كتابة الملف. النص: {result[:300]}"
    if status == "ok" and v == "request_filed" and not re.search(r"طلب|request", result, re.I):
        status, facts["unverified"] = "error", "no request id"
    cap = contract.limits.max_output_chars
    if len(result) > cap:
        facts["truncated_from"] = len(result)
        result = result[:cap] + f"\n...[قُطعت النتيجة عند {cap} حرفًا وفق عقد الأداة]"
    return result, status, facts


# ------------------------------------------------------------------ usage log (durable)
_LOCK = threading.Lock()
_MEM: list[dict] = []
KEEP = 2000
ROTATE_BYTES = 5_000_000
_CALLS: dict[tuple[str, str], int] = {}
_RUN_KEYS: "collections.OrderedDict[str, set[tuple[str, str]]]" = collections.OrderedDict()  # run -> its keys, LRU
# A usage line that could not be written to the durable log. Never silent: counted here (shown in /api/health),
# kept in memory, and the next call is refused until the log can be written again (audit_ready). No data directory
# at all is a refusal as well, except in the test suite's explicit ephemeral mode (ephemeral_log_allowed).
USAGE_STATE: dict = {"unrecorded": 0, "refused_no_log": 0, "last_error": ""}


def _dir() -> str:
    from . import tool_registry  # noqa: PLC0415
    return tool_registry._dir()


def usage_path() -> str:
    return os.path.join(_dir(), "tool_usage.jsonl")


def manifest_path() -> str:
    return os.path.join(_dir(), "tool_manifest.json")


def _sha(x) -> str:
    """The usage log's input/output fingerprint: keyed (the ledger's HMAC key, app/effects.mac), so a guessable
    value (an amount, a short code, a phone number) cannot be recovered from the log by hashing candidates."""
    from . import effects  # noqa: PLC0415
    try:
        return effects.mac(x)[:16]
    except OSError:  # no key could be made (read-only data dir): no fingerprint rather than a guessable one
        return ""


def log_usage(entry: dict) -> dict:
    from . import receipts, tool_registry  # noqa: PLC0415
    if entry.get("error"):
        entry["error"] = receipts._mask(str(entry["error"]))[:240]
    with _LOCK:
        _MEM.append(entry)
        del _MEM[:-KEEP]
        if tool_registry.writable():
            p = usage_path()
            try:
                if os.path.exists(p) and os.path.getsize(p) > ROTATE_BYTES:
                    os.replace(p, p + ".1")
                fd = os.open(p, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
                with os.fdopen(fd, "a", encoding="utf-8") as f:
                    f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            except OSError as e:
                entry["durable"] = False
                USAGE_STATE["unrecorded"] += 1
                USAGE_STATE["last_error"] = type(e).__name__
                log.error("tool usage line not written (%s): %s %s", type(e).__name__, entry.get("tool"),
                          entry.get("status"))
    return entry


EPHEMERAL_ENV = "AGOS_TOOL_LOG_EPHEMERAL"
PROD_ENVS = ("prod", "production")


def ephemeral_log_allowed() -> bool:
    """True only for the test suite: an in-memory usage log (no data directory) is a test convenience, never an
    operating mode. All three must hold, so no production setting can turn it on: the explicit flag, the process
    is a pytest run (the app server never imports pytest), and AGOS_ENV is not a production name."""
    import sys  # noqa: PLC0415
    from . import key_authority  # noqa: PLC0415
    return (os.environ.get(EPHEMERAL_ENV) == "1" and "_pytest" in sys.modules
            and key_authority.env_name().lower() not in PROD_ENVS)


def audit_ready() -> str:
    """'' when the durable usage log can take a line now, else the reason. Checked before a tool runs, so a call
    whose record cannot be kept does not run (no unrecorded execution). A missing or read-only data directory is a
    refusal too (fail closed): the in-memory log would vanish with the process. The only exception is the test
    suite's explicit ephemeral mode (ephemeral_log_allowed)."""
    from . import tool_registry  # noqa: PLC0415
    if not tool_registry.writable():
        return "" if ephemeral_log_allowed() else "durable tool log unavailable: data directory missing or read-only"
    try:
        os.close(os.open(usage_path(), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600))
    except OSError as e:
        return type(e).__name__
    return ""


def usage(limit: int = 200, tool: str | None = None) -> list[dict]:
    from . import tool_registry  # noqa: PLC0415
    rows: list[dict] = []
    p = usage_path()
    if tool_registry.writable() and os.path.exists(p):
        try:
            with open(p, encoding="utf-8") as f:
                for line in f.readlines()[-max(limit * 5, 1000):]:
                    try:
                        rows.append(json.loads(line))
                    except ValueError:
                        continue
        except OSError:
            rows = list(_MEM)
    else:
        rows = list(_MEM)
    if tool:
        rows = [r for r in rows if r.get("tool") == tool]
    return list(reversed(rows[-limit:]))


def stats() -> dict[str, dict]:
    out: dict[str, dict] = {}
    for r in usage(limit=KEEP):
        s = out.setdefault(r.get("tool", "?"), {"calls": 0, "ok": 0, "failed": 0, "retried": 0, "ms_total": 0})
        s["calls"] += 1
        s["ok" if r.get("status") in ("ok", "pending", "replayed") else "failed"] += 1
        s["retried"] += int(r.get("attempts", 1) > 1)
        s["ms_total"] += int(r.get("ms") or 0)
    for s in out.values():
        s["avg_ms"] = s.pop("ms_total") // max(s["calls"], 1)
    return out


CALLS_MAX = 50_000


def count_call(run_id: str, tool: str, caller: str = "agent") -> int:
    with _LOCK:
        rid = run_id or "adhoc"
        k = (rid, tool if caller == "agent" else f"{tool}@{caller}")
        _CALLS[k] = _CALLS.get(k, 0) + 1
        _RUN_KEYS.setdefault(rid, set()).add(k)
        _RUN_KEYS.move_to_end(rid)
        # D-0057: the whole table was cleared here, so every run still working had its per-run limits reset (a
        # 3-call tool could run 6 times). The runs least recently active are dropped instead, never this one.
        while len(_CALLS) > CALLS_MAX and len(_RUN_KEYS) > 1:
            old = next(iter(_RUN_KEYS))
            for ok in _RUN_KEYS.pop(old):
                _CALLS.pop(ok, None)
        return _CALLS[k]


def reset_counts() -> None:
    with _LOCK:
        _CALLS.clear()
        _RUN_KEYS.clear()
        _MEM.clear()


# ------------------------------------------------------------------ the guarded call
def backoff_scale() -> float:
    try:
        return float(os.environ.get("AGOS_TOOL_BACKOFF_SCALE", "1"))
    except ValueError:
        return 1.0


# ------------------------------------------------------------------ security policy (F3)
# A tool's own security rule, decided by the contract before anything runs (after the schema, before the limit and
# the runner): "" admits, any other answer is the refusal code (never a value of the input). The table is fixed here;
# each rule lives next to the state it reads. A rule that fails is a refusal (fail closed).
POLICIES: dict[str, tuple[str, str]] = {
    "owner_browser_input": ("app.browser_sessions", "input_policy"),
    "owner_browser_fill": ("app.browser_sessions", "fill_policy"),
    "telegram_owner_send": ("app.telegram", "send_policy"),
    "telegram_owner_chat": ("app.telegram", "chat_policy"),
    "telegram_bot_admin": ("app.telegram", "bot_admin_policy"),
    "google_account_admin": ("app.admin", "google_account_policy"),
    "owner_mailbox_read": ("app.admin", "mailbox_policy"),
    "credential_probe_read": ("app.accounts", "probe_policy"),
    "mcp_server_admin": ("app.mcp_client", "admin_policy"),
    "owner_browser_login": ("app.browser_sessions", "login_policy"),
}
POLICY_CODE = re.compile(r"^[a-z][a-z0-9_:]{0,79}$")


def policy_check(spec, args) -> str:
    ref = POLICIES.get(getattr(spec, "name", ""))
    if ref is None or getattr(spec, "source", "builtin") != "builtin":
        return ""
    import importlib  # noqa: PLC0415
    try:
        why = getattr(importlib.import_module(ref[0]), ref[1])(args if isinstance(args, dict) else {})
    except Exception as e:  # noqa: BLE001  a rule that cannot decide refuses
        return f"policy_error:{type(e).__name__.lower()}"[:80]
    why = str(why or "")
    return "" if not why else (why if POLICY_CODE.match(why) else "policy_refused")


def spec_sha(spec) -> str:
    """sha256 of the canonical JSON of the tool spec as it runs, recorded on every receipt: one definition,
    `tool_registry.spec_sha` (the same function #573 binds approvals to; review 581-L1)."""
    from . import tool_registry as reg  # noqa: PLC0415
    return reg.spec_sha(spec)


def _registered(spec):
    """The registered spec (before the owner's overrides), as #573 binds approvals: one tool definition, one hash.
    The effective tier and decision are recorded separately (policy). An unregistered spec (tests) is used as is."""
    from . import tool_registry as reg  # noqa: PLC0415
    try:
        return reg.get(spec.name) or spec
    except Exception:  # noqa: BLE001  the registry cannot be read: the spec as run
        return spec


NO_RECEIPT_TEXT = ("{err}: {what} {tool} ({why})، فلا تُعدّ نتيجتها نجاحًا. {effect}"
                   "لا تدّعِ أنها نُفّذت ولا أنها لم تُنفَّذ، ولا تكررها؛ اذكر ذلك في إجابتك.")
NO_RECEIPT_WHAT = "لم يُحفظ إيصال تنفيذ الأداة"
# the receipt is on disk and named by its head, but the anchor refused it (receipts.ReceiptUnanchored): not proof
UNANCHORED_WHAT = "حُفظ إيصال تنفيذ الأداة على القرص لكن الـanchor رفض تثبيته، فهو ليس دليلًا، للأداة"


async def run(spec, args, runner) -> str:
    """Validate, limit, run with timeout and retry, verify, log. `runner(spec, args)` is the tier decision already
    made by the registry (execute or file an approval)."""
    from . import approvals, receipts  # noqa: PLC0415
    c = contract_of(spec)
    run_id = approvals.RUN_ID.get() or ""
    entry = {"at": round(time.time(), 3), "tool": spec.name, "version": c.version, "run_id": run_id[:64],
             "task": (receipts.TASK.get() or "")[:64], "agent": (receipts.AGENT.get() or "")[:64],
             "in_sha": _sha(args), "in_bytes": size_of(args), "attempts": 0}
    caller = CALLER.get()
    if caller != "agent":
        entry["caller"] = caller[:64]
    t0 = time.monotonic()
    # the central receipt of this call (F2): decided before anything runs; every exit below writes its end receipt
    effect_possible = not c.idempotent
    rcpt = {"call_id": secrets.token_hex(8), "run_id": run_id[:64], "agent_id": entry["agent"], "task": entry["task"],
            "tool": spec.name, "source": spec.source, "spec_sha": spec_sha(_registered(spec)), "contract_version": c.version,
            "policy": {"decision": DECISION.get() or "unset", "tier": spec.tier, "side_effect": spec.side_effect},
            "caller": caller[:64], "started_at": entry["at"], "idempotent": c.idempotent}
    try:
        rled, rscope = receipts.ledger_for_call(run_id)
        rcpt["scope"] = rscope
    except receipts.ReceiptUnavailable as e:
        rled, rwhy = None, str(e)[:200]
    state: dict = {"started": False, "effect": ""}

    def receipt_end(status: str, text: str) -> str | None:
        """Write the end receipt. None when kept; else why it could not be (the caller then claims no success)."""
        if rled is None:
            return rwhy
        rs = "cancelled" if state.get("cancelled") else ("in_doubt" if state.get("ambiguous") else status)
        outcome = receipts.outcome_of(rs, effect_possible=effect_possible and state["started"])
        extra: dict = {}
        if outcome == "success":  # the deterministic post-tool check (non-zero exit, no write confirmation...)
            from . import gates  # noqa: PLC0415
            try:
                post = gates.post_tool(spec.name, args, text)
            except Exception:  # noqa: BLE001  a verifier that cannot decide is not a success
                post = {"ok": False}
            extra["verified"] = bool(post.get("ok"))
            if not extra["verified"]:
                outcome = "failure"
        try:
            receipts.write_call(rled, "end", spec.name, outcome == "success", args, text, {
                **rcpt, "outcome": outcome, "status": status, "ended_at": round(time.time(), 3),
                "attempts": entry.get("attempts", 0), "effect_key": state["effect"], **extra})
        except receipts.ReceiptNotPersisted as e:
            state["unanchored"] = isinstance(e, receipts.ReceiptUnanchored)
            return str(e)[:200] or "not persisted"
        return None

    def done(status, text, **kw):
        from . import vault  # noqa: PLC0415  what reaches the model never carries a vault value
        text = vault.redact(text)
        why = receipt_end(status, text)
        if why is not None and status in ("ok", "replayed", "pending"):  # no receipt, no claim
            unknown = state["started"] and effect_possible
            kw = {**kw, "receipt_error": why}
            text = NO_RECEIPT_TEXT.format(err=ERROR_MARK, tool=spec.name, why=why,
                                          what=UNANCHORED_WHAT if state.get("unanchored") else NO_RECEIPT_WHAT,
                                          effect="قد يكون أثرها حدث (النتيجة غير مؤكدة). " if unknown else "")
            status = "in_doubt" if unknown else "error"
        elif why is not None:
            kw = {**kw, "receipt_error": why}
        entry.update(status=status, ms=int((time.monotonic() - t0) * 1000), out_sha=_sha(text), out_chars=len(text), **kw)
        log_usage(entry)
        LAST_STATUS.set(status)
        return text

    if entry["in_bytes"] > c.limits.max_input_bytes:
        return done("invalid_input", f"{ERROR_MARK}: مدخل الأداة {spec.name} أكبر من حدها ({c.limits.max_input_bytes} بايت). "
                    "لم يُنفَّذ شيء.", error="input too large")
    err = validate(input_schema(spec), canonical(spec, args))
    if err:
        return done("invalid_input", f"{ERROR_MARK}: مدخل الأداة {spec.name} لا يطابق مخططها ({err}). لم يُنفَّذ شيء؛ "
                    "صحّح المدخل وفق وصف الأداة.", error=err)
    why = policy_check(spec, args)
    if why:  # the tool's security policy refused this very input: nothing ran (F3, POLICIES)
        from . import tool_registry  # noqa: PLC0415
        tool_registry.audit("refused_policy", spec.name, caller, why, None)
        code = re.sub(r"[^a-z0-9_]", "_", why)[:60]
        return done("refused", f"{ERROR_MARK}: رفضت سياسة الأمان تشغيل الأداة {spec.name} ({why}). لم يُنفَّذ شيء. "
                    f"[403|policy:{code}]", error=f"policy: {why}")
    n = count_call(run_id, spec.name, caller)
    if n > c.limits.max_calls_per_run:
        return done("limit", f"{ERROR_MARK}: بلغت الأداة {spec.name} حدها في هذه المهمة ({c.limits.max_calls_per_run} "
                    "استدعاء). لم يُنفَّذ شيء؛ أكمل بما لديك.", error="per-run limit")
    why = audit_ready()
    if why:  # the record of this call could not be kept: it does not run
        USAGE_STATE["refused_no_log"] += 1
        USAGE_STATE["last_error"] = why
        return done("refused", f"{ERROR_MARK}: سجل استخدام الأدوات غير قابل للكتابة الآن ({why})، فلم تُنفَّذ الأداة "
                    f"{spec.name} (لا تنفيذ دون سجل). أكمل دونها واذكر ذلك.", error=f"usage log: {why}")
    if rled is None:  # no ledger can take this call's receipt: it does not run (fail closed)
        USAGE_STATE["refused_no_log"] += 1
        try:  # the refusal itself is kept in the system ledger when that one is writable
            receipts.write_call(receipts.system_ledger(), "end", spec.name, False, args, "", {
                **rcpt, "scope": "missing_run_ledger", "outcome": "denial", "status": "refused",
                "ended_at": round(time.time(), 3), "attempts": 0, "effect_key": "", "reason": rwhy})
        except (receipts.ReceiptNotPersisted, receipts.ReceiptUnavailable):
            pass
        return done("refused", f"{ERROR_MARK}: لا يوجد سجل إيصالات يحفظ تنفيذ الأداة {spec.name} ({rwhy})، فلم تُنفَّذ "
                    "(لا تنفيذ دون إيصال). أكمل دونها واذكر ذلك.", error=f"receipts: {rwhy}")

    from . import effects, store  # noqa: PLC0415
    blocked = store.effects_blocked(run_id) if getattr(spec, "side_effect", "") in effects.GUARDED else ""
    if blocked:  # review 580-M3: no external action on a run state that is not durably saved (fail closed)
        return done("refused", f"{ERROR_MARK}: لم يُنفَّذ الإجراء الخارجي {spec.name}: حالة المهمة غير محفوظة في المخزن الدائم الآن "
                    f"({blocked})، ولا يُنفَّذ أثر خارجي على حالة لا يمكن استعادتها. أكمل دونه واذكر ذلك.",
                    error=f"run state: {blocked}")
    led = None
    if effects.guarded(spec):  # an external action inside a run chain: at most once across resumes (app/effects.py)
        try:
            led = await effects.begin(spec, entry["in_sha"], run_id, entry["task"],
                                      effects.next_slot(entry["task"], spec.name), args=args)
        except Exception as e:  # noqa: BLE001  cannot record the intent: do not act (fail closed)
            effects.STATE["errors"] += 1
            return done("refused", f"{ERROR_MARK}: تعذّر تسجيل الإجراء الخارجي {spec.name} في سجل الآثار قبل تنفيذه، فلم يُنفَّذ "
                        "(لا يُنفَّذ إجراء خارجي لا يمكن منع تكراره). أكمل دونه واذكر ذلك.", error=f"ledger: {type(e).__name__}")
        if led["state"] == "done":  # the same input already acted: its recorded answer is this call's answer
            return done("replayed", led["result"], ledger=led["key"][:16])
        if led["state"] in ("conflict", "in_doubt"):
            req = await ensure_effect_review(spec, {**led["row"], "review": led["review"]}, run_id, entry["task"],
                                             fallback=led["diff"])
            return done("replay_conflict" if led["state"] == "conflict" else "in_doubt", _review_text(spec, led, req),
                        ledger=led["key"][:16], changed=led["diff"]["changed"][:20],
                        material=led["diff"]["material"][:20], review=req.get("id", ""))
        if led["state"] == "held":  # the marked slot's request too: filed now if the process filing it stopped
            await ensure_effect_review(spec, led["row"], run_id, entry["task"])
            return done("held", f"{ERROR_MARK}: لم يُنفَّذ {spec.name}: إجراء سابق لهذه الأداة في هذه المهمة ينتظر مراجعة المالك "
                        "(تعارض في المدخلات أو نتيجة غير معروفة)، فلا يُنفَّذ إجراء آخر منها حتى يقرر المالك. لا تحاول بأداة أو "
                        "صيغة أخرى؛ اذكر في إجابتك أنه بانتظار المالك.", ledger=led["key"][:16],
                        held_by=led["row"]["key"][:16])
    attempts = max(1, c.retry.attempts if c.idempotent else 1)
    text, status, facts = "", "error", {}
    state["effect"] = led["key"][:16] if led else ""
    if effect_possible:  # the intent receipt: a tool that may act runs only once its start is on record
        try:
            receipts.write_call(rled, "start", spec.name, False, args, "", {**rcpt, "effect_key": state["effect"]})
        except receipts.ReceiptNotPersisted as e:
            if led:  # nothing ran: the recorded intent is released as a definite failure (it may run again)
                try:
                    await effects.finish(led["key"], "error", "")  # "failed": definite, nothing ran
                except Exception:  # noqa: BLE001  stays "started": later treated as unknown (never repeats)
                    effects.STATE["errors"] += 1
            return done("refused", f"{ERROR_MARK}: تعذّر حفظ إيصال بدء الأداة {spec.name}، فلم تُنفَّذ "
                        "(لا تنفيذ دون إيصال). أكمل دونها واذكر ذلك.", error=f"receipt start: {e}"[:240])
        state["started"] = True
    else:
        # D-0074 (audit report 3, M-4): a read tool has no start receipt, so a missing receipt key («kms_not_configured»)
        # was found only at its end receipt, after the request had left. The signer is checked before it runs.
        try:
            sg = receipts.signer()
            if hasattr(sg, "check"):
                sg.check()
        except Exception as e:  # noqa: BLE001  ReceiptUnavailable, KeyAuthorityError: no receipt can be kept
            return done("refused", f"{ERROR_MARK}: لا يمكن توقيع إيصال الأداة {spec.name} الآن ({str(e)[:120]})، فلم "
                        "تُنفَّذ (لا تنفيذ دون إيصال). أكمل دونها واذكر ذلك.", error=f"receipt signer: {e}"[:240])
        state["started"] = True  # idempotent: re-running it is harmless, its end receipt is its record
    active = effects.ACTIVE.set((led["key"], spec.name) if led else None)  # the recorded slot, for this call only
    try:
        text, status, facts = await _attempts(spec, c, args, runner, entry, attempts)
    except asyncio.CancelledError:
        if led:  # stopped mid-call: whether it happened is unknown
            await asyncio.shield(effects.finish(led["key"], "cancelled", ""))
        state["cancelled"] = True
        done("error", "", error="cancelled")
        raise
    finally:
        effects.ACTIVE.reset(active)
    if led:
        ambiguous = status == "error" and (bool(facts.get("exception")) or spec.is_mcp)
        try:
            await effects.finish(led["key"], "unknown" if ambiguous else status, text)
        except Exception:  # noqa: BLE001  the row stays "started": a later attempt treats it as unknown (never repeats)
            effects.STATE["errors"] += 1
    if status == "error" and effect_possible and (bool(facts.get("exception")) or spec.is_mcp):
        state["ambiguous"] = True  # a tool that may act failed ambiguously: its receipt says in_doubt
    return done(status, text, **({"facts": facts} if facts else {}),
                **({"error": text[:240]} if status not in ("ok", "pending") else {}))


def _review_text(spec, led: dict, req: dict) -> str:
    """What the agent (and through it the owner) is told: no new action ran; what the recorded one was; what changed."""
    d, old = led["diff"], led["row"]
    mat = [f for f in d["material"] if f != "?"]
    other = [f for f in d["changed"] if f not in d["material"]]
    if led["state"] == "conflict":
        head = (f"{ERROR_MARK}: لم يُنفَّذ {spec.name}. هذه المهمة نفّذت هذا الإجراء سابقًا (قبل الاستئناف) بمدخلات مختلفة، "
                "فلم يُكرَّر، ولا يُعدّ ما يلي نتيجةً لطلبك الحالي.")
    else:
        head = (f"{ERROR_MARK}: لم يُنفَّذ {spec.name}. بدأ هذا الإجراء سابقًا في هذه المهمة (قبل انقطاع أو في عملية أخرى) "
                "ونتيجته غير معروفة، فلم يُكرَّر حتى لا يحدث مرتين. لا تقل إنه نُفّذ ولا إنه لم يُنفَّذ.")
    lines = [head]
    if not d["known"]:
        lines.append("المدخلات تختلف عن الإجراء المسجل (الحقول المختلفة غير معروفة لأنه سُجّل قبل حفظ بصمات الحقول).")
    elif mat:
        lines.append("اختلاف جوهري في: " + "، ".join(mat[:10]) + " (مستلم أو مبلغ أو وجهة أو هدف آخر).")
    if d["known"] and other:
        lines.append("واختلاف في: " + "، ".join(other[:10]) + ".")
    if led["state"] == "conflict" or old.get("result"):
        lines.append("نتيجة الإجراء السابق المسجلة (للإجراء السابق لا لهذا الطلب): «" + (old.get("result") or "")[:600] + "»")
    lines.append(("أُحيل إلى مراجعة المالك (" + req["id"] + ")." if req.get("id") else
                  "يحتاج مراجعة المالك.") + " لا تُعِد المحاولة ولا تنفذه بأداة أو صيغة أخرى؛ اذكر ذلك في إجابتك.")
    return "\n".join(lines)


async def ensure_effect_review(spec, row: dict, run_id: str = "", task: str = "", fallback: dict | None = None) -> dict:
    """The owner's AGOS Request (kind effect.review) for a slot marked for review: exactly one per slot.

    Not only by the call that set the mark: every conflicting, unknown or held call of the slot (and the sweep at
    start-up, reconcile_effect_reviews) looks for it and files it if missing. So a process that stops (or a full queue)
    between the mark and the request delays the request, never loses it. One per slot: the request id is recorded on
    the mark (review.req, set once), and approvals.create returns the slot's existing request (any status) under a
    cross-process lock. Approving it records the owner's review and executes nothing (approvals.REVIEW_ONLY). If it
    cannot be filed, the mark still holds the slot (durable) and the next call or sweep tries again."""
    from . import approvals, effects  # noqa: PLC0415
    mark, k = row.get("review") or {}, row["key"]
    try:
        if mark.get("req"):
            return approvals.get(mark["req"]) or {"id": mark["req"]}  # pruned after the owner decided: not re-asked
        d = (effects.diff(spec, row.get("in_fields"), mark.get("in_fields")) if mark.get("in_fields")
             else fallback or effects.diff(spec, None, None))
        r = approvals.create("effect.review", f"مراجعة إجراء خارجي لم يُكرَّر: {spec.name}" +
                             (" — اختلاف في " + "، ".join(d["material"][:4]) if d["material"] else ""), {
            "tool": spec.name, "side_effect": spec.side_effect,
            "kind": mark.get("kind") if mark.get("kind") in ("replay_conflict", "in_doubt") else "in_doubt",
            "ledger": k[:16], "chain": (row.get("chain") or "")[:64], "task": (task or row.get("task") or "")[:64],
            "first_run": (row.get("run_id") or "")[:64], "status": row.get("status", ""),
            "changed": d["changed"][:50], "material": d["material"][:50], "known": d["known"],
            "previous_result": (row.get("result") or "")[:2000]}, run_id=run_id or mark.get("run_id") or "",
            source="effects")
    except Exception:  # noqa: BLE001  queue full, store unreadable: the mark holds the slot; retried later
        effects.STATE["errors"] += 1
        effects.STATE["reviews_unfiled"] = effects.STATE.get("reviews_unfiled", 0) + 1
        return {}
    try:
        await effects.note_review(k, r["id"])
    except Exception:  # noqa: BLE001  the request exists; the next look finds it by the slot (approvals dedup)
        effects.STATE["errors"] += 1
    return r


async def reconcile_effect_reviews(limit: int = 100) -> int:
    """Start-up sweep: file the owner's request for every slot marked for review without one. Returns how many."""
    from . import effects, tool_registry as reg  # noqa: PLC0415
    n = 0
    for row in await effects.unfiled_reviews(limit):
        spec = reg.get(row.get("tool") or "") or reg.ToolSpec(row.get("tool") or "?", "", {}, "", "auto",
                                                                 row.get("side_effect") or "")
        if (await ensure_effect_review(spec, row)).get("id"):
            n += 1
    return n


async def _attempts(spec, c, args, runner, entry, attempts):
    text, status, facts = "", "error", {}
    for k in range(1, attempts + 1):
        entry["attempts"] = k
        # the runner may execute this registered tool only if the registry admitted the call (ENTRY) and we are inside
        # the contract; a direct call of run() / _attempts() has no ENTRY, so RUN stays closed and execute() refuses
        run_tok = RUN.set(spec.name) if ENTRY.get() == spec.name else None
        try:
            raw = await asyncio.wait_for(runner(spec, args), timeout=c.timeout_s)
        except asyncio.TimeoutError:
            text, status, facts = (f"{ERROR_MARK}: انتهت مهلة الأداة {spec.name} ({int(c.timeout_s)} ث) دون نتيجة.",
                                   "timeout", {})
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001  a tool bug never crashes the agent; it is a logged failure
            text, status, facts = f"{ERROR_MARK}: فشلت الأداة {spec.name} ({type(e).__name__}).", "error", {"exception": type(e).__name__}
        else:
            text, status, facts = verify_output(spec, c, raw)
        finally:
            if run_tok is not None:
                RUN.reset(run_tok)
        retryable = status == "timeout" or (status == "error" and bool(TRANSIENT.search(text[:500])))
        if status in ("ok", "pending") or not retryable or k == attempts:
            break
        await asyncio.sleep(c.retry.backoff_s * (2 ** (k - 1)) * backoff_scale())
    return text, status, facts


# ------------------------------------------------------------------ manifest
REQUIRED = ("name", "description", "source", "input_schema", "output", "tier", "side_effect", "roles", "limits",
            "timeout_s", "retry", "auth", "errors", "version", "usage_log", "verification")


def entry_of(spec, eff) -> dict:
    c = contract_of(spec)
    return {"name": spec.name, "description": spec.description[:1000], "source": spec.source,
            "input_schema": input_schema(spec), "output": c.output, "tier": eff.tier, "side_effect": eff.side_effect,
            "roles": sorted(eff.roles), "limits": asdict(c.limits), "timeout_s": c.timeout_s,
            "retry": {**asdict(c.retry), "attempts": c.retry.attempts if c.idempotent else 1}, "idempotent": c.idempotent,
            "auth": c.auth, "errors": c.errors, "version": c.version, "usage_log": "tool_usage.jsonl",
            "verification": ["tool_contract.verify_output:" + str(c.output.get("verifier")), "gates.post_tool",
                             "receipts.record"]}


def manifest() -> dict:
    from . import tool_registry as reg  # noqa: PLC0415
    ovs = reg.overrides()
    tools = {n: entry_of(s, reg.effective(s, ovs.get(n) or {})) for n, s in sorted(reg.all_tools().items())}
    body = json.dumps(tools, ensure_ascii=False, sort_keys=True, default=str)
    # the JSON form (tuples become lists): what is stored is exactly what is compared on the next start
    return {"sha256": hashlib.sha256(body.encode()).hexdigest(), "count": len(tools), "tools": json.loads(body)}


def snapshot() -> dict:
    """Store the current manifest; write every difference from the previous one to the tool audit log."""
    from . import tool_registry as reg  # noqa: PLC0415
    m = manifest()
    if not reg.writable():
        return {"stored": False, "sha256": m["sha256"], "changes": []}
    with _LOCK:
        prev = reg.read_json(manifest_path(), {})
        if prev.get("sha256") == m["sha256"]:
            return {"stored": True, "sha256": m["sha256"], "changes": []}
        old = prev.get("tools") or {}
        changes = ([{"tool": n, "change": "added"} for n in m["tools"] if n not in old]
                   + [{"tool": n, "change": "removed"} for n in old if n not in m["tools"]]
                   + [{"tool": n, "change": "changed", "fields": sorted(k for k in m["tools"][n]
                                                                        if m["tools"][n].get(k) != old[n].get(k))}
                      for n in m["tools"] if n in old and m["tools"][n] != old[n]])
        reg.write_json(manifest_path(), {**m, "at": int(time.time())})
    for ch in changes[:200]:
        reg.audit("contract_" + ch["change"], ch["tool"], "system", ",".join(ch.get("fields") or []), run_id="")
    return {"stored": True, "sha256": m["sha256"], "changes": changes}
