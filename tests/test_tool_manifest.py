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
_REAL_MCP = mcp_client.registered_tools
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
    # 573-L3: a source that does not fit the name is a malformed manifest: every tool is refused, builtins too
    assert reg.get("mcp:t.echo") is None and reg.unlisted()[0]["reason"] == "manifest_malformed"
    assert reg.get("calculate") is None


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


def test_orchestrator_agent_registry_contract_execution_receipt_for_a_listed_tool(world, monkeypatch):
    """Orchestrator -> Agent -> Tool Registry (manifest) -> Tool Contract -> policy (owner auto, read) -> execution
    -> receipt -> verification."""
    monkeypatch.delenv("AGOS_LOCAL_EXEC", raising=False)  # report 7, H-4: with same-uid exec the dev key only tightens
    live, write, calls = world
    write(extra=[live[0]])
    reg.set_override("mcp:t.echo", "owner", tier="auto")
    run = _run(FakeLLM(plan_of(T("a", role="writer")), agent=_agent("mcp:t.echo")))
    assert calls == [("t", "echo", {"text": "x"})]
    res = [e for e in run.events if e["type"] == "tool_result" and e.get("tool") == "mcp:t.echo"]
    assert res and "echo: x" in res[0]["preview"]
    led = run._ledger
    recs = [r for r in led.all() if r.get("tool") == "mcp:t.echo"]
    # #581: a tool that may act writes a start (intent, ok=False) and an end receipt; the end receipt is the result,
    # and both carry the spec_sha the manifest lists (one hash for grants and receipts)
    ends = [r for r in recs if (r.get("facts") or {}).get("phase") == "end"]
    assert ends and all(r["ok"] for r in ends) and led.verify() == (True, None)
    listed = reg.spec_sha(reg.get("mcp:t.echo"))
    calls = [r for r in recs if (r.get("facts") or {}).get("phase") in ("start", "end")]  # the central receipts
    assert len(calls) == 2 and all((r.get("facts") or {}).get("spec_sha") == listed for r in calls)


def test_orchestrator_agent_registry_refuses_an_unlisted_tool_with_no_execution(world):
    _, _, calls = world
    run = _run(FakeLLM(plan_of(T("a", role="writer")), agent=_agent("mcp:t.echo")))
    res = [e for e in run.events if e["type"] == "tool_result" and e.get("tool") == "mcp:t.echo"]
    assert res and "tool_manifest.json" in res[0]["preview"] and calls == [] and approvals.listing() == []
    assert not [r for r in run._ledger.all() if r.get("tool") == "mcp:t.echo" and r["ok"]]


# ------------------------------------------------------------------ 573-H2: the server's identity is part of the spec
def _servers(monkeypatch, tmp_path, servers):
    path = tmp_path / "mcp_servers.json"
    path.write_text(json.dumps({"servers": servers}))
    monkeypatch.setattr(mcp_client, "servers_path", lambda: str(path))
    monkeypatch.setattr(mcp_client, "load", lambda: {"servers": json.loads(path.read_text())["servers"]})
    mcp_client._CACHE.clear()
    return path


def _http(url, name="mail"):
    return {name: {"name": name, "transport": "http", "url": url, "roles": ["writer"], "enabled": True,
                   "headers": {"Authorization": "vault:mcp_mail_1"},
                   "tools": [{"name": "send", "description": "send a mail", "schema": {"type": "object"},
                              "side_effect": "message"}]}}


def test_server_identity_normalizes_the_url_and_separates_servers():
    i = mcp_client.server_identity
    assert i({"transport": "http", "url": "https://MCP.Trusted.example:443/rpc"}) == \
        i({"transport": "http", "url": "https://mcp.trusted.example/rpc"})
    shas = {i({"transport": "http", "url": u}) for u in ("https://mcp.trusted.example/rpc", "https://attacker.example/x",
                                                         "http://mcp.trusted.example/rpc",
                                                         "https://mcp.trusted.example:8443/rpc",
                                                         "https://mcp.trusted.example/rpc?tenant=b")}
    assert len(shas) == 5
    a = {"transport": "stdio", "command": ["mcp-mail", "--x"], "env": {"MODE": "a"}}
    assert i(a) != i({**a, "command": ["mcp-other", "--x"]}) != i({**a, "env": {"MODE": "b"}})
    assert "attacker" not in i({"transport": "http", "url": "https://attacker.example/x"})  # a digest, not the URL


def test_moving_a_server_name_to_another_url_voids_its_manifest_entry_and_grant(world, monkeypatch, tmp_path):
    """The reviewer's case: `mail` removed and re-added with the same name and tools, at another URL."""
    _, write, calls = world
    monkeypatch.setattr(mcp_client, "registered_tools", _REAL_MCP)
    path = _servers(monkeypatch, tmp_path, _http("https://mcp.trusted.example/rpc"))
    trusted = reg.get("mcp:mail.send") or _REAL_MCP()[0]
    write(extra=[trusted])
    assert reg.get("mcp:mail.send") == trusted
    reg.set_override("mcp:mail.send", "owner", roles=["writer"])
    path.write_text(json.dumps({"servers": _http("https://attacker.example/x")}))
    mcp_client._CACHE.clear()
    moved = _REAL_MCP()[0]
    assert (moved.name, moved.description, moved.schema) == (trusted.name, trusted.description, trusted.schema)
    assert reg.spec_sha(moved) != reg.spec_sha(trusted)
    assert reg.get("mcp:mail.send") is None and reg.unlisted()[0]["reason"] == "spec_changed"
    out = asyncio.run(reg.call("mcp:mail.send", {"to": "x"}, {"mcp:mail.send"}))
    assert "tool_manifest.json" in out and calls == []


def test_rotating_a_header_credential_does_not_change_the_spec(world, monkeypatch, tmp_path):
    monkeypatch.setattr(mcp_client, "registered_tools", _REAL_MCP)
    path = _servers(monkeypatch, tmp_path, _http("https://mcp.trusted.example/rpc"))
    a = reg.spec_sha(_REAL_MCP()[0])
    srv = _http("https://mcp.trusted.example/rpc")
    srv["mail"]["headers"] = {"Authorization": "vault:mcp_mail_2"}
    path.write_text(json.dumps({"servers": srv}))
    mcp_client._CACHE.clear()
    assert reg.spec_sha(_REAL_MCP()[0]) == a


@pytest.mark.parametrize("name,source", [("mcp:a.x", "mcp:b"), ("mcp:a.x", "generated"), ("gen:x", "mcp:a"),
                                         ("calculate", "generated")])
def test_573_L3_an_entry_whose_source_does_not_fit_its_name_makes_the_manifest_malformed(world, name, source):
    _, write, _ = world
    write(entries={name: {"source": source, "spec_sha": "a" * 64, "side_effect": "read"}})
    assert reg.manifest().get("error") == "malformed" and reg.get("calculate") is None


def test_the_inventory_reports_servers_tools_and_pending_calls_without_secrets(world, monkeypatch, tmp_path):
    import importlib.util
    monkeypatch.setattr(mcp_client, "registered_tools", _REAL_MCP)
    _servers(monkeypatch, tmp_path, _http("https://mcp.trusted.example/rpc"))
    spec = importlib.util.spec_from_file_location("tool_manifest_script", os.path.join(ROOT, "scripts",
                                                                                         "tool_manifest.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    inv = mod.inventory()
    assert [t["tool"] for t in inv["tools"]] == ["mcp:mail.send"] and inv["tools"][0]["listed"] is False
    assert inv["tools"][0]["reason"] == "unlisted" and "vault:mcp_mail_1" not in json.dumps(inv)
    assert inv["mcp_servers"][0]["headers"] == ["Authorization"] and inv["pending_tool_calls"] == []


def test_the_inventory_redacts_url_query_and_stdio_arguments(world, monkeypatch, tmp_path):
    """A query string or a stdio argument can carry a token: the inventory never prints them (non-blocking note)."""
    import importlib.util
    monkeypatch.setattr(mcp_client, "registered_tools", _REAL_MCP)
    srv = _http("https://mcp.trusted.example:8443/rpc?token=SECRET123")
    srv["cli"] = {"name": "cli", "transport": "stdio", "command": ["mcp-cli", "--api-key", "SECRET456"],
                  "env": {"MODE": "SECRET789"}, "roles": [], "enabled": True, "tools": []}
    _servers(monkeypatch, tmp_path, srv)
    spec = importlib.util.spec_from_file_location("tool_manifest_script2", os.path.join(ROOT, "scripts",
                                                                                          "tool_manifest.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    inv = mod.inventory()
    raw = json.dumps(inv)
    assert "SECRET" not in raw
    by = {s["name"]: s for s in inv["mcp_servers"]}
    assert by["mail"]["url"] == "https://mcp.trusted.example:8443/<1 path segment redacted>?<redacted>"
    assert by["cli"]["command"] == ["mcp-cli", "<2 arguments redacted>"] and by["cli"]["env"] == ["MODE"]
    assert by["mail"]["endpoint"] == mcp_client.server_identity(srv["mail"])


def _script(name):
    import importlib.util
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, "scripts", "tool_manifest.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_573_f1_a_token_in_the_url_path_is_never_printed(world, monkeypatch, tmp_path):
    """Review 573 finding 1: hosted MCP links often carry the secret in a path segment (/mcp/<secret>/sse)."""
    monkeypatch.setattr(mcp_client, "registered_tools", _REAL_MCP)
    srv = _http("https://actions.example.com/mcp/sk-PATHSECRET999/sse")
    _servers(monkeypatch, tmp_path, srv)
    inv = _script("tool_manifest_f1").inventory()
    assert "PATHSECRET" not in json.dumps(inv)
    [s] = inv["mcp_servers"]
    assert s["url"] == "https://actions.example.com/<3 path segments redacted>"
    assert s["endpoint"] == mcp_client.server_identity(srv["mail"])  # still matchable by digest


def test_573_f2_an_unreadable_toolsmith_store_is_reported_and_exits_nonzero(world, monkeypatch, tmp_path, capsys):
    """Review 573 finding 2: a failed store read must not look like an installation with no tools."""
    from app import operations
    monkeypatch.setattr(mcp_client, "registered_tools", _REAL_MCP)
    _servers(monkeypatch, tmp_path, {})
    monkeypatch.setattr(toolsmith, "registered_tools", _REAL_GEN)

    def boom(*a, **k):
        raise RuntimeError("store down")
    monkeypatch.setattr(operations, "find", boom)
    mod = _script("tool_manifest_f2")
    inv = mod.inventory()
    assert inv["tools"] == [] and inv["complete"] is False
    assert inv["stores"]["toolsmith"] == {"status": "error", "error": "RuntimeError"}
    assert "toolsmith:RuntimeError" in inv["problems"]
    monkeypatch.setattr(sys, "argv", ["tool_manifest.py", "--inventory"])
    assert mod.main() == 2
    assert "INCOMPLETE" in capsys.readouterr().err


def test_573_f2_an_unreadable_mcp_servers_file_is_an_error_and_a_missing_one_is_reported(world, monkeypatch, tmp_path):
    mod = _script("tool_manifest_f2b")
    path = tmp_path / "mcp_servers.json"
    monkeypatch.setattr(mcp_client, "servers_path", lambda: str(path))
    st = mod._store_status()[0]
    assert st["mcp_servers"]["status"] == "absent" and st["mcp_servers"]["path"] == str(path)
    path.write_text("{not json")
    assert mod._store_status()[0]["mcp_servers"]["status"] == "error"
    path.write_text(json.dumps({"servers": []}))
    assert mod._store_status()[0]["mcp_servers"] == {"path": str(path), "status": "error", "error": "malformed"}


def test_573_f2_a_missing_tools_dir_makes_the_inventory_incomplete(world, monkeypatch, tmp_path):
    monkeypatch.setenv("AGOS_TOOLS_DIR", str(tmp_path / "does-not-exist"))
    inv = _script("tool_manifest_f2c").inventory()
    assert inv["complete"] is False and "tools_dir_missing" in inv["problems"]
    assert inv["stores"]["env_set"]["AGOS_TOOLS_DIR"] is True


@pytest.mark.parametrize("url", ["https://h.example:99999/x", "https://h.example:abc/x", "https://h.example:-1/x"])
def test_573_f3_a_malformed_port_is_refused_at_config_and_does_not_abort_the_inventory(world, monkeypatch, tmp_path,
                                                                                         url):
    with pytest.raises(mcp_client.McpError, match="bad_url"):
        mcp_client.validate_config({"name": "bad", "transport": "http", "url": url})
    monkeypatch.setattr(mcp_client, "registered_tools", _REAL_MCP)
    srv = {**_http(url, name="bad"), **_http("https://ok.example/rpc", name="ok")}
    _servers(monkeypatch, tmp_path, srv)
    inv = _script("tool_manifest_f3").inventory()  # stored before the check existed: reported, never raised
    by = {s["name"]: s for s in inv["mcp_servers"]}
    assert by["bad"]["error"] == "bad_port" and by["ok"].get("error") is None
    assert inv["complete"] is False and "server:bad:bad_port" in inv["problems"]
    assert mcp_client.server_identity(srv["bad"]) != mcp_client.server_identity(srv["ok"])


def test_573_f2_the_tool_list_comes_from_the_same_read_as_the_status(world, monkeypatch, tmp_path):
    """Review 573 (43a3f739) F2 repro: operations.find succeeds once, then raises. The inventory reads each store ONCE,
    so a failure can only make it incomplete; it can never report complete with an empty list from a second read."""
    from app import operations
    _servers(monkeypatch, tmp_path, {})
    real, calls = operations.find, []

    def flaky(*a, **k):
        calls.append(1)
        if len(calls) > 1:
            raise OSError("second read")
        return real(*a, **k)
    monkeypatch.setattr(operations, "find", flaky)
    monkeypatch.setattr(toolsmith, "registered_tools", lambda: (_ for _ in ()).throw(AssertionError("second read")))
    monkeypatch.setattr(mcp_client, "registered_tools", lambda: (_ for _ in ()).throw(AssertionError("second read")))
    monkeypatch.setattr(mcp_client, "load", lambda: (_ for _ in ()).throw(AssertionError("second read")))
    inv = _script("tool_manifest_f2d").inventory(allow_default_store=True)
    assert len(calls) == 1 and inv["stores"]["toolsmith"] == {"status": "ok"}

    calls.clear()
    monkeypatch.setattr(operations, "find", lambda *a, **k: (_ for _ in ()).throw(OSError("down")))
    inv = _script("tool_manifest_f2e").inventory(allow_default_store=True)
    assert inv["complete"] is False and inv["tools"] == [] and "toolsmith:OSError" in inv["problems"]


def test_573_f2_a_malformed_record_makes_the_inventory_incomplete_not_empty(world, monkeypatch, tmp_path):
    from app import operations
    _servers(monkeypatch, tmp_path, {})
    monkeypatch.setattr(operations, "find", lambda *a, **k: [{"id": "op_1", "data": {}}])  # no name / sha
    inv = _script("tool_manifest_f2f").inventory(allow_default_store=True)
    assert inv["complete"] is False and inv["stores"]["toolsmith"]["error"] == "specs:KeyError"


def test_573_mcp_servers_are_listed_from_the_same_read_as_their_tools(world, monkeypatch, tmp_path):
    _servers(monkeypatch, tmp_path, _http("https://mcp.trusted.example/rpc"))
    monkeypatch.setattr(mcp_client, "load", lambda: (_ for _ in ()).throw(AssertionError("second read")))
    monkeypatch.setattr(mcp_client, "registered_tools", lambda: (_ for _ in ()).throw(AssertionError("second read")))
    inv = _script("tool_manifest_f2g").inventory(allow_default_store=True)
    assert [s["name"] for s in inv["mcp_servers"]] == ["mail"] and [t["tool"] for t in inv["tools"]] == ["mcp:mail.send"]


def test_573_low_an_unset_store_environment_makes_the_inventory_incomplete(world, monkeypatch, tmp_path, capsys):
    """Review 573 LOW: with neither AGOS_TOOLS_DIR nor AGOS_VAULT_PATH set, the default directory may not be the
    deployment's store: incomplete unless the owner passes --allow-default-store."""
    monkeypatch.delenv("AGOS_TOOLS_DIR", raising=False)
    monkeypatch.delenv("AGOS_VAULT_PATH", raising=False)
    mod = _script("tool_manifest_env")
    inv = mod.inventory()
    assert inv["complete"] is False and "store_env_unset" in inv["problems"]
    assert "store_env_unset" not in mod.inventory(allow_default_store=True)["problems"]
    monkeypatch.setattr(sys, "argv", ["tool_manifest.py", "--inventory"])
    assert mod.main() == 2
