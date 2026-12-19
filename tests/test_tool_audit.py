"""Phase 4 tool integration audit, as invariants over every registered tool (builtins, an MCP tool, a generated tool).
docs/TOOL_AUDIT.md is the written form; these tests keep it true. Each criterion of the audit is one test below:
identity, schema, tier and roles, contract (timeout, limits, retry safety), the single execution path, the usage
record, the effects ledger for external effects. Offline."""
from __future__ import annotations

import ast
import asyncio
import pathlib

import pytest

from app import agents, effects, tool_contract, tool_registry as reg, tools

run = asyncio.run
ROOT = pathlib.Path(__file__).resolve().parents[1]
# Builtins no role has: owner-only actions run by the owner's own authenticated request (app/admin.py), through
# tool_contract.run with tool_registry.execute and the effects ledger. Each must have that caller.
OWNER_INTERNAL = {"owner_mail_self_test", "approved_mail_send", "monitor_alert_mail",
                  "approved_session_read", "approved_account_register", "approved_tool_promote", "approved_whatsapp_send",
                  "registration_verify_read", "owner_browser_input", "owner_browser_fill", "telegram_owner_send",
                  "telegram_owner_chat", "telegram_bot_admin", "google_account_admin", "owner_mailbox_read",
                  "credential_probe_read", "mcp_server_admin", "owner_browser_login"}


def _mcp(side="read", tier="approval"):
    return reg.ToolSpec("mcp:audit.echo", "echo", {"type": "object", "properties": {"x": {"type": "string"}}},
                        "mcp:audit", tier, side, frozenset({"researcher"}), server="audit", remote_name="echo")


def _generated():
    return reg.ToolSpec("gen:audit_tool", "generated", {"type": "object"}, "generated", "auto", "compute",
                        frozenset({"analyst"}))


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("AGOS_TOOLS_DIR", str(tmp_path))
    tool_contract.reset_counts()
    yield tmp_path
    tool_contract.reset_counts()


# ------------------------------------------------------------------ identity
def test_identity_one_name_one_tool_everywhere():
    b = reg.builtins()
    assert set(b) == set(tools.TOOLS) == set(reg.BUILTIN_POLICY) == set(tool_contract.BUILTIN)
    assert len(b) == len(set(b)) == len(tools.TOOLS)
    assert set(tools.DATA) <= set(b)  # a structured form only for a registered tool
    for name in b:
        assert not name.startswith((reg.MCP_PREFIX, "gen:"))  # builtin names cannot collide with MCP/generated


def test_every_role_tool_is_registered_and_every_tool_is_reachable():
    b = reg.builtins()
    for r in agents.ROLES.values():
        assert set(r.tools) <= set(b), (r.id, set(r.tools) - set(b))
    unreachable = {n for n, s in b.items() if not s.roles}
    assert unreachable == OWNER_INTERNAL
    admin = (ROOT / "app" / "admin.py").read_text(encoding="utf-8")
    from app import approvals
    for n in OWNER_INTERNAL:  # the approved-request builtins are named by their kind (approvals.GATEWAY_TOOLS)
        assert (f'"{n}"' in admin or n in approvals.GATEWAY_TOOLS.values()) and "tool_registry.execute" in admin
    assert "approvals.GATEWAY_TOOLS" in admin and "run_owner_action" in admin


# ------------------------------------------------------------------ schema
@pytest.mark.parametrize("name", sorted(tools.TOOLS))
def test_schema_is_a_valid_input_contract(name):
    s = reg.get(name)
    sch = tool_contract.input_schema(s)
    assert sch.get("type") in ("string", "object")
    wrong = 12345 if sch["type"] == "string" else "not an object"
    assert tool_contract.validate(sch, wrong)  # the wrong type is rejected before anything runs


def test_mcp_and_generated_schemas_are_their_own():
    for s in (_mcp(), _generated()):
        assert tool_contract.input_schema(s) == s.schema


# ------------------------------------------------------------------ tier and roles
@pytest.mark.parametrize("name", sorted(tools.TOOLS))
def test_tier_side_effect_and_roles_are_consistent(name):
    s = reg.get(name)
    assert s.tier in reg.TIERS and s.side_effect in reg.SIDE_EFFECTS
    if s.side_effect in ("message", "money", "write_external"):
        assert s.tier == "approval" and s.native_approval  # never auto; the owner's request is the approval
    assert set(s.roles) <= set(agents.ROLES)


def test_mcp_message_or_money_tools_are_never_auto():
    for side in ("message", "money"):
        s = _mcp(side=side)
        assert reg.effective(s, {"tier": "auto"}).tier != "auto"


# ------------------------------------------------------------------ contract: timeout, limits, retry safety
@pytest.mark.parametrize("spec", [reg.get(n) for n in sorted(tools.TOOLS)] + [_mcp(), _generated()],
                         ids=lambda s: s.name)
def test_contract_bounds_every_call(spec):
    c = tool_contract.contract_of(spec)
    assert c.version != "missing"
    assert c.timeout_s > 0 and c.limits.max_calls_per_run > 0
    assert c.limits.max_input_bytes > 0 and c.limits.max_output_chars > 0
    assert c.output.get("verifier")
    if spec.is_mcp:  # a remote tool's effect is unknown: never retried
        assert not c.idempotent or c.retry.attempts == 1


NON_IDEMPOTENT = sorted(n for n in tools.TOOLS if not tool_contract.contract_of(reg.get(n)).idempotent)


@pytest.mark.parametrize("name", NON_IDEMPOTENT + ["mcp:audit.echo"])
def test_a_call_that_may_act_twice_is_not_retried_after_a_transient_failure(name, isolated):
    spec = _mcp() if name.startswith("mcp:") else reg.get(name)
    calls = []

    async def runner(s, a):
        calls.append(1)
        return "خطأ: انتهت المهلة (timeout) 503 temporarily unavailable"
    run(tool_contract.run(spec, {"x": "y"} if spec.is_mcp else "x", runner))
    if name in ("run_python", "run_shell") or spec.is_mcp:  # a valid input: it ran, exactly once
        assert len(calls) == 1
    else:  # object inputs: "x" is refused by the schema, and nothing runs at all
        assert len(calls) <= 1


# ------------------------------------------------------------------ one execution path
@pytest.mark.parametrize("name", sorted(tools.TOOLS))
def test_no_builtin_runs_outside_the_registry(name, monkeypatch):
    ran = []

    async def fn(*a, **k):
        ran.append(1)
        return "ok"
    monkeypatch.setitem(tools.TOOLS, name, {**tools.TOOLS[name], "fn": fn})
    out = run(tools.call_builtin(name, {tools.TOOLS[name]["arg"]: "x"}))
    assert out.startswith(tool_contract.ERROR_MARK) and not ran


AUTO_SAMPLE = ("calculate", "read_file", "write_file", "run_python", "run_shell", "world_bank")


@pytest.mark.parametrize("name", AUTO_SAMPLE)
def test_registry_call_runs_once_and_leaves_one_usage_line(name, monkeypatch, isolated):
    ran = []

    async def fn(*a, **k):
        ran.append(tool_contract.GATEWAY.get())
        return "كُتب: done" if name == "write_file" else ("exit 0\nok" if name in ("run_python", "run_shell") else "ok")
    monkeypatch.setitem(tools.TOOLS, name, {**tools.TOOLS[name], "fn": fn})
    s = reg.get(name)
    arg = {"path": "a.txt", "content": "x"} if name == "write_file" else "SAU SP.POP.TOTL"
    run(reg.call(name, {s.arg: arg}, {name}))
    assert ran == [name]  # ran inside its own gateway, once
    lines = [r for r in tool_contract.usage(50) if r["tool"] == name]
    assert len(lines) == 1 and lines[0].get("in_sha") and lines[0]["status"] in tool_contract.STATUSES


def test_every_status_a_call_can_end_in_is_known():
    assert {"ok", "error", "timeout", "invalid_input", "limit", "refused", "pending"} <= set(tool_contract.STATUSES)


# ------------------------------------------------------------------ effects ledger
@pytest.mark.parametrize("name", sorted(n for n, s in reg.builtins().items() if s.side_effect in effects.GUARDED))
def test_external_effects_are_ledgered_inside_a_run_chain(name):
    s = reg.get(name)
    assert not effects.guarded(s)  # outside a chain there is no slot to hold
    tok = effects.CHAIN.set("audit-chain")
    try:
        assert effects.guarded(s)
    finally:
        effects.CHAIN.reset(tok)


def test_mcp_tools_with_effects_are_ledgered_too():
    tok = effects.CHAIN.set("audit-chain")
    try:
        assert effects.guarded(_mcp(side="write_external")) and not effects.guarded(_mcp(side="read"))
    finally:
        effects.CHAIN.reset(tok)


# ------------------------------------------------------------------ no second path to a tool
IMPL_REFS = {"fetch_raw", "fetch_raw_httpx", "read_url", "search_results", "world_bank", "web_search", "fetch_url",
             "research_sources", "call_builtin", "run_python", "run_shell", "calculate", "write_file", "read_file",
             "ask_owner", "request_email", "read_with_session", "_browser_handoff", "_account_register", "_toolsmith",
             "_owner_mail_self_test", "_approved_mail_send", "_monitor_alert_mail", "_approved_request",
             "_approved_session_read", "_approved_account_register", "_approved_tool_promote",
             "_approved_whatsapp_send", "_registration_verify_read", "_owner_browser_input", "_owner_browser_fill",
             "_telegram_owner_send", "_telegram_owner_chat", "_telegram_bot_admin"}
TOOL_MODULES = {"app/tools.py", "app/tool_registry.py"}


def test_no_module_takes_a_reference_to_a_tool_implementation():
    """Not only calls (tests/test_research_manager_tiers.py): passing `tools.read_url` as a callback would be a
    second path as well. Outside the tool modules, `tools.<implementation>` is never even referenced."""
    bad = []
    for p in sorted((ROOT / "app").rglob("*.py")):
        rel = p.relative_to(ROOT).as_posix()
        if rel in TOOL_MODULES:
            continue
        for n in ast.walk(ast.parse(p.read_text(encoding="utf-8"))):
            if isinstance(n, ast.Attribute) and n.attr in IMPL_REFS and ast.unparse(n.value).split(".")[-1] == "tools":
                bad.append(f"{rel}:{n.lineno} {ast.unparse(n)}")
    assert not bad, bad
