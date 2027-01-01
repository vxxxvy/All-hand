"""B-28: every search and read of the research manager is a registered read tool run through the tool registry's
gateway (tool_registry.call_data -> tool_contract.run): the owner's effective tier, the tool contract (schema,
per-run limit, usage-log check, timeout, retry, output verification) and its usage line. No direct path to a tool
implementation runs. Offline: the fake web of test_research_manager."""
from __future__ import annotations

import ast
import asyncio
import os
import pathlib

import pytest

from app import tool_contract, tool_registry, tools
from app.research import manager, registry
from tests.test_research_manager import HTML, Web, install, mgr, on, page  # noqa: F401

run = asyncio.run
GOAL = "ادرس أسعار القهوة الباردة والطلب عليها في السعودية"
URL = "https://shop.example/coffee"
RES = [{"title": "Cold coffee prices", "url": URL, "snippet": "prices of cold coffee in Saudi Arabia"}]
IMPLS = ("search_results", "world_bank", "fetch_raw")  # what the fake web replaces: the tools' implementations


def _setup(on, tiers: dict[str, str] | None = None, index: dict | None = None):  # noqa: F811
    """The fake web, each implementation wrapped to record whether it ran inside the registry's gateway, and the
    owner's tier overrides as the registry reads them (tool_registry.overrides, the policy file)."""
    web = Web({URL: (200, page("Cold coffee prices", "A can costs 7 SAR."), HTML)})
    install(on, web, search={"": RES}, wb="x", index=index)
    seen: list[tuple[str, str]] = []  # (implementation, the gateway marker when it ran)
    for name in IMPLS + ("fan_out",):
        mod = registry if name == "fan_out" else tools
        real = getattr(mod, name)

        def wrap(real=real, name=name):
            async def f(*a, **k):
                seen.append((name, tool_contract.GATEWAY.get()))
                return await real(*a, **k)
            return f
        on.setattr(mod, name, wrap())
    ov = {n: {"tier": t} for n, t in (tiers or {}).items()}
    # the owner's tightenings as the registry holds what the owner API wrote (_SIGNED), read by the real overrides():
    # rebinding overrides() itself is refused since audit report 20, H-3 (tool_contract.TIER_NAMES)
    p = tool_registry.policy_path()
    assert not os.path.exists(p)
    on.setitem(tool_registry._SIGNED, p, ov)
    tool_contract._MEM.clear()
    on.setattr(tool_registry, "writable", lambda: False)
    return web, seen


def _lines(tool, caller="research_manager"):
    return [r for r in tool_contract._MEM if r["tool"] == tool and r.get("caller", "agent") == caller]


EXPECTED_GATE = {"search_results": "web_search", "world_bank": "world_bank", "fetch_raw": "fetch_url",
                 "fan_out": "research_sources"}


def test_every_manager_search_and_read_runs_inside_the_gateway(on):  # noqa: F811
    web, seen = _setup(on)
    runs = []
    real_run = tool_contract.run

    async def counting(spec, args, runner):
        runs.append((spec.name, tool_contract.CALLER.get()))
        return await real_run(spec, args, runner)
    on.setattr(tool_contract, "run", counting)
    m = mgr(GOAL, max_rounds=1)
    run(m.run())
    assert web.hits.get(URL) and {n for n, _ in seen} >= {"search_results", "world_bank", "fetch_raw"}
    for impl, gate in seen:  # every implementation call happened inside the gateway of its own registered tool
        assert gate == EXPECTED_GATE[impl], (impl, gate)
    assert runs and all(c == "research_manager" for _, c in runs)
    n_search = sum(1 for n, _ in seen if n == "search_results")
    assert len(_lines("web_search")) == n_search == sum(1 for n, _ in runs if n == "web_search")
    assert sum(1 for n, _ in seen if n == "world_bank") == len(_lines("world_bank")) > 0
    reads = _lines("fetch_url")  # robots.txt and the page: each a fetch_url line through the contract
    assert reads and all(r["status"] == "ok" and r["attempts"] >= 1 and r.get("in_sha") for r in reads)
    assert sum(1 for n, _ in seen if n == "fetch_raw") == len(reads)


def test_specialized_sources_and_open_access_go_through_research_sources(on):  # noqa: F811
    idx = {"Crossref": [{"title": "Cold coffee demand Saudi Arabia", "url": "https://doi.org/10.1/x",
                         "snippet": "demand", "doi": "10.1/x"}]}
    on.setattr(manager.specialized, "available", lambda kind: ["Crossref"] if kind == "academic" else [])
    calls = []

    async def oa(doi):
        calls.append((doi, tool_contract.GATEWAY.get()))
        return []
    on.setattr(manager.specialized, "open_access", oa)
    _, seen = _setup(on, index=idx)
    m = mgr("لخص الدراسات العلمية عن الطلب على القهوة الباردة في السعودية", max_rounds=1)
    run(m.run())
    assert ("fan_out", "research_sources") in seen
    assert all(g == "research_sources" for _, g in calls)
    assert _lines("research_sources")


@pytest.mark.parametrize("tier", ["forbidden", "approval"])
@pytest.mark.parametrize("deny", ["web_search", "fetch_url", "world_bank", "research_sources"])
def test_a_tool_the_owner_took_off_auto_never_runs_for_the_manager(on, deny, tier):  # noqa: F811
    on.setattr(manager.specialized, "available", lambda kind: ["Crossref"] if kind == "academic" else [])
    web, seen = _setup(on, {deny: tier})
    m = mgr(GOAL + " والدراسات العلمية", max_rounds=1)
    run(m.run())
    impl = {v: k for k, v in EXPECTED_GATE.items()}[deny]
    assert not [1 for n, _ in seen if n == impl]  # its implementation never ran
    lines = _lines(deny)
    assert lines and all(r["status"] == "refused" and r["detail"] == f"tier {tier}" for r in lines)
    if deny == "web_search":
        assert any(s["error"] == "tool_not_auto:web_search" for s in m.state["searches"])
    if deny == "fetch_url":
        assert not web.hits.get(URL) and not web.hits.get("https://shop.example/robots.txt")
    if deny != "web_search":
        assert [1 for n, _ in seen if n == "search_results"]  # the others still run


def test_agent_calls_through_the_manager_are_recorded_as_the_agents(on):  # noqa: F811
    _, seen = _setup(on)
    m = mgr(GOAL, max_rounds=1)
    allowed = {"web_search", "fetch_url"}
    text, urls = run(m.agent_tool("fetch_url", {"url": URL}, allowed, "t1"))
    assert "A can costs 7 SAR." in text and isinstance(urls, list)
    text, urls = run(m.agent_tool("web_search", {"query": "cold coffee prices"}, allowed, "t1"))
    assert "Cold coffee prices" in text
    assert all(g == EXPECTED_GATE[n] for n, g in seen)
    assert len(_lines("fetch_url", "agent")) == 1 and len(_lines("web_search", "agent")) == 1
    assert not _lines("web_search")  # the agent's search is the agent's; the manager's own reads stay its own


def test_manager_and_agent_limits_are_counted_separately_and_enforced(on):  # noqa: F811
    _setup(on)
    lim = tool_contract.contract_of(tool_registry.get("world_bank")).limits.max_calls_per_run
    for _ in range(lim):
        text, data, st = run(tool_registry.call_data("world_bank", "SAU SP.POP.TOTL", tool_registry.MANAGER_TOOLS,
                                                     caller=tool_registry.MANAGER))
        assert st == "ok" and data
    text, data, st = run(tool_registry.call_data("world_bank", "SAU SP.POP.TOTL", tool_registry.MANAGER_TOOLS,
                                                 caller=tool_registry.MANAGER))
    assert st == "limit" and data is None
    text, data, st = run(tool_registry.call_data("world_bank", "SAU SP.POP.TOTL", {"world_bank"}))  # an agent's
    assert st == "ok"


def test_schema_is_enforced_before_anything_runs(on):  # noqa: F811
    _, seen = _setup(on)
    text, data, st = run(tool_registry.call_data("fetch_url", "file:///etc/passwd", tool_registry.MANAGER_TOOLS,
                                                 caller=tool_registry.MANAGER))
    assert st == "invalid_input" and data is None and not seen


# ------------------------------------------------------------------ direct paths are rejected
def test_call_builtin_outside_the_gateway_runs_nothing(on):  # noqa: F811
    _, seen = _setup(on)
    for name in ("fetch_url", "web_search", "world_bank", "research_sources", "calculate"):
        out = run(tools.call_builtin(name, {"value": "https://shop.example/coffee"}))
        assert out.startswith(tool_contract.ERROR_MARK) and "مرفوض" in out
    assert not seen


@pytest.mark.parametrize("name", sorted(tools.DATA))
def test_structured_forms_refuse_to_run_outside_the_gateway(on, name):  # noqa: F811
    _, seen = _setup(on)
    with pytest.raises(tools.NotThroughGateway):
        run(tools.DATA[name]("x", ""))
    assert not seen


@pytest.mark.parametrize("name", sorted(tools.DATA))
def test_structured_forms_refuse_inside_another_tools_gateway(on, monkeypatch, name):  # noqa: F811
    _, seen = _setup(on)

    async def probe(_n, _a):  # runs inside the gateway the registry opened for "calculate", which is not this tool's
        try:
            await tools.DATA[name]("x", "")
        except tools.NotThroughGateway:
            return "refused"
        return "ran"
    monkeypatch.setattr(tools, "call_builtin", probe)
    spec = tool_registry.get("calculate")
    eff = tool_registry.effective(spec)
    # the contract run admits the tool (reg.execute refuses to run outside one), then reg.execute opens the gateway
    text = run(tool_registry.call("calculate", {"program": "1+1"}, {"calculate"}))
    assert text == "refused"
    assert not seen


def test_call_data_refuses_unknown_unallowed_and_non_structured_tools(on):  # noqa: F811
    _, seen = _setup(on)
    for name, allowed in (("nope", {"nope"}), ("fetch_url", {"web_search"}), ("run_python", {"run_python"})):
        text, data, st = run(tool_registry.call_data(name, "print(1)", allowed))
        assert st == "refused" and data is None
    assert not seen
    assert {r["detail"] for r in tool_contract._MEM if r["status"] == "refused"} >= {"unknown", "role", "no data form"}


def test_manager_has_no_direct_path_to_a_tool(on):  # noqa: F811
    """The manager's research cannot reach an implementation except through the gateway: with the gateway
    replaced by a refusal, a full run performs no search and no read at all."""
    web, seen = _setup(on)

    async def refuse(name, args, allowed, caller="agent", mode=""):
        return "خطأ: مرفوض", None, "refused"
    on.setattr(tool_registry, "call_data", refuse)
    m = mgr(GOAL, max_rounds=1)
    run(m.run())
    assert not seen and not web.hits


TOOL_IMPLS = {"fetch_raw", "fetch_raw_httpx", "read_url", "search_results", "world_bank", "web_search", "fetch_url",
              "research_sources", "fan_out", "open_access", "call_builtin", "run_python", "run_shell", "calculate",
              "write_file", "read_file", "_ddg", "_ddg_html", "_wikipedia", "_gnews", "_tavily", "_brave"}
# Where a tool implementation may be called from: the tools themselves and the registry's executor; the provider
# registry and specialized clients (called by the tools); toolsmith (generated tools, run by tool_registry.execute).
ALLOWED_MODULES = {"app/tools.py", "app/tool_registry.py", "app/research/registry.py", "app/research/specialized.py"}


def test_no_module_calls_a_tool_implementation_directly():
    """Static check over app/: a call to a tool implementation (by attribute or by imported name) appears only in the
    modules that implement or execute tools. Everything else reaches a tool through tool_registry."""
    root = pathlib.Path(__file__).resolve().parents[1]
    bad = []
    for p in sorted((root / "app").rglob("*.py")):
        rel = p.relative_to(root).as_posix()
        if rel in ALLOWED_MODULES:
            continue
        tree = ast.parse(p.read_text(encoding="utf-8"))
        for n in ast.walk(tree):
            if isinstance(n, ast.ImportFrom) and (n.module or "").endswith("tools"):
                bad += [f"{rel}:{n.lineno} imports {a.name}" for a in n.names if a.name in TOOL_IMPLS]
            if isinstance(n, ast.Call):
                f = n.func
                if isinstance(f, ast.Attribute) and f.attr in TOOL_IMPLS:
                    base = ast.unparse(f.value)
                    if base.split(".")[-1] in ("tools", "registry", "specialized", "_tools"):
                        bad.append(f"{rel}:{n.lineno} {base}.{f.attr}")
    assert not bad, bad


# ------------------------------------------------------------------ the usage record is mandatory
def test_a_call_whose_usage_line_cannot_be_written_does_not_run(on, tmp_path):  # noqa: F811
    _, seen = _setup(on)
    on.setattr(tool_registry, "writable", lambda: True)
    on.setattr(tool_contract, "usage_path", lambda: str(tmp_path / "no-such-dir" / "tool_usage.jsonl"))
    before = dict(tool_contract.USAGE_STATE)
    text, data, st = run(tool_registry.call_data("web_search", "cold coffee", tool_registry.MANAGER_TOOLS,
                                                 caller=tool_registry.MANAGER))
    assert st == "refused" and data is None and not seen and "سجل استخدام" in text
    assert tool_contract.USAGE_STATE["refused_no_log"] == before["refused_no_log"] + 1
    assert tool_contract.USAGE_STATE["unrecorded"] > before["unrecorded"]  # the refusal's own line: counted too
    # the agents' path (tool_registry.call) is held to the same rule
    out = run(tool_registry.call("calculate", "1+1", {"calculate"}))
    assert out.startswith(tool_contract.ERROR_MARK) and "سجل استخدام" in out


def test_a_line_lost_after_the_call_is_counted_not_silent(on, tmp_path):  # noqa: F811
    on.setattr(tool_registry, "writable", lambda: True)
    on.setattr(tool_contract, "usage_path", lambda: str(tmp_path / "gone" / "u.jsonl"))
    before = tool_contract.USAGE_STATE["unrecorded"]
    e = tool_contract.log_usage({"at": 1.0, "tool": "web_search", "status": "ok"})
    assert e["durable"] is False and tool_contract.USAGE_STATE["unrecorded"] == before + 1
    assert e in tool_contract._MEM


def test_no_data_directory_refuses_every_tool_outside_the_test_mode(on, monkeypatch):  # noqa: F811
    """Review of 6dec8bdd: a missing or read-only data directory used to mean "in-memory log, run anyway". It is a
    refusal now; nothing runs whose record would vanish with the process."""
    _, seen = _setup(on)
    on.setattr(tool_registry, "writable", lambda: False)
    monkeypatch.delenv(tool_contract.EPHEMERAL_ENV, raising=False)
    before = tool_contract.USAGE_STATE["refused_no_log"]
    text, data, st = run(tool_registry.call_data("web_search", "cold coffee", tool_registry.MANAGER_TOOLS,
                                                 caller=tool_registry.MANAGER))
    assert st == "refused" and data is None and not seen and "سجل استخدام" in text
    assert tool_contract.USAGE_STATE["refused_no_log"] == before + 1
    out = run(tool_registry.call("calculate", "1+1", {"calculate"}))
    assert out.startswith(tool_contract.ERROR_MARK) and "سجل استخدام" in out
    assert "durable tool log unavailable" in tool_contract.audit_ready()


@pytest.mark.parametrize("env", ["production", "prod", "PRODUCTION"])
def test_the_ephemeral_flag_is_ignored_under_a_production_env(monkeypatch, env):
    monkeypatch.setattr(tool_registry, "writable", lambda: False)
    monkeypatch.setenv(tool_contract.EPHEMERAL_ENV, "1")
    monkeypatch.setenv("AGOS_ENV", env)
    assert not tool_contract.ephemeral_log_allowed() and tool_contract.audit_ready()


def test_the_ephemeral_flag_is_ignored_outside_pytest(monkeypatch):
    import sys
    monkeypatch.setattr(tool_registry, "writable", lambda: False)
    monkeypatch.setenv(tool_contract.EPHEMERAL_ENV, "1")
    monkeypatch.delitem(sys.modules, "_pytest")
    assert not tool_contract.ephemeral_log_allowed() and tool_contract.audit_ready()


def test_a_real_process_with_the_flag_and_no_data_dir_refuses(tmp_path):
    """The app as it runs in production: a plain Python process (no pytest), the flag set anyway, the data directory
    absent. audit_ready must refuse."""
    import subprocess
    import sys
    root = pathlib.Path(__file__).resolve().parents[1]
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AGOS_", "PYTEST"))}
    env.update(AGOS_TOOL_LOG_EPHEMERAL="1", AGOS_VAULT_PATH=str(tmp_path / "absent" / "vault.json"),
               PYTHONPATH=str(root))
    r = subprocess.run([sys.executable, "-c", "from app import tool_contract as t; print(repr(t.audit_ready()))"],
                       cwd=root, env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    assert "durable tool log unavailable" in r.stdout


def test_the_test_mode_itself_is_explicit(monkeypatch):
    monkeypatch.setattr(tool_registry, "writable", lambda: False)
    assert tool_contract.ephemeral_log_allowed() and tool_contract.audit_ready() == ""  # conftest sets the flag
    monkeypatch.delenv(tool_contract.EPHEMERAL_ENV)
    assert not tool_contract.ephemeral_log_allowed()


def test_the_usage_log_state_is_in_health():
    from app import main
    d = run(main._health_details())
    assert set(d["tool_usage_log"]) >= {"unrecorded", "refused_no_log", "last_error", "ready"}


def test_usage_lines_are_durable_through_the_gateway(on, tmp_path):  # noqa: F811
    _setup(on)
    on.setattr(tool_registry, "writable", lambda: True)
    on.setenv("AGOS_TOOLS_DIR", str(tmp_path))  # writable for real: the central receipt goes to the system ledger here
    tool_contract._unpin_tools_dir_for_tests()  # F-14: the directory is fixed at its first read; this test names its own
    p = tmp_path / "u.jsonl"
    on.setattr(tool_contract, "usage_path", lambda: str(p))
    text, data, st = run(tool_registry.call_data("web_search", "cold coffee", tool_registry.MANAGER_TOOLS,
                                                 caller=tool_registry.MANAGER))
    assert st == "ok" and data["results"]
    assert os.path.exists(p) and '"caller": "research_manager"' in p.read_text(encoding="utf-8")
