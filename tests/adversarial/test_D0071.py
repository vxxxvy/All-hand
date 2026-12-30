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
