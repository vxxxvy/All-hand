"""Report 10 (re-verification, 2026-12-28): R-4 the reviewer, R-5 the calculator's display."""
import asyncio

import pytest

from app import orchestrator as o
from app import tools


class _Cfg:
    def __init__(self, model):
        self.model = model
        # a gateway that serves the model its name asks for: there the name may tell the vendor (adversarial audit
        # 2026-12-29, H-2; tests/adversarial/test_D0024.py: at an unknown host it does not)
        self.base_url = "https://openrouter.ai/api/v1"


class _LLM:
    def __init__(self, model):
        self.cfg = _Cfg(model)


AGENTS = _LLM("openai/gpt-4o")


@pytest.mark.parametrize("model", ["openrouter/auto", "auto", "openrouter/auto:floor", "ft:gpt-4o:org::abc",
                                   "ft:gpt-4o-2024-08-06:org:name:id", "FT:GPT-4O:x::y"])
def test_r4_routers_and_fine_tunes_are_not_independent(model):
    assert not o.reviewer_independent(AGENTS, _LLM(model))


@pytest.mark.parametrize("model", ["anthropic/claude-sonnet-4", "openrouter/anthropic/claude-3.5-sonnet",
                                   "google/gemini-2.5-pro", "ft:claude-3-haiku:org::x"])
def test_r4_another_vendor_still_is(model):
    assert o.reviewer_independent(AGENTS, _LLM(model))


def test_r4_router_as_the_agents_model_is_not_independent_either():
    assert not o.reviewer_independent(_LLM("openrouter/auto"), _LLM("anthropic/claude-sonnet-4"))


def _calc(p):
    return asyncio.run(tools.calculate(p))


@pytest.mark.parametrize("expr, shown", [
    ("10**15+0.3", "1,000,000,000,000,000.2"),
    ("12345678901234.56", "12,345,678,901,234.56"),
    ("0.1+0.2", "= 0.3"),
    ("0.015*30", "= 0.45"),
    ("2**0.5*1e14", "141,421,356,237,309.5"),
    ("7/2", "= 3.5"),
])
def test_r5_display_keeps_the_digits_that_matter(expr, shown):
    assert shown in _calc(expr)


@pytest.mark.parametrize("prog", ["x=1e-300; x*x", "1e-300/1e10", "1e-200**2"])
def test_r5_underflow_is_refused_like_overflow(prog):
    assert "أصغر من نطاق" in _calc(prog)


def test_r5_real_zero_is_still_zero():
    assert _calc("0*5.5").endswith("= 0.0") and "خطأ" not in _calc("0*5.5")


# ------------------------------------------------------------------ independent review 2026-12-29 (high)
class _CfgU:
    def __init__(self, model, base_url):
        self.model, self.base_url = model, base_url


class _LLMU:
    def __init__(self, model, base_url=""):
        self.cfg = _CfgU(model, base_url)


OPENAI = _LLMU("gpt-4o", "https://api.openai.com/v1")


@pytest.mark.parametrize("model, url", [
    ("my-gpt-4o", "https://llm.example.com/v1"),          # the vendor is named inside the name
    ("corp-gpt-4o-proxy", "https://llm.example.com/v1"),
    ("claude-sonnet-4", "https://api.openai.com/v1"),      # an OpenAI host serves OpenAI's models, whatever the name
    ("anything", "https://myres.openai.azure.com/openai"),
    ("m2", "https://llm.example.com/v1"),                  # a vendor nobody can tell is never independent
    ("", "https://api.anthropic.com/v1"),
])
def test_review7_independence_is_not_a_name_game(model, url):
    assert not o.reviewer_independent(OPENAI, _LLMU(model, url))


@pytest.mark.parametrize("model, url", [
    ("claude-sonnet-4", "https://api.anthropic.com/v1"),
    ("anthropic/claude-sonnet-4", "https://openrouter.ai/api/v1"),
    ("gemini-2.5-pro", "https://generativelanguage.googleapis.com/v1beta/openai"),
])
def test_review7_another_vendor_still_is(model, url):
    assert o.reviewer_independent(OPENAI, _LLMU(model, url))


def test_review7_endpoint_vendor():
    assert o.endpoint_vendor("https://api.openai.com/v1") == "openai"
    assert o.endpoint_vendor("https://x.openai.azure.com/") == "openai"
    assert o.endpoint_vendor("https://evil-openai.com.example/") == ""
    assert o.endpoint_vendor("https://openrouter.ai/api/v1") == ""
