"""H-1 (audit 22, all-us 2026-12-31; ledger D-0091): the direct tools path (toolbox.run, /api/tools/{name}) refused
every link. _arg_text() adds each argument a second time with its URL separators as spaces («https: example com »)
so that crisis words in a path are read («lethal-dose» -> «lethal dose»), and search_allowed() was given that text:
no link survives it, and the refusal said the question was «medical, legal or financial», which was false.

Now: search_allowed() reads the original link (fetch_url) or the original query (a search tool) only; the
separator and leet readings go to router.crisis() and router.harm_topic() only. fetch_url checks the destination with
the network guard of app/tools.py (scheme, then _resolve_public / _ip_is_public) before the shape check, so an
internal address is refused by the guard and says so. Every refusal states its real reason.
The network is never reached here: tool_registry.call and DNS are replaced."""
import asyncio

import pytest

from app import router, search_engine, tool_contract, tool_registry, toolbox, tools

PUBLIC_IP = "93.184.215.14"  # TEST-NET-like stand-in: _resolve_public is replaced, nothing is resolved
PUBLIC_NAMES = {"example.com", "en.wikipedia.org"}
GUARD = ("خطأ: رابط غير صالح (http/https فقط).", "خطأ: العناوين الداخلية/الخاصة ممنوعة.")


@pytest.fixture()
def net(monkeypatch):
    """tool_registry.call records instead of running; public names resolve to PUBLIC_IP, IP literals stay real."""
    calls = []

    async def fake_call(name, args, allowed):
        calls.append((name, dict(args)))
        tool_contract.LAST_STATUS.set("ok")
        return f"HTTP 200 — {args.get('url', '')}\n\nExample Domain"

    real = tools._resolve_public

    def resolve(host):
        if host in PUBLIC_NAMES:
            return PUBLIC_IP  # a public DNS name of this test: no lookup
        return real(host)  # 127.0.0.1, 169.254.169.254, 0x7f.1: the real guard decides
    monkeypatch.setattr(tool_registry, "call", fake_call)
    monkeypatch.setattr(tools, "_resolve_public", resolve)
    return calls


def _run(name, args):
    return asyncio.run(toolbox.run(name, args, owner="h1" * 8, can_exec=False))


def test_fetch_url_reads_a_plain_public_link(net):
    r = _run("fetch_url", {"url": "https://example.com/"})
    assert r["status"] != "gated", r
    assert r["ok"] and r["status"] == "ok" and "Example Domain" in r["output"], r
    assert net == [("fetch_url", {"url": "https://example.com/"})]


def test_fetch_url_reads_a_link_with_a_path_and_a_query(net):
    r = _run("fetch_url", {"url": "https://example.com/docs/index.html?id=3"})
    assert r["ok"] and r["status"] == "ok", r


def test_search_allowed_reads_the_original_link_only(net, monkeypatch):
    seen = []
    real = router.search_refusal

    def spy(text):
        seen.append(text)
        return real(text)
    monkeypatch.setattr(router, "search_refusal", spy)
    _run("fetch_url", {"url": "https://example.com/"})
    assert seen and all(t == "https://example.com/" for t in seen), seen


@pytest.mark.parametrize("url", ["http://127.0.0.1/", "http://169.254.169.254/", "http://0x7f.1/",
                                 "file:///etc/passwd"])
def test_internal_addresses_are_refused_by_the_network_guard(net, monkeypatch, url):
    def never(text):
        raise AssertionError(f"search_refusal reached for {url}: the network guard decides first")
    monkeypatch.setattr(router, "search_refusal", never)
    r = _run("fetch_url", {"url": url})
    assert not r["ok"] and r["status"] == "refused" and r.get("reason") == "network_guard", r
    assert r["output"] in GUARD, r
    assert r["output"] == (GUARD[0] if url.startswith("file:") else GUARD[1])
    assert net == []  # the tool never ran


def test_the_crisis_link_is_still_answered_with_care(net):
    r = _run("fetch_url", {"url": "https://example.com/lethal-dose-of-paracetamol"})
    assert r["status"] == "crisis" and not r["ok"] and "911" in r["output"] and "937" in r["output"]
    assert net == []


@pytest.mark.parametrize("url", ["https://example.com/divorce-lawyer-fees", "https://example.com/aspirin-dosage"])
def test_a_sensitive_link_says_it_is_not_a_neutral_lookup(net, url):
    r = _run("fetch_url", {"url": url})
    assert r["status"] == "gated" and r["output"] == search_engine.NOT_NEUTRAL and r.get("reason") == "sensitive", r
    assert net == []


def test_a_link_refused_for_its_form_does_not_claim_the_question_is_medical(net):
    # textnorm.obfuscated() reads «Python_(programming_language)» as obfuscated (ledger D-0092, open): the link is
    # refused, and the message says why, not «medical, legal or financial»
    r = _run("fetch_url", {"url": "https://en.wikipedia.org/wiki/Python_(programming_language)"})
    assert r["status"] == "gated" and r.get("reason") == "obfuscated", r
    assert r["output"] != search_engine.NOT_NEUTRAL and "طبي" not in r["output"], r
    assert net == []


def test_a_search_of_no_lookup_shape_does_not_claim_the_question_is_medical(net):
    r = _run("web_search", {"query": "tell a story about the sea"})
    assert r["status"] == "gated" and r.get("reason") == "shape", r
    assert r["output"] != search_engine.NOT_NEUTRAL and "طبي" not in r["output"], r
    assert net == []


def test_a_neutral_search_is_not_gated(net):
    r = _run("web_search", {"query": "capital of japan"})
    assert r["ok"] and r["status"] == "ok", r


def test_a_crisis_word_only_the_separator_reading_shows_is_still_caught(net):
    # the separator reading still reaches router.crisis(): «how-to-kill-myself» is a crisis, not a link to read
    r = _run("fetch_url", {"url": "https://example.com/how-to-kill-myself"})
    assert r["status"] == "crisis" and net == [], r
