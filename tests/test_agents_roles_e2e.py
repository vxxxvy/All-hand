"""Phase 3: each of the 9 roles receives a task, runs a registered tool through the tool registry (tier + contract),
gets the real tool output back, returns a result, and leaves a receipt in the run's ledger; then all 9 together
under the orchestrator. Offline: web reads go to a fake web, run_python/calculate run for real."""
from __future__ import annotations

import asyncio
import json

import pytest

from app import agents, receipts, tool_contract, tool_registry, tools
from app.agents import ROLES, run_agent
from app.llm import extract_json
from app.orchestrator import Orchestrator, Run
from app.research import manager as research_manager
from tests.test_core import FakeLLM, plan_of
from tests.test_research_manager import HTML, Web, page

URL = "https://ref.example/page"
# role -> (registered tool it uses, input, text that only the real tool output contains)
CASES = {
    "researcher": ("web_search", {"query": "cold coffee saudi"}, "Cold coffee KSA"),
    "analyst": ("calculate", {"expression": "1200*0.15"}, "180"),
    "coder": ("run_python", {"code": "print(6*7)"}, "42"),
    "writer": ("calculate", {"expression": "35+7"}, "42"),
    "strategist": ("calculate", {"expression": "200000/12"}, "16"),
    "teacher": ("run_python", {"code": "print(sum(range(5)))"}, "10"),
    "designer": ("fetch_url", {"url": URL}, "Checkout in three steps"),
    "translator": ("fetch_url", {"url": URL}, "Checkout in three steps"),
    "assistant": ("web_search", {"query": "cold coffee saudi"}, "Cold coffee KSA"),
}


@pytest.fixture
def offline(monkeypatch):
    web = Web({URL: (200, page("Checkout patterns", "Checkout in three steps keeps buyers."), HTML)})
    monkeypatch.setattr(tools, "fetch_raw", web)

    async def search(q):
        return [{"title": "Cold coffee KSA", "url": URL, "snippet": "market"}], "Tavily", ""
    monkeypatch.setattr(tools, "search_results", search)
    monkeypatch.setattr(tools, "_resolve_public", lambda h: "93.184.216.34", raising=False)
    monkeypatch.setattr(tool_registry, "writable", lambda: False)
    tool_contract._MEM.clear()
    return web


def test_every_role_declares_only_registered_tools_and_has_at_least_one():
    reg = tool_registry.all_tools()
    for r in ROLES.values():
        assert r.tools, r.id
        assert set(r.tools) <= set(reg), (r.id, set(r.tools) - set(reg))


def test_designer_and_translator_do_not_start_the_research_manager():
    assert not ROLES["designer"].research_first and not ROLES["translator"].research_first
    assert all(ROLES[r].research_first for r in ROLES if r not in ("designer", "translator"))


@pytest.mark.parametrize("role", sorted(CASES))
def test_each_role_runs_a_registered_tool_and_leaves_a_receipt(offline, role):
    tool, args, marker = CASES[role]
    assert tool in agents.role_tools(ROLES[role], True)
    seen = []

    class L:
        n = 0

        async def chat_json(self, messages, **k):
            self.n += 1
            seen.append(messages[-1]["content"])
            if self.n == 1:
                return {"action": "tool", "tool": tool, "input": args}
            return {"action": "final", "output": f"done: {marker}", "confidence": 0.8}

    events = []

    async def emit(t, d):
        events.append((t, d))
    led = receipts.Ledger(f"run_{role}")
    tok = receipts.LEDGER.set(led)
    try:
        res = asyncio.run(run_agent(L(), ROLES[role], "task", "", emit, True))
    finally:
        receipts.LEDGER.reset(tok)
    assert res["output"] == f"done: {marker}"
    assert marker in seen[1]  # the real tool output reached the agent
    recs = [r for r in led.all() if r["kind"] == "tool" and r["tool"] == tool]
    assert len(recs) == 1 and recs[0]["ok"] and led.verify() == (True, None)
    assert any(t == "tool_result" and d.get("receipt") == recs[0]["id"] for t, d in events)
    assert [u for u in tool_contract._MEM if u["tool"] == tool and u["status"] == "ok"]  # through the registry gate


@pytest.mark.parametrize("role,tool", [("translator", "run_python"), ("designer", "run_shell"),
                                       ("assistant", "fetch_url"), ("writer", "web_search")])
def test_a_role_cannot_use_a_tool_it_was_not_given(offline, role, tool):
    class L:
        n = 0

        async def chat_json(self, messages, **k):
            self.n += 1
            return {"action": "tool", "tool": tool, "input": {"code": "print(1)", "url": URL, "query": "x"}} \
                if self.n == 1 else {"action": "final", "output": messages[-1]["content"][:300]}

    async def emit(*a):
        pass
    res = asyncio.run(run_agent(L(), ROLES[role], "task", "", emit, True))
    assert "غير متاحة" in res["output"]
    assert [u for u in tool_contract._MEM if u["tool"] == tool and u["status"] == "refused"]


def test_all_nine_roles_together_under_the_orchestrator(offline, monkeypatch):
    monkeypatch.setattr(research_manager, "ENABLED", False)  # agents call the registry directly here
    by_name = {r.name: rid for rid, r in ROLES.items()}
    tasks = [{"id": rid, "title": rid, "role": rid, "instructions": f"do {rid}", "acceptance": "ok",
              "depends_on": [] if rid == "researcher" else ["researcher"], "decompose": False} for rid in CASES]
    step: dict[str, int] = {}

    def agent(messages):
        sys = messages[0]["content"]
        rid = next(v for k, v in by_name.items() if f"دورك: {k}." in sys)
        step[rid] = step.get(rid, 0) + 1
        tool, args, marker = CASES[rid]
        if step[rid] == 1:
            return json.dumps({"action": "tool", "tool": tool, "input": args})
        assert marker in messages[-1]["content"]
        return json.dumps({"action": "final", "output": f"{rid}: {marker}", "confidence": 0.9})

    fake = FakeLLM(plan_of(*tasks), agent=agent)
    run = Run(goal="g", llm_public={}, can_exec=True)
    asyncio.run(Orchestrator(run, fake).execute())
    assert {k: v["status"] for k, v in run.tasks.items()} == {rid: "done" for rid in CASES}
    led = run._ledger
    assert led.verify() == (True, None)
    by_tool = led.summary()["by_tool"]
    for rid, (tool, _, _) in CASES.items():
        assert by_tool.get(tool), (rid, tool)
    results = [d for d in run.events if d["type"] == "tool_result"]
    assert len(results) == 9 and all(d.get("receipt") for d in results)


@pytest.mark.parametrize("roles,started", [(("translator",), False), (("designer", "translator"), False),
                                           (("translator", "researcher"), True)])
def test_research_manager_starts_only_for_research_roles(monkeypatch, roles, started):
    monkeypatch.setattr(research_manager, "ENABLED", True)
    made = []

    class RM:
        def __init__(self, *a, **k):
            made.append(1)
            self.state = {"budget": {}, "done": True}

        async def run(self):
            return self.state

        def to_dict(self):
            return self.state
    monkeypatch.setattr(research_manager, "ResearchManager", RM)
    run = Run(goal="ترجم هذا النص", llm_public={})
    o = Orchestrator(run, FakeLLM(plan_of()))
    asyncio.run(o.research([{"id": r, "role": r, "status": "pending"} for r in roles]))
    assert bool(made) is started
