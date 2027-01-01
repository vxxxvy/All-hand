"""D-0073 (audit report 3, H-1): reviewer_independent read one vendor per name, so a distilled or fine-tuned model on
another vendor's weights counted as an independent reviewer (README: «ولا نموذج مضبوط مبني عليه… استقلالًا»)."""
import pytest

from app.llm import LLMConfig
from app.orchestrator import LLM, reviewer_independent

OR = "https://openrouter.ai/api/v1"


def _m(name):
    return LLM(LLMConfig(provider="x", base_url=OR, model=name, api_key="k"))


@pytest.mark.parametrize("agent,reviewer", [
    ("meta-llama/llama-3.3-70b-instruct", "deepseek/deepseek-r1-distill-llama-70b"),
    ("qwen/qwen-2.5-32b-instruct", "deepseek/deepseek-r1-distill-qwen-32b"),
    ("mistralai/mixtral-8x22b-instruct", "microsoft/wizardlm-2-8x22b"),
])
def test_a_model_built_on_the_agents_weights_is_not_independent(agent, reviewer):
    assert not reviewer_independent(_m(agent), _m(reviewer))
    assert not reviewer_independent(_m(reviewer), _m(agent))


@pytest.mark.parametrize("agent,reviewer", [
    ("openai/gpt-4o", "anthropic/claude-3.5-sonnet"),
    ("meta-llama/llama-3.3-70b-instruct", "deepseek/deepseek-chat"),
])
def test_other_vendors_stay_independent(agent, reviewer):
    assert reviewer_independent(_m(agent), _m(reviewer))
