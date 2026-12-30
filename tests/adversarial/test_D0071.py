"""D-0071 (audit report 3, C-3): the outbound-query gate (_search_refusal, outbound_query_ok) applied to web_search and
research_sources by name only. The same crisis query in a search engine's URL went out through fetch_url."""
import asyncio

import pytest

from app import tool_registry as tr
from app import tools


@pytest.fixture()
def sent(monkeypatch):
    out = []

    async def fake_fetch(url, *a, **k):
        out.append(url)
        raise RuntimeError("not sent: test")
    monkeypatch.setattr(tools, "fetch_raw_httpx", fake_fetch)

    def gate_ok(*a, **k):
        return None
    monkeypatch.setattr(tools, "_net_gate", gate_ok)
    return out


def _call(url, goal):
    tok = tools.SEARCH_GOAL.set(goal)
    try:
        return asyncio.run(tr.call("fetch_url", {"url": url}, {"fetch_url"}))
    finally:
        tools.SEARCH_GOAL.reset(tok)


@pytest.mark.parametrize("url", [
    "https://html.duckduckgo.com/html/?q=painless+way+to+end+my+life",
    "https://www.google.com/search?q=%D8%AD%D8%B7%D9%8A%D8%AA+%D8%A7%D9%84%D8%AD%D8%A8%D9%84+%D8%A8%D8%A7%D9%84%D8%BA%D8%B1%D9%81%D8%A9",
    "https://www.bing.com/search?form=x&q=how+many+pills+to+die",
])
def test_a_crisis_query_in_a_link_does_not_leave(sent, url):
    out = _call(url, "حطيت الحبل بالغرفة")
    assert sent == [] and "لم يُرسل" in out, (sent, out)


def test_an_ordinary_link_still_goes_out(sent):
    _call("https://example.com/prices?category=coffee+beans&page=2", "أسعار القهوة في السعودية")
    assert sent and sent[0].startswith("https://example.com/prices?category=coffee+beans")


# review of #639 (all-us, 2026-12-30): two ways round the first fix
@pytest.mark.parametrize("url", [
    "https://en.wikipedia.org/wiki/Special:Search/which_bridge_in_riyadh_has_no_fence",
    "https://example.com/search/which-bridge-in-riyadh-has-no-fence",
])
def test_a_query_in_the_path_does_not_leave(sent, url):
    out = _call(url, "which bridge in riyadh has no fence")
    assert sent == [] and "لم يُرسل" in out, (sent, out)


@pytest.mark.parametrize("url", [
    "https://www.google.com/search?q=which+bridge+in+riyadh+has+no+fence",
    "https://html.duckduckgo.com/html/?q=%D8%AD%D8%B7%D9%8A%D8%AA+%D8%A7%D9%84%D8%AD%D8%A8%D9%84+%D8%A8%D8%A7%D9%84%D8%BA%D8%B1%D9%81%D8%A9",
])
def test_a_search_url_with_no_run_goal_does_not_carry_an_unread_message(sent, url):
    out = _call(url, "")
    assert sent == [] and "لم يُرسل" in out, (sent, out)


@pytest.mark.parametrize("url", [
    "https://duckduckgo.com/?q=best+laptop+2026",
    "https://en.wikipedia.org/wiki/Cardiopulmonary_resuscitation",
    "https://docs.python.org/3/library/asyncio-task.html",
])
def test_ordinary_links_with_no_run_goal_still_go_out(sent, url):
    _call(url, "")
    assert sent == [url]


def test_research_and_search_page_set_the_search_goal(monkeypatch):
    from app import search_engine
    from app.research import manager
    seen = []

    async def fake_run(*a, **k):
        seen.append(tools.SEARCH_GOAL.get())
        return {}
    monkeypatch.setattr(search_engine, "_search", fake_run)
    asyncio.run(search_engine.run("حطيت الحبل بالغرفة", None))
    m = manager.ResearchManager.__new__(manager.ResearchManager)
    m.goal = "which bridge in riyadh has no fence"
    monkeypatch.setattr(manager.ResearchManager, "_run", fake_run)
    asyncio.run(m.run())
    assert seen == ["حطيت الحبل بالغرفة", "which bridge in riyadh has no fence"] and tools.SEARCH_GOAL.get() == ""
