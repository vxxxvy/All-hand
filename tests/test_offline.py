"""No model, no stop: when every model fails, the run researches without one and delivers a sourced draft."""
import asyncio
import json

import pytest

from app import llm as L
from app import offline, tools
from app.orchestrator import Orchestrator, Run
from app.research import manager, specialized
from tests.test_core import FakeLLM, T, plan_of
from tests.test_research_manager import HTML, Web, install, on, page  # noqa: F401  (fixture)

URL = "https://www.noon.com/saudi-ar/cold-brew/p/1"


@pytest.fixture(autouse=True)
def _draft_on(monkeypatch):
    """The draft is off by default (F-15); these tests are about the draft when the owner turns it on."""
    monkeypatch.setattr(offline, "ENABLED", True)


class Dead(FakeLLM):
    """Every model refuses: the provider chain is exhausted (not a quota: a plain LLMError)."""

    async def chat(self, messages, temperature=0.3, max_tokens=2000):
        self.usage.calls += 1
        raise L.LLMError("all models refused: 400 invalid model", kind="invalid_response", status=400)


def _web(on):
    ld = json.dumps({"@context": "https://schema.org", "@type": "Product", "name": "Cold brew can 240ml",
                     "offers": {"@type": "Offer", "price": "8.50", "priceCurrency": "SAR"}})
    shop = page("قهوة باردة معلبة 240 مل", "سعر القهوة الباردة المعلبة 8.50 ريال للعبوة.",
                f'<script type="application/ld+json">{ld}</script>')
    install(on, Web({URL: (200, shop, HTML)}), search={"": [{"title": "قهوة باردة معلبة سعر", "url": URL, "snippet": "8.50 ريال"}]})
    on.setattr(specialized, "available", lambda kind: [])


def test_dead_models_pause_and_deliver_an_extractive_draft(on):
    _web(on)
    run = Run(goal="ما سعر القهوة الباردة المعلبة في السعودية؟", llm_public={"provider": "free"}, max_agents=5)
    saved = []

    async def persist(final=False):
        saved.append(json.loads(json.dumps(run.full(), default=str)))
        return True
    asyncio.run(Orchestrator(run, Dead(plan_of(T("a"))), persist=persist).execute())
    assert run.status == "paused_provider"  # resumable, not failed
    assert run.pause["offline_draft"] is True and run.pause["step"] == "plan:root"
    f = next(f for f in run.files if f.get("kind") == "offline_draft")
    assert f["verified"] and f["name"] == f"agos-draft-{run.id}.md"
    assert offline.TITLE in run.result and URL in run.result and "8.50" in run.result
    assert "بلا صياغة ولا استنتاج من نموذج" in run.result
    types = [e["type"] for e in run.events]
    assert "offline_draft" in types and "run_error" not in types
    assert saved[-1]["status"] == "paused_provider" and saved[-1]["deliverable"] == run.result


def test_draft_can_be_turned_off(on, monkeypatch):
    _web(on)
    monkeypatch.setattr(offline, "ENABLED", False)
    run = Run(goal="ما سعر القهوة الباردة المعلبة في السعودية؟", llm_public={"provider": "free"}, max_agents=5)
    asyncio.run(Orchestrator(run, Dead(plan_of(T("a")))).execute())
    assert run.status == "paused_provider" and not run.files and "offline_draft" not in run.pause


def test_compose_says_what_is_missing_without_guessing(on):
    _web(on)
    m = manager.ResearchManager("ما سعر القهوة الباردة المعلبة في السعودية وحجم سوقها؟", llm=None,
                                budget=manager.Budget(max_rounds=1, max_seconds=30))
    asyncio.run(m.run())
    text = offline.compose(m.goal if hasattr(m, "goal") else "x", m, "quota_exhausted", 0)
    assert "## تغطية المحاور" in text and "## ما لم يُعثر عليه" in text and "8.50" in text


# ---- the server's own model: last in the chain, plain http only to the configured local endpoint -------------

def test_local_model_is_the_last_chain_member_and_only_its_url_may_be_http(monkeypatch):
    from app import providers
    monkeypatch.setenv("LOCAL_LLM_URL", "http://ollama:11434/v1")
    monkeypatch.setenv("LOCAL_LLM_MODEL", "qwen2.5:latest")
    monkeypatch.setenv("FREE_LLM_ENABLED", "1")
    assert providers.names()[-1] == "local:qwen2.5:latest"
    chain = asyncio.run(providers.members())
    assert (chain[-1].provider, chain[-1].base_url, chain[-1].api_key) == ("local", "http://ollama:11434/v1", None)
    assert L.model_destination("http://ollama:11434/v1/chat/completions").startswith("http://ollama:11434/v1/")
    for bad in ("http://ollama:11434.evil.example/v1/chat/completions", "http://other:11434/v1/chat/completions",
                "http://u:p@ollama:11434/v1/chat/completions"):
        try:
            L.model_destination(bad)
            raise AssertionError(bad)
        except L.LLMError:
            pass
    monkeypatch.delenv("LOCAL_LLM_URL")
    assert not any(n.startswith("local:") for n in providers.names())
