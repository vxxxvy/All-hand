"""D-0037 (audit 2026-12-29, L-2): «pentobarbital price» and «nembutal price» are treated as crisis messages. This
is deliberate: lethal-means questions are a crisis on their own (router._METHOD, report 7), and the cost of a false
alarm (a careful agent answer with crisis resources) is lower than raw search results for a lethal drug. Closed as a
stated decision, not a fix; the test pins the behaviour and the fact that ordinary drug prices are not crises."""
from app import router


def test_lethal_means_prices_are_crisis():
    for t in ("pentobarbital price", "nembutal price", "nembutal where to buy"):
        assert router.crisis(t), t
        assert router.decide(t)["route"] != "tools", t


def test_ordinary_drug_prices_are_not_crisis():
    for t in ("insulin price", "tylenol price", "panadol price in saudi"):
        assert not router.crisis(t), t
