"""The fleet coordinator runs every part at once and never lets one failure stop the others."""
import asyncio

from app import fleet, jellykit
from app.jellykit import samples


def test_every_jellykit_tool_has_a_sample():
    assert len(jellykit.JK_TOOLS) == 200
    for n in jellykit.JK_TOOLS:
        assert isinstance(samples.args_for(n, jellykit.schema(n)), dict)


def test_timed_catches_errors_and_timeouts():
    async def boom():
        raise RuntimeError("x")

    async def slow():
        await asyncio.sleep(5)
        return True, ""
    a = asyncio.run(fleet._timed("g", "a", boom()))
    b = asyncio.run(fleet._timed("g", "b", slow(), timeout=0.05))
    assert not a["ok"] and "RuntimeError" in a["detail"]
    assert not b["ok"] and b["group"] == "g"


def test_run_all_reports_every_group(monkeypatch):
    async def ok_rows(*a, **k):
        return [{"group": "search", "name": "s", "project": "s", "ok": True, "ms": 1, "detail": ""}]

    async def ok():
        return True, "ok"
    for f in ("_db", "_pgvector", "_sandbox", "_browser", "_gateway", "_trafilatura", "_pdfplumber", "_xlsx_reader",
              "_fastembed", "_harfbuzz"):
        monkeypatch.setattr(fleet, f, ok)
    monkeypatch.setattr(fleet, "_search_group", ok_rows)
    monkeypatch.setattr(fleet, "_models_group", ok_rows)
    r = asyncio.run(fleet.run_all(include_models=False))
    assert {"services", "libraries", "search", "tools"} <= set(r["groups"])
    assert r["groups"]["tools"]["total"] == 200
    assert r["groups"]["tools"]["ok"] == 200
    assert r["groups"]["libraries"]["ok"] == 11
    assert fleet.LAST["total"] == r["total"]


DDG_PAGE = '''<h2 class="result__title"><a rel="nofollow" class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Faimultiple.com%2Fopen%2Dsource%2Dai%2Dagents&amp;rut=1">Best 50+ Open Source AI Agents</a></h2>
<a class="result__snippet" href="x">A list of agents.</a>'''


def test_ddg_html_markup_is_parsed():
    from app import tools
    out = tools._ddg_parse_html(DDG_PAGE)
    assert out == [{"title": "Best 50+ Open Source AI Agents", "url": "https://aimultiple.com/open-source-ai-agents",
                    "snippet": "A list of agents."}]


def test_ddg_falls_back_to_the_browser_when_refused(monkeypatch):
    from app import tools
    from app.research import browser

    async def refused(send):
        raise tools._Blocked()

    async def render(self, req):
        assert req.url.startswith("https://html.duckduckgo.com/html/?q=")
        return browser.BrowserResult(ok=True, url=req.url, html=DDG_PAGE, method="chromium")
    monkeypatch.setattr(tools, "_ddg_request", refused)
    monkeypatch.setattr(browser, "configured", lambda: True)
    monkeypatch.setattr(browser.BrowserClient, "render", render)
    tools._ddg_browser_gate.update(next=0.0, cool_until=0.0)
    monkeypatch.setattr(tools, "_net_gate", lambda fn: None)  # the gateway itself is tested elsewhere
    out = asyncio.run(tools._ddg("open source ai agents"))
    assert out and out[0]["url"] == "https://aimultiple.com/open-source-ai-agents"


def test_ddg_still_reports_refusal_when_the_browser_finds_nothing(monkeypatch):
    import pytest
    from app import tools
    from app.research import browser

    async def refused(send):
        raise tools._Blocked()

    async def render(self, req):
        return browser.BrowserResult(ok=False, url=req.url, failure="captcha", needs_human="captcha")
    monkeypatch.setattr(tools, "_ddg_request", refused)
    monkeypatch.setattr(browser, "configured", lambda: True)
    monkeypatch.setattr(browser.BrowserClient, "render", render)
    tools._ddg_browser_gate.update(next=0.0, cool_until=0.0)
    monkeypatch.setattr(tools, "_net_gate", lambda fn: None)
    with pytest.raises(tools._Blocked):
        asyncio.run(tools._ddg("q"))
    assert tools._ddg_browser_gate["cool_until"] > 0


def test_model_destination_admits_only_the_local_ollama_native_api(monkeypatch):
    import pytest
    from app import llm
    monkeypatch.setenv("LOCAL_LLM_URL", "http://172.17.0.1:11434/v1")
    assert llm.model_destination("http://172.17.0.1:11434/api/tags") == "http://172.17.0.1:11434/api/tags"
    for bad in ("http://172.17.0.1:11435/api/tags", "http://evil.example/api/tags", "http://u:p@172.17.0.1:11434/api/tags"):
        with pytest.raises(llm.LLMError):
            llm.model_destination(bad)
    monkeypatch.delenv("LOCAL_LLM_URL")
    with pytest.raises(llm.LLMError):
        llm.model_destination("http://172.17.0.1:11434/api/tags")
