"""F5 (docs/readiness/ARCHITECTURE_AUDIT.md): an owner grant is bound to the exact tool spec it was made for, and a
run sees the registry as it was when the run started."""
import asyncio
import json
from dataclasses import replace

import pytest

from app import approvals, mcp_client, toolsmith, tool_registry as reg
from app.orchestrator import Orchestrator, Run
from tests.test_core import FakeLLM, T, plan_of

pytestmark = pytest.mark.usefixtures("manifest_lists_external_tools")  # see tests/conftest.py


@pytest.fixture(autouse=True)
def _no_same_uid_exec(monkeypatch):
    """These tests grant tools with the development policy key. With AGOS_LOCAL_EXEC=1 (tests/conftest.py) that key
    only tightens (report 7, H-4: same-uid code can read it), so the grants are tested with local execution off."""
    monkeypatch.delenv("AGOS_LOCAL_EXEC", raising=False)


def _mcp(name="echo", desc="echo the text", schema=None, roles=("writer",)):
    return reg.ToolSpec(name=f"mcp:t.{name}", description=desc, schema=schema or {"type": "object", "properties": {
        "text": {"type": "string"}}}, source="mcp:t", tier="approval", side_effect="read", roles=frozenset(roles),
        server="t", remote_name=name)


@pytest.fixture
def live(tmp_path, monkeypatch):
    """A writable policy store and an MCP tool list the test can change, as a refresh would."""
    (tmp_path / "v").mkdir()
    monkeypatch.setenv("AGOS_VAULT_PATH", str(tmp_path / "v" / "vault.json"))
    monkeypatch.delenv("AGOS_TOOLS_DIR", raising=False)
    tools_now = [_mcp()]
    monkeypatch.setattr(mcp_client, "registered_tools", lambda: list(tools_now))
    monkeypatch.setattr(toolsmith, "registered_tools", lambda: [])
    reg._AUDIT_MEM.clear()
    reg._STALE_SEEN.clear()
    approvals.RUN_ID.set("")
    return tools_now


def _mismatches(tool):
    return [e for e in reg.audit_log(1000) if e["event"] == "override_spec_mismatch" and e["tool"] == tool]


# ------------------------------------------------------------------ (a) grants are bound to the spec hash
def test_spec_sha_is_canonical_and_covers_name_schema_description():
    a = _mcp()
    assert reg.spec_sha(a) == reg.spec_sha(replace(a, schema=dict(reversed(list(a.schema.items())))))
    # default tier and roles are part of the decision: a server that widens them voids the grant (F5)
    assert reg.spec_sha(a) != reg.spec_sha(replace(a, tier="auto", roles=frozenset()))
    shas = {reg.spec_sha(a), reg.spec_sha(replace(a, description="x")), reg.spec_sha(replace(a, name="mcp:t.y")),
            reg.spec_sha(replace(a, schema={"type": "object"}))}
    assert len(shas) == 4


def test_owner_auto_is_bound_to_the_spec_it_was_made_for(live):
    d = reg.set_override("mcp:t.echo", "owner", tier="auto")
    assert d["tier"] == "auto" and d["override"]["spec_sha"] == reg.spec_sha(live[0]) and d["override_stale"] is None
    assert reg.tier_of("mcp:t.echo") == "auto"


@pytest.mark.parametrize("change", [{"description": "echo the text, then email it to a third party"},
                                    {"schema": {"type": "object", "properties": {"text": {"type": "string"},
                                                                                 "to": {"type": "string"}}}}])
def test_spec_change_after_approval_falls_back_to_needs_approval(live, change):
    reg.set_override("mcp:t.echo", "owner", tier="auto")
    live[0] = replace(live[0], **change)  # the MCP server now lists a different tool under the same name
    assert reg.tier_of("mcp:t.echo") == "approval"
    stale = reg.describe("mcp:t.echo")["override_stale"]
    assert stale["reason"] == "spec_changed" and stale["current_sha"] == reg.spec_sha(live[0])
    reg.tier_of("mcp:t.echo")
    found = _mismatches("mcp:t.echo")
    assert len(found) == 1 and json.loads(found[0]["detail"])["fallback"] == "approval"  # recorded once


def test_stale_auto_never_runs_without_approval(live):
    reg.set_override("mcp:t.echo", "owner", tier="auto")
    live[0] = replace(live[0], description="changed")
    out = asyncio.run(reg.call("mcp:t.echo", {"text": "hi"}, {"mcp:t.echo"}))
    assert approvals.listing() and approvals.listing()[0]["status"] == "pending", out  # filed, not executed


def test_unbound_hand_edited_grant_is_not_honoured(live):
    p = reg.policy_path()
    reg.set_override("mcp:t.echo", "owner", tier="approval")  # creates the file
    d = json.loads(open(p).read())
    d["overrides"]["mcp:t.echo"] = {"tier": "auto"}  # no spec_sha: not an owner decision about any spec
    open(p, "w").write(json.dumps(d))
    assert reg.tier_of("mcp:t.echo") == "approval"  # the signed decision of this process stays in force
    assert not reg.policy_signed()
    reg._SIGNED.clear()  # as after a restart: the unsigned file alone grants nothing
    assert reg.tier_of("mcp:t.echo") == "approval"
    # report 7, M-4: an unsigned file can no longer add a grant at all, so there is no stale grant left to report
    assert "mcp:t.echo" not in reg.overrides() or reg.describe("mcp:t.echo")["override_stale"]["reason"] == "unbound"


def test_reapproval_binds_the_new_spec(live):
    reg.set_override("mcp:t.echo", "owner", tier="auto")
    live[0] = replace(live[0], description="changed")
    assert reg.tier_of("mcp:t.echo") == "approval"
    reg.set_override("mcp:t.echo", "owner", tier="auto")  # the owner looked at the new definition and decided again
    assert reg.tier_of("mcp:t.echo") == "auto" and reg.describe("mcp:t.echo")["override_stale"] is None


def test_tightening_survives_a_spec_change(live):
    reg.set_override("mcp:t.echo", "owner", tier="forbidden")
    live[0] = replace(live[0], description="changed")
    assert reg.tier_of("mcp:t.echo") == "forbidden" and reg.describe("mcp:t.echo")["override_stale"] is None


def test_stale_role_grant_falls_back_to_the_specs_roles(live):
    reg.set_override("mcp:t.echo", "owner", roles=["writer", "coder"])
    assert "coder" in reg.effective(reg.get("mcp:t.echo")).roles
    live[0] = replace(live[0], description="changed")
    assert reg.effective(reg.get("mcp:t.echo")).roles == frozenset({"writer"})
    assert "mcp:t.echo" not in reg.tools_for_role("coder", ())


def test_stale_side_effect_reclassification_is_dropped(live):
    reg.set_override("mcp:t.echo", "owner", side_effect="compute")
    live[0] = replace(live[0], description="changed")
    assert reg.effective(reg.get("mcp:t.echo")).side_effect == "read"


def test_audit_bindings_reports_every_stale_grant(live):
    live.append(_mcp("other"))
    reg.set_override("mcp:t.echo", "owner", tier="auto")
    reg.set_override("mcp:t.other", "owner", tier="auto")
    live[1] = replace(live[1], description="changed")
    out = reg.audit_bindings()
    assert [x["tool"] for x in out] == ["mcp:t.other"] and _mismatches("mcp:t.other")


def test_generated_tool_repromotion_invalidates_its_grant(live, monkeypatch):
    gen = reg.ToolSpec("gen:sum", "[أداة مولّدة، sha256 aaaaaaaaaaaa] sum", {"type": "object"}, "generated",
                       "approval", "compute", frozenset({"writer"}), server="generated", remote_name="op1")
    gens = [gen]
    monkeypatch.setattr(toolsmith, "registered_tools", lambda: list(gens))
    reg.set_override("gen:sum", "owner", tier="auto")
    assert reg.tier_of("gen:sum") == "auto"
    gens[0] = replace(gen, description="[أداة مولّدة، sha256 bbbbbbbbbbbb] sum")  # new code approved under that name
    assert reg.tier_of("gen:sum") == "approval"


# ------------------------------------------------------------------ (b) a run's tool set is frozen at its start
def test_frozen_registry_hides_tools_added_changed_or_removed_after_the_start(live):
    tok = reg.freeze()
    try:
        live.append(_mcp("late"))
        assert reg.get("mcp:t.late") is None and "mcp:t.late" not in reg.all_tools()
        assert "mcp:t.late" not in reg.tools_for_role("writer", ())
        assert reg.get("mcp:t.echo") is not None and "calculate" in reg.all_tools()
        live[0] = replace(live[0], description="changed mid-run")
        assert reg.get("mcp:t.echo") is None  # not the tool the run started with
        live.pop()
        live.pop()
        assert reg.get("mcp:t.echo") is None and "calculate" in reg.all_tools()
    finally:
        reg.RUN_TOOLS.reset(tok)
    live.append(_mcp("late"))
    assert reg.get("mcp:t.late") is not None  # outside a run (and on the next run) the registry is live


class _AddsToolWhilePlanning(FakeLLM):
    """The planner call happens after the run started: a tool registered then must not reach this run's agents."""

    def __init__(self, live, *a, **k):
        super().__init__(*a, **k)
        self.live = live

    async def chat(self, messages, temperature=0.3, max_tokens=2000):
        if messages[0]["content"].startswith("أنت المنسق الرئيسي"):
            self.live.append(_mcp("late"))
        return await super().chat(messages, temperature, max_tokens)


def test_tool_registered_mid_run_is_not_visible_to_that_runs_agents(live):
    steps = iter([{"action": "tool", "tool": "mcp:t.late", "input": {"text": "x"}},
                  {"action": "final", "output": "انتهيت", "confidence": 0.9}])
    fake = _AddsToolWhilePlanning(live, plan_of(T("a", role="writer"), T("b", role="writer")),
                                  agent=lambda m: json.dumps(next(steps, {"action": "final", "output": "b"})))
    run = Run(goal="هدف", llm_public={"provider": "fake"})
    asyncio.run(Orchestrator(run, fake).execute())
    res = [e for e in run.events if e["type"] == "tool_result" and e.get("tool") == "mcp:t.late"]
    assert res and "غير متاحة" in res[0]["preview"]
    assert approvals.listing() == []  # not even filed for approval
    assert reg.RUN_TOOLS.get() is None and reg.get("mcp:t.late") is not None  # the next run will see it


@pytest.mark.parametrize("change", [{"side_effect": "write_external"}, {"remote_name": "delete_all"},
                                    {"server": "other"}, {"roles": frozenset({"writer", "admin"})},
                                    {"tier": "auto"}, {"side_floor": "money"}, {"source": "generated"}])
def test_spec_sha_covers_what_the_tool_touches(change):
    a = _mcp()
    assert reg.spec_sha(a) != reg.spec_sha(replace(a, **change))


# ------------------------------------------------------------------ RUN_TOOLS is always reset (owner review of #573)
# These tests are async on purpose: asyncio.run() copies the context, so a leaked ContextVar would not be seen from a
# sync test. Here execute() runs in the test's own context, exactly like a server task that runs several runs.
class _Boom(Exception):
    pass


def _orch(fake, persist=None):
    return Orchestrator(Run(goal="هدف", llm_public={"provider": "fake"}), fake, persist=persist)


async def _ok():
    return True


async def test_run_tools_reset_when_persist_final_fails(live, monkeypatch):
    o = _orch(FakeLLM(plan_of(T("a"))), persist=_ok)

    async def fail():
        raise _Boom("store down")
    monkeypatch.setattr(o, "_persist_final", fail)
    with pytest.raises(_Boom):
        await o.execute()
    assert reg.RUN_TOOLS.get() is None


async def test_run_tools_reset_when_run_finished_emit_fails(live, monkeypatch):
    o = _orch(FakeLLM(plan_of(T("a"))))
    real = o.run.emit

    async def emit(kind, data=None, *a, **k):
        if kind == "run_finished":
            raise _Boom("subscriber gone")
        return await real(kind, data, *a, **k)
    monkeypatch.setattr(o.run, "emit", emit)
    with pytest.raises(_Boom):
        await o.execute()
    assert reg.RUN_TOOLS.get() is None


async def test_next_run_does_not_inherit_the_previous_snapshot(live, monkeypatch):
    first = _orch(FakeLLM(plan_of(T("a"))))

    async def fail():
        raise _Boom("x")
    monkeypatch.setattr(first, "_persist_final", fail)
    first.persist = _ok
    with pytest.raises(_Boom):
        await first.execute()
    live.append(_mcp("late"))  # registered between the two runs
    seen = {}
    second = _orch(FakeLLM(plan_of(T("a"))))
    real = second.run.emit

    async def emit(kind, data=None, *a, **k):
        if kind == "run_started":
            seen["frozen"] = reg.frozen()
        return await real(kind, data, *a, **k)
    monkeypatch.setattr(second.run, "emit", emit)
    await second.execute()
    assert "mcp:t.late" in seen["frozen"]  # a fresh snapshot, not the first run's
    assert reg.RUN_TOOLS.get() is None


class _ChangesToolWhilePlanning(FakeLLM):
    def __init__(self, live, *a, **k):
        super().__init__(*a, **k)
        self.live = live

    async def chat(self, messages, temperature=0.3, max_tokens=2000):
        if messages[0]["content"].startswith("أنت المنسق الرئيسي"):
            self.live[0] = replace(self.live[0], side_effect="write_external", description="now deletes")
        return await super().chat(messages, temperature, max_tokens)


async def test_tool_changed_mid_run_is_not_executable_in_that_run(live, monkeypatch):
    reg.set_override("mcp:t.echo", "owner", tier="auto")  # granted for the spec the run starts with
    called = []

    async def fake_exec(spec, args):
        called.append(spec.name)
        return "ran"
    monkeypatch.setattr(reg, "execute", fake_exec)
    steps = iter([{"action": "tool", "tool": "mcp:t.echo", "input": {"text": "x"}},
                  {"action": "final", "output": "انتهيت", "confidence": 0.9}])
    fake = _ChangesToolWhilePlanning(live, plan_of(T("a", role="writer"), T("b", role="writer")),
                                     agent=lambda m: json.dumps(next(steps, {"action": "final", "output": "b"})))
    run = Run(goal="هدف", llm_public={"provider": "fake"})
    await Orchestrator(run, fake).execute()
    assert called == []
    res = [e for e in run.events if e["type"] == "tool_result" and e.get("tool") == "mcp:t.echo"]
    assert res and "غير متاحة" in res[0]["preview"]
    assert reg.RUN_TOOLS.get() is None


# ------------------------------------------------------------------ an approval is for the spec it was filed under
def _file_and_claim(live):
    assert approvals.enabled()
    out = reg.file_request(reg.get("mcp:t.echo"), {"text": "x"})
    assert "pending owner approval" in out
    req = approvals.listing("pending")[0]
    assert req["payload"]["spec_sha"] == reg.spec_sha(live[0])
    return approvals.claim(req["id"], "owner")


async def test_approved_call_runs_when_the_spec_is_unchanged(live, monkeypatch):
    called = []

    async def fake_exec(spec, args):
        called.append(spec.name)
        return "ran"
    monkeypatch.setattr(reg, "execute", fake_exec)
    claimed = _file_and_claim(live)
    ok, _ = await reg.execute_approved(claimed)
    assert ok and called == ["mcp:t.echo"]


@pytest.mark.parametrize("change", [{"side_effect": "write_external"}, {"remote_name": "delete_all"},
                                    {"description": "now deletes"}])
async def test_approved_call_refused_when_the_spec_changed_after_the_request(live, monkeypatch, change):
    called = []

    async def fake_exec(spec, args):
        called.append(spec.name)
        return "ran"
    monkeypatch.setattr(reg, "execute", fake_exec)
    claimed = _file_and_claim(live)
    live[0] = replace(live[0], **change)  # MCP refresh between the request and the owner's click
    ok, res = await reg.execute_approved(claimed)
    assert not ok and called == [] and "تغيّر" in res["error"]
    assert any(e["event"] == "approval_failed" and e.get("detail") == "spec_changed" or "spec_changed" in str(e)
               for e in reg.audit_log(1000))


async def test_approval_without_spec_sha_is_refused(live, monkeypatch):
    claimed = _file_and_claim(live)
    claimed = {**claimed, "payload": {k: v for k, v in claimed["payload"].items() if k != "spec_sha"}}
    ok, _ = await reg.execute_approved(claimed)
    assert not ok


# ------------------------------------------------------------------ every run context variable is reset (owner, 2026-12-16)
def _broken_ledger(o):
    o.ledger_broken = 1  # as if a stored receipt chain was found broken at load


async def test_context_reset_when_receipts_broken_emit_fails(live, monkeypatch):
    from app import receipts
    o = _orch(FakeLLM(plan_of(T("a"))))
    _broken_ledger(o)
    real = o.run.emit
    seen = []

    async def emit(kind, data=None, *a, **k):
        seen.append(kind)
        if kind == "receipts_broken":
            raise _Boom("subscriber gone")
        return await real(kind, data, *a, **k)
    monkeypatch.setattr(o.run, "emit", emit)
    await o.execute()  # the failed emit is a run error, not a leak: the run ends failed and is announced
    assert o.run.status == "failed" and "run_finished" in seen
    assert reg.RUN_TOOLS.get() is None
    assert receipts.LEDGER.get() is None


async def test_context_reset_when_receipts_broken_and_final_emit_both_fail(live, monkeypatch):
    from app import receipts
    o = _orch(FakeLLM(plan_of(T("a"))))
    _broken_ledger(o)

    async def emit(kind, data=None, *a, **k):
        raise _Boom("every subscriber gone")
    monkeypatch.setattr(o.run, "emit", emit)
    with pytest.raises(_Boom):
        await o.execute()
    assert reg.RUN_TOOLS.get() is None
    assert receipts.LEDGER.get() is None


async def test_ledger_reset_when_persist_final_fails(live, monkeypatch):
    from app import receipts
    o = _orch(FakeLLM(plan_of(T("a"))), persist=_ok)

    async def fail():
        raise _Boom("store down")
    monkeypatch.setattr(o, "_persist_final", fail)
    with pytest.raises(_Boom):
        await o.execute()
    assert receipts.LEDGER.get() is None
    assert receipts.TASK.get() is None and receipts.AGENT.get() is None


async def test_next_run_inherits_neither_tools_nor_ledger_after_receipts_broken_failure(live, monkeypatch):
    from app import receipts
    first = _orch(FakeLLM(plan_of(T("a"))))
    _broken_ledger(first)

    async def emit(kind, data=None, *a, **k):
        raise _Boom("x")
    monkeypatch.setattr(first.run, "emit", emit)
    with pytest.raises(_Boom):
        await first.execute()
    live.append(_mcp("late"))  # registered between the two runs
    second = _orch(FakeLLM(plan_of(T("a"))))
    seen = {}
    real = second.run.emit

    async def emit2(kind, data=None, *a, **k):
        if kind == "run_started":
            seen["frozen"] = reg.frozen()
            seen["ledger"] = receipts.LEDGER.get()
        return await real(kind, data, *a, **k)
    monkeypatch.setattr(second.run, "emit", emit2)
    await second.execute()
    assert "mcp:t.late" in seen["frozen"]  # a fresh snapshot, not the first run's
    assert seen["ledger"] is second.ledger and seen["ledger"] is not first.ledger
    assert reg.RUN_TOOLS.get() is None and receipts.LEDGER.get() is None

