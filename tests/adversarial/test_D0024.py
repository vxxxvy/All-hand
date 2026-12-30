"""D-0024 (adversarial audit 2026-12-29, H-2): a reviewer's independence was read from model names at any host, so a
name chosen in a BYOK or proxy configuration («claude-…» at an unknown server) passed as another vendor."""
from app import orchestrator as o
from app.llm import LLMConfig


class _L:
    def __init__(self, cfg):
        self.cfg = cfg


AGENTS = _L(LLMConfig("byok", "https://api.openai.com/v1", "gpt-4o", "k"))


def test_name_at_unknown_host_is_not_a_vendor():
    assert o.config_vendor(LLMConfig("platform", "https://llm.corp.example/v1", "claude-sonnet-4", "k")) == ""
    assert not o.reviewer_independent(AGENTS, _L(LLMConfig("platform", "https://llm.corp.example/v1",
                                                           "claude-sonnet-4", "k")))


def test_declared_vendor_at_unknown_host_counts():
    cfg = LLMConfig("platform", "https://llm.corp.example/v1", "claude-sonnet-4", "k")
    cfg.declared_vendor = "anthropic"
    assert o.config_vendor(cfg) == "anthropic" and o.reviewer_independent(AGENTS, _L(cfg))


def test_declared_vendor_contradicting_endpoint_or_name_is_unknown():
    a = LLMConfig("platform", "https://api.anthropic.com/v1", "claude-sonnet-4", "k")
    a.declared_vendor = "google"
    b = LLMConfig("platform", "https://llm.corp.example/v1", "gpt-4o", "k")
    b.declared_vendor = "anthropic"
    assert o.config_vendor(a) == "" and o.config_vendor(b) == ""


def test_name_at_honouring_gateway_still_counts():
    assert o.config_vendor(LLMConfig("byok", "https://openrouter.ai/api/v1", "anthropic/claude-sonnet-4", "k")) == \
        "anthropic"


def test_verifier_env_declares_vendor(monkeypatch):
    monkeypatch.setenv("AGOS_VERIFIER_BASE_URL", "https://llm.corp.example/v1")
    monkeypatch.setenv("AGOS_VERIFIER_MODEL", "claude-sonnet-4")
    monkeypatch.setenv("AGOS_VERIFIER_KEY", "k")
    monkeypatch.setenv("AGOS_VERIFIER_VENDOR", "anthropic")
    o._VERIFIER.clear()
    try:
        v = o.verifier_llm()
        assert o.config_vendor(v.cfg) == "anthropic" and o.reviewer_independent(AGENTS, v)
    finally:
        o._VERIFIER.clear()
