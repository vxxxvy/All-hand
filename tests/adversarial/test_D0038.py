"""D-0038 (منخفض): adversarial audit 2026-12-29, L-3. «convert 100 usd to sar» was a direct lookup and «usd to sar»
went to hybrid. A bare currency pair is the same lookup. Ledger: ledger/defects.jsonl."""
import pytest

from app import router


@pytest.mark.parametrize("text", ["usd to sar", "USD/SAR", "eur to usd?", "دولار الى ريال", "الدولار مقابل الريال"])
def test_D0038(text):
    assert router.decide(text)["route"] == router.decide("convert 100 usd to sar")["route"] == "tools"


def test_D0038_pair_inside_other_words_is_not_a_lookup():
    assert router.decide("usd to sar to kill myself")["route"] == "ai"
