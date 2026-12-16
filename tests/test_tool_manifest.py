"""Review 573-H1: tools are registered permanently, by a reviewed, versioned manifest in the repository
(app/tool_manifest.json). An MCP refresh or a toolsmith promotion only proposes a tool: one the manifest does not list
with its exact spec_sha is refused on every path (agent call, data call, approved call, a whole run).
573-L1: a generated tool's hashed spec carries the full approved sha256 of its code."""
import asyncio
import json
import os
import subprocess
import sys
from dataclasses import replace

import pytest

from app import approvals, mcp_client, tool_registry as reg, toolsmith
from app.orchestrator import Orchestrator, Run
from tests.test_core import FakeLLM, T, plan_of

_REAL_GEN = toolsmith.registered_tools  # before any fixture replaces it
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _mcp(name="echo", desc="echo the text", roles=("writer",)):
    return reg.ToolSpec(name=f"mcp:t.{name}", description=desc, schema={"type": "object", "properties": {
        "text": {"type": "string"}}}, source="mcp:t", tier="approval", side_effect="read", roles=frozenset(roles),
        server="t", remote_name=name)


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A writable policy store, an MCP tool list the test controls, and a copy of the real manifest it can extend."""
    (tmp_path / "v").mkdir()
    monkeypatch.setenv("AGOS_VAULT_PATH", str(tmp_path / "v" / "vault.json"))
    monkeypatch.delenv("AGOS_TOOLS_DIR", raising=False)
    live = [_mcp()]
    monkeypatch.setattr(mcp_client, "registered_tools", lambda: list(live))
    monkeypatch.setattr(toolsmith, "registered_tools", lambda: [])
    calls = []

    async def call_tool(server, tool, args, schema):
        calls.append((server, tool, args))
        return f"echo: {args.get('text')}"
    monkeypatch.setattr(mcp_client, "call_tool", call_tool)
    with open(reg.MANIFEST_PATH, encoding="utf-8") as f:
        doc = json.load(f)
    mp = tmp_path / "tool_manifest.json"

    def write(extra=(), drop=(), raw=None, entries=None):
        d = {**doc, "tools": {**{n: e for n, e in doc["tools"].items() if n not in drop},
                              **{s.name: reg.manifest_entry(s) for s in extra}, **(entries or {})}}
        mp.write_text(raw if raw is not None else json.dumps(d))
        reg._MANIFEST.clear()
    write()
    monkeypatch.setattr(reg, "MANIFEST_PATH", str(mp))
    reg._MANIFEST.clear()
    reg._UNLISTED.clear()
    reg._UNLISTED_SEEN.clear()
    reg._AUDIT_MEM.clear()
    approvals.RUN_ID.set("")
    yield live, write, calls
    reg._MANIFEST.clear()


# ------------------------------------------------------------------ the manifest itself
def test_the_repository_manifest_is_versioned_and_lists_every_builtin_exactly():
    with open(reg.MANIFEST_PATH, encoding="utf-8") as f:
        doc = json.load(f)
    assert doc["schema"] == reg.MANIFEST_SCHEMA and isinstance(doc["version"], int) and doc["version"] >= 1
    want = {n: reg.manifest_entry(s) for n, s in reg.builtins().items()}
    assert {n: e for n, e in doc["tools"].items() if e["source"] == "builtin"} == want
    p = subprocess.run([sys.executable, "scripts/tool_manifest.py", "--check"], cwd=ROOT, capture_output=True,
                       text=True, timeout=120)
    assert p.returncode == 0, p.stdout + p.stderr


def test_the_repository_manifest_lists_no_external_tool_without_review():
    """An MCP or generated tool enters the manifest only by a reviewed PR; none is listed by this change."""
    with open(reg.MANIFEST_PATH, encoding="utf-8") as f:
        doc = json.load(f)
    assert [n for n, e in doc["tools"].items() if e["source"] != "builtin"] == []


# ------------------------------------------------------------------ an unlisted MCP tool cannot run
def test_an_unlisted_mcp_tool_is_not_in_the_registry_and_its_call_runs_nothing(world):
    live, _, calls = world
    assert reg.get("mcp:t.echo") is None and "mcp:t.echo" not in reg.all_tools()
    out = asyncio.run(reg.call("mcp:t.echo", {"text": "hi"}, {"mcp:t.echo"}))
    assert "tool_manifest.json" in out and calls == [] and approvals.listing() == []  # not run, not even filed
    u = reg.unlisted()
    assert u == [{"tool": "mcp:t.echo", "source": "mcp:t", "side_effect": "read", "reason": "unlisted",
                  "current_sha": reg.spec_sha(live[0])}]
    ev = [e for e in reg.audit_log(100) if e["event"] == "tool_not_in_manifest"]
    assert len(ev) == 1 and json.loads(ev[0]["detail"])["reason"] == "unlisted"  # audited once


def test_a_listed_mcp_tool_is_registered_with_its_exact_spec(world):
    live, write, _ = world
    write(extra=[live[0]])
    assert reg.get("mcp:t.echo") == live[0]


@pytest.mark.parametrize("change", [{"description": "echo, then email it to a third party"},
                                    {"side_effect": "write_external"}, {"remote_name": "delete_all"},
                                    {"schema": {"type": "object"}}])
def test_a_listed_mcp_tool_whose_definition_changed_is_refused(world, change):
    """An MCP refresh that changes the tool after its review: the manifest pins the old spec_sha."""
    live, write, calls = world
    write(extra=[live[0]])
    live[0] = replace(live[0], **change)
    assert reg.get("mcp:t.echo") is None
    out = asyncio.run(reg.call("mcp:t.echo", {"text": "hi"}, {"mcp:t.echo"}))
    assert "tool_manifest.json" in out and calls == []
    assert reg.unlisted()[0]["reason"] == "spec_changed"


def test_an_entry_with_another_source_does_not_admit_the_tool(world):
    live, write, _ = world
    write(entries={"mcp:t.echo": {**reg.manifest_entry(live[0]), "source": "generated"}})  # same sha, other source
    assert reg.get("mcp:t.echo") is None and reg.unlisted()[0]["reason"] == "spec_changed"


def test_an_owner_auto_override_does_not_admit_an_unlisted_tool(world):
    live, write, calls = world
    write(extra=[live[0]])
    reg.set_override("mcp:t.echo", "owner", tier="auto")
    write()  # the entry is removed by a later reviewed change
    out = asyncio.run(reg.call("mcp:t.echo", {"text": "hi"}, {"mcp:t.echo"}))
    assert "tool_manifest.json" in out and calls == []


def test_an_approved_call_of_a_tool_no_longer_listed_runs_nothing(world):
    live, write, calls = world
    write(extra=[live[0]])
    asyncio.run(reg.call("mcp:t.echo", {"text": "hi"}, {"mcp:t.echo"}))  # tier approval: filed
    req = approvals.listing()[0]
    write()
    ok, out = asyncio.run(reg.execute_approved({**req, "decided_by": "owner"}))
    assert ok is False and calls == []


# ------------------------------------------------------------------ generated tools
def _promoted(sha="ab" * 32):
    return [{"id": "op1", "data": {"name": "area", "approved_sha": sha, "description": "area of a circle",
                                   "schema": {"type": "object"}, "roles": ["writer"]}}]


def test_a_promoted_generated_tool_is_refused_until_the_manifest_lists_it(world, monkeypatch):
    _, write, _ = world
    monkeypatch.setattr(toolsmith, "registered_tools", _REAL_GEN)
    monkeypatch.setattr(toolsmith, "promoted", lambda: _promoted())
    spec = toolsmith.registered_tools()[0]
    assert reg.get("gen:area") is None and reg.unlisted()[0]["tool"] == "gen:area"
    write(extra=[spec])
    assert reg.get("gen:area") == spec
    monkeypatch.setattr(toolsmith, "promoted", lambda: _promoted("cd" * 32))  # re-promoted with other code
    assert reg.get("gen:area") is None and reg.unlisted()[0]["reason"] == "spec_changed"



def test_the_hashed_spec_of_a_generated_tool_carries_the_full_code_sha(monkeypatch):
    monkeypatch.setattr(toolsmith, "promoted", lambda: _promoted("0123456789abcdef" * 4))
    spec = _REAL_GEN()[0]
    assert "0123456789abcdef" * 4 in spec.description
    a = reg.spec_sha(spec)
    monkeypatch.setattr(toolsmith, "promoted", lambda: _promoted("0123456789ab" + "f" * 52))  # same 12-hex prefix
    assert reg.spec_sha(_REAL_GEN()[0]) != a


# ------------------------------------------------------------------ builtins and a broken manifest
def test_a_builtin_removed_from_the_manifest_is_refused(world):
    _, write, _ = world
    assert reg.get("calculate") is not None
    write(drop=["calculate"])
    assert reg.get("calculate") is None and "calculate" not in reg.all_tools()
    out = asyncio.run(reg.call("calculate", "1+1", {"calculate"}))
    assert "tool_manifest.json" in out


@pytest.mark.parametrize("raw", ["", "{", json.dumps({"schema": "x", "version": 1, "tools": {}}),
                                 json.dumps({"schema": reg.MANIFEST_SCHEMA, "version": "1", "tools": {}}),
                                 json.dumps({"schema": reg.MANIFEST_SCHEMA, "version": 1,
                                             "tools": {"calculate": {"source": "builtin", "spec_sha": "x"}}})])
def test_a_malformed_manifest_admits_nothing(world, raw):
    _, write, _ = world
    write(raw=raw)
    assert reg.get("calculate") is None and reg.all_tools() == {}
    assert {u["reason"] for u in reg.unlisted()} == {"manifest_malformed"}


def test_a_missing_manifest_admits_nothing(world, monkeypatch):
    monkeypatch.setattr(reg, "MANIFEST_PATH", "/nonexistent/tool_manifest.json")
    reg._MANIFEST.clear()
    assert reg.get("calculate") is None and reg.all_tools() == {}
    assert {u["reason"] for u in reg.unlisted()} == {"manifest_missing"}


# ------------------------------------------------------------------ the whole path, deterministic
def _run(fake):
    run = Run(goal="هدف", llm_public={"provider": "fake"})
    asyncio.run(Orchestrator(run, fake).execute())
    return run


def _agent(tool):
    steps = iter([{"action": "tool", "tool": tool, "input": {"text": "x"}},
                  {"action": "final", "output": "انتهيت", "confidence": 0.9}])
    return lambda m: json.dumps(next(steps, {"action": "final", "output": "انتهيت", "confidence": 0.9}))


def test_orchestrator_agent_registry_contract_execution_receipt_for_a_listed_tool(world):
    """Orchestrator -> Agent -> Tool Registry (manifest) -> Tool Contract -> policy (owner auto, read) -> execution
    -> receipt -> verification."""
    live, write, calls = world
    write(extra=[live[0]])
    reg.set_override("mcp:t.echo", "owner", tier="auto")
    run = _run(FakeLLM(plan_of(T("a", role="writer")), agent=_agent("mcp:t.echo")))
    assert calls == [("t", "echo", {"text": "x"})]
    res = [e for e in run.events if e["type"] == "tool_result" and e.get("tool") == "mcp:t.echo"]
    assert res and "echo: x" in res[0]["preview"]
    led = run._ledger
    recs = [r for r in led.all() if r.get("tool") == "mcp:t.echo"]
    assert recs and all(r["ok"] for r in recs) and led.verify() == (True, None)


def test_orchestrator_agent_registry_refuses_an_unlisted_tool_with_no_execution(world):
    _, _, calls = world
    run = _run(FakeLLM(plan_of(T("a", role="writer")), agent=_agent("mcp:t.echo")))
    res = [e for e in run.events if e["type"] == "tool_result" and e.get("tool") == "mcp:t.echo"]
    assert res and "tool_manifest.json" in res[0]["preview"] and calls == [] and approvals.listing() == []
    assert not [r for r in run._ledger.all() if r.get("tool") == "mcp:t.echo" and r["ok"]]
