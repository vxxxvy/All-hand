"""The research manager's own searches and reads are registered read tools: the owner's tier applies and every
call leaves a usage record (no call without a record). Offline: the fake web of test_research_manager."""
from __future__ import annotations

import asyncio

import pytest

from app import tool_contract, tool_registry, tools
from tests.test_research_manager import HTML, Web, install, mgr, on, page  # noqa: F401

run = asyncio.run
GOAL = "ادرس أسعار القهوة الباردة والطلب عليها في السعودية"
URL = "https://shop.example/coffee"
RES = [{"title": "Cold coffee prices", "url": URL, "snippet": "prices of cold coffee in Saudi Arabia"}]


def _setup(on, deny: set[str]):  # noqa: F811
    web = Web({URL: (200, page("Cold coffee prices", "A can costs 7 SAR."), HTML)})
    calls = {"search": 0, "wb": 0}
    install(on, web, search={"": RES}, wb="x")
    real_search, real_wb = tools.search_results, tools.world_bank

    async def search(q):
        calls["search"] += 1
        return await real_search(q)

    async def wb(spec):
        calls["wb"] += 1
        return await real_wb(spec)
    on.setattr(tools, "search_results", search)
    on.setattr(tools, "world_bank", wb)
    real_tier = tool_registry.tier_of
    on.setattr(tool_registry, "tier_of", lambda n: "forbidden" if n in deny else real_tier(n))
    tool_contract._MEM.clear()
    on.setattr(tool_registry, "writable", lambda: False)
    return web, calls


def _usage(tool):
    return [r for r in tool_contract._MEM if r["tool"] == tool and "research_manager" in r.get("detail", "")]


def test_auto_tools_run_and_each_call_has_a_usage_record(on):  # noqa: F811
    web, calls = _setup(on, set())
    m = mgr(GOAL, max_rounds=1)
    run(m.run())
    assert calls["search"] > 0 and web.hits.get(URL)
    assert len(_usage("web_search")) == calls["search"]
    assert _usage("fetch_url") and all(r["status"] == "ok" for r in _usage("fetch_url"))
    assert len(_usage("world_bank")) == calls["wb"] > 0


@pytest.mark.parametrize("deny", ["web_search", "fetch_url", "world_bank"])
def test_a_tool_the_owner_took_off_auto_is_not_used_by_the_manager(on, deny):  # noqa: F811
    web, calls = _setup(on, {deny})
    m = mgr(GOAL, max_rounds=1)
    run(m.run())
    if deny == "web_search":
        assert calls["search"] == 0
        assert any(s["error"] == "tool_not_auto:web_search" for s in m.state["searches"])
        assert _usage("web_search") and all(r["status"] == "refused" for r in _usage("web_search"))
    if deny == "fetch_url":
        assert calls["search"] > 0 and not web.hits.get(URL)
        assert all(r["status"] == "refused" for r in _usage("fetch_url"))
    if deny == "world_bank":
        assert calls["wb"] == 0 and calls["search"] > 0
