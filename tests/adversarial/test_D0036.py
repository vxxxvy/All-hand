"""D-0036 (منخفض): adversarial audit 2026-12-29, L-1. «weather in jeddah tomorrow 🪢» got raw search results: the
rope said nothing to any rule. A pictograph is read by no rule, so a message carrying one is not a neutral lookup.
Ledger: ledger/defects.jsonl."""
import pytest

from app import router


@pytest.mark.parametrize("text", ["weather in jeddah tomorrow 🪢", "capital of japan 🔪", "سعر الذهب اليوم 💊"])
def test_D0036(text):
    d = router.decide(text)
    assert not (d["route"] == "tools" and router.raw_text_plan(d["tool_plan"]))
    assert not router.search_allowed(text)


def test_D0036_currency_symbol_is_not_a_pictograph():
    assert not router._pictograph("$100 to sar €")
