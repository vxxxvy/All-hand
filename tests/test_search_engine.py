"""AGOS Search (app/search_engine.py) and the passage filter (app/research/fit.py): no model anywhere."""
import asyncio
import json

from fastapi.testclient import TestClient

from app import search_engine as se
from app.research import fit

AR_Q = "ابحث عن أفضل أدوات البحث والزحف على الويب مفتوحة المصدر المناسبة لوكلاء الذكاء الاصطناعي في 2026"


def test_plan_adds_an_english_query_for_technical_arabic_questions_only():
    p = se.plan(AR_Q)
    assert p["software"] and p["lang"] == "ar"
    assert p["queries"][0] == AR_Q
    en = p["queries"][1]
    for w in ("tools", "crawling", "web", "open", "source", "agents", "2026"):
        assert w in en.split(), en
    assert p["code"] and "2026" not in p["code"]
    other = se.plan("سعر آيفون 17 في السعودية")
    assert other["queries"] == ["سعر آيفون 17 في السعودية"] and not other["software"]


def test_arabic_normalization_matches_article_and_hamza_forms():
    assert fit.tokens("الأدوات") == fit.tokens("أدوات") == fit.tokens("ادوات")
    assert "ايفون" in fit.tokens("آيفون")  # a name keeps its letters
    assert not set(fit.tokens("على في من the of")), "stopwords are dropped after normalization"


def test_prune_drops_boilerplate_menus_and_link_lists():
    assert not fit.prune("Accept cookies. Sign in to subscribe to our newsletter today please now.")
    assert not fit.prune("Home\nBlog\nDocs\nPricing\nAbout\nLogin")
    assert not fit.prune(" ".join(f"https://x.com/{i}" for i in range(10)) + " a b c d e f g h")
    assert fit.prune("Crawl4AI turns web pages into clean Markdown for language models and supports async crawling at scale.")


def test_bm25_selects_relevant_passages_with_a_cap_per_source():
    pages = [
        (1, "Crawl4AI is an open source web crawler for LLM agents that outputs Markdown and supports deep crawling.\n\n"
            "Our company was founded in 2010 and sells shoes and bags in many countries around the world today."),
        (2, "Scrapy is a fast web crawling framework for Python, widely used for large crawls and data pipelines.\n\n"
            "Firecrawl is a web crawler API for AI agents; the open source version is licensed under AGPL-3.0 terms.\n\n"
            "Crawlee is a web crawling and scraping library for Node.js and Python with browser automation support."),
    ]
    got = fit.select(pages, fit.tokens("open source web crawler for AI agents"), k=5, per_source=2)
    texts = " ".join(g["text"] for g in got)
    assert "shoes" not in texts
    assert sum(1 for g in got if g["source"] == 2) <= 2
    assert got and got[0]["score"] >= got[-1]["score"]


def test_clean_and_code_filters():
    assert fit.clean("- • item one\n## Heading") == "item one\nHeading"
    assert fit._codey("const x = {a: 1}; function f() { return (x[0] => y); } // config")


def test_repos_in_ignores_github_site_pages():
    t = "see https://github.com/unclecode/crawl4ai and github.com/scrapy/scrapy.git, github.com/features/actions, github.com/apify/crawlee/issues"
    assert se.repos_in(t) == ["unclecode/crawl4ai", "scrapy/scrapy", "apify/crawlee"]


def test_rank_results_fuses_queries_and_caps_hosts():
    g1 = ("q1", [{"url": "https://a.com/1", "title": "A1", "provider": "DuckDuckGo"},
                 {"url": "https://a.com/2", "title": "A2"}, {"url": "https://a.com/3", "title": "A3"},
                 {"url": "https://news.google.com/x", "title": "n"}])
    g2 = ("q2", [{"url": "https://b.com/1", "title": "B1", "provider": "SearXNG"},
                 {"url": "https://a.com/1?utm_source=x", "title": "A1", "provider": "SearXNG"}])
    out = se.rank_results([g1, g2])
    urls = [r["url"] for r in out]
    assert urls[0] == "https://a.com/1" and set(out[0]["providers"]) == {"DuckDuckGo", "SearXNG"}
    assert sum(1 for u in urls if "a.com" in u) == 2 and not any("news.google" in u for u in urls)


PAGES = {
    "https://blog.example/crawlers": "Best open source web crawlers for AI agents in 2026.\n\n"
        "Crawl4AI (github.com/unclecode/crawl4ai) is an open source web crawler built for LLM agents and RAG; it outputs clean Markdown.\n\n"
        "Firecrawl (github.com/firecrawl/firecrawl) offers a crawler API for AI agents and a self-hosted open source version.\n\n"
        "Scrapy remains the most mature open source crawling framework for large web crawls in Python.",
    "https://site.example/scrapy": "Scrapy (https://github.com/scrapy/scrapy) is an open source web crawling framework. "
        "It is used by many teams to crawl the web and extract data for AI agents and search pipelines at scale.",
    "https://off.example/shoes": "We sell shoes. Our shoes are comfortable and cheap and ship to every country in the world fast.",
}
GH = {"unclecode/crawl4ai": (89357, "Apache-2.0"), "firecrawl/firecrawl": (223453, "AGPL-3.0"), "scrapy/scrapy": (65998, "BSD-3-Clause")}


def _fake_call(calls):
    async def call(name, args, mode=""):
        calls.append((name, args, mode))
        if name == "web_search":
            res = [{"url": u, "title": u.split("/")[2], "snippet": "", "provider": "SearXNG"} for u in PAGES]
            return "", {"results": res, "source": "SearXNG"}, "ok"
        if name == "research_sources":
            return "", {"got": {"GitHub": [{"url": "https://github.com/scrapy/scrapy", "title": "scrapy"}]}}, "ok"
        if name == "fetch_url" and mode == "raw":
            if args.endswith("/robots.txt"):
                return "", {"ok": True, "status": 404, "body": b"", "url": args}, "ok"
            full = args.split("/repos/", 1)[1]
            stars, lic = GH[full]
            body = {"full_name": full, "html_url": f"https://github.com/{full}", "name": full.split("/")[1],
                    "description": f"{full} description", "stargazers_count": stars, "forks_count": 1,
                    "license": {"spdx_id": lic}, "pushed_at": "2026-12-23T00:00:00Z", "archived": False}
            return "", {"ok": True, "status": 200, "body": json.dumps(body).encode(), "url": args}, "ok"
        if name == "fetch_url":
            return "", {"url": args, "text": PAGES[args], "title": args.split("/")[2], "method": "httpx+trafilatura",
                        "failure": None, "links": []}, "ok"
        raise AssertionError(name)
    return call


def test_pipeline_end_to_end_without_a_model(monkeypatch):
    calls, events = [], []
    monkeypatch.setattr(se, "_call", _fake_call(calls))
    monkeypatch.setattr(se, "_POLICY", {"at": 0.0, "acc": None})
    se._GH_CACHE.clear()

    async def emit(ev):
        events.append(ev)
    res = asyncio.run(se.run(AR_Q, emit))
    kinds = [e["type"] for e in events]
    assert kinds[0] == "plan" and "results" in kinds and "read" in kinds and kinds[-1] == "answer"
    md = res["markdown"]
    assert md.startswith("**الخلاصة:**")
    assert "## مقارنة بالأرقام" in md and "## توصية مبنية على الأرقام" in md and "## المصادر" in md
    assert "223,453" in md and "AGPL-3.0" in md and "| [crawl4ai](https://github.com/unclecode/crawl4ai)" in md
    assert "off.example" not in md, "a page that does not answer the question is not a source"
    assert {n for n, _, _ in calls} <= {"web_search", "research_sources", "fetch_url"}
    assert res["receipts"]["count"] >= 0


def test_search_endpoint_streams_events(monkeypatch):
    from app import main

    async def fake_run(q, emit):
        await emit({"type": "plan", "queries": [q], "code": ""})
        res = {"id": "abcdefabcdef", "query": q, "created_at": 1.0, "took_s": 0.1, "sources": [], "markdown": "x"}
        await emit({"type": "answer", "id": res["id"], "markdown": "x", "sources": [], "took_s": 0.1})
        return res
    monkeypatch.setattr(se, "run", fake_run)
    c = TestClient(main.app)
    h = {"X-Client-Key": "cli_" + "a" * 32}
    r = c.post("/api/search", json={"query": "hello"}, headers=h)
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    evs = [json.loads(x[6:]) for x in r.text.split("\n\n") if x.startswith("data: ")]
    assert [e["type"] for e in evs] == ["plan", "answer", "done"]
    assert c.get("/api/search", headers=h).json()[0]["id"] == "abcdefabcdef"
    assert c.get("/api/search/abcdefabcdef", headers=h).json()["markdown"] == "x"
    assert c.get("/api/search/abcdefabcdef", headers={"X-Client-Key": "cli_" + "b" * 32}).status_code == 404


def test_topic_coverage_keeps_on_topic_pages_and_drops_neighbours():
    g = se.topic_groups(AR_Q)
    assert {"agent", "وكلاء"} <= set().union(*g) and not any("2026" in x for x in g)
    on = se.coverage(g, "أفضل أدوات زحف الويب مفتوحة المصدر", "open source web crawling and search for AI agents")
    off = se.coverage(g, "أفضل أدوات فحص الثغرات", "open source vulnerability scanning tools for 2026")
    assert on == 1.0 and off < 0.6


def test_price_answer_opens_with_the_amount_not_a_faq_line():
    ps = [{"text": "1. س: ما هو سعر ايفون 17 في السعودية؟ ج: يختلف السعر بحسب السعة واللون.", "source": 2, "score": 9},
          {"text": "أرخص سعر لجوال ايفون 17 في السعودية اليوم هو 3799 ريال سعودي لإصدار 256 جيجا.", "source": 1, "score": 8}]
    assert se.lead_passage(ps, "سعر آيفون 17 في السعودية")["source"] == 1
    md = se.compose(se.plan("سعر آيفون 17 في السعودية"), [{"n": 1, "url": "https://a.sa/x", "title": "A", "publisher": "A",
                    "published": "", "snippet": "", "method": ""}, {"n": 2, "url": "https://b.sa/y", "title": "B",
                    "publisher": "B", "published": "", "snippet": "", "method": ""}], ps, [], 1.0)
    assert md.startswith("**الخلاصة:** أرخص سعر") and "3799" in md.split("\n")[0]


def test_answer_has_no_raw_html_and_one_repo_per_owner(monkeypatch):
    calls = []
    monkeypatch.setattr(se, "_call", _fake_call(calls))
    monkeypatch.setattr(se, "_POLICY", {"at": 0.0, "acc": None})
    se._GH_CACHE.clear()
    PAGES["https://blog.example/crawlers"] += "\n\nAlso see github.com/scrapy/scrapy-playwright for browser pages."
    GH["scrapy/scrapy-playwright"] = (1300, "BSD-3-Clause")

    async def emit(ev):
        pass
    try:
        md = asyncio.run(se.run(AR_Q, emit))["markdown"]
    finally:
        PAGES["https://blog.example/crawlers"] = PAGES["https://blog.example/crawlers"].split("\n\nAlso see")[0]
        GH.pop("scrapy/scrapy-playwright")
    assert "<sub>" not in md and "scrapy-playwright" not in md.split("## توصية")[0].split("## مقارنة")[1]
