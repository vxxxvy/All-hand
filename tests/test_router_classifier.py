"""The light classifier behind the routing rules (app/router.py classify): called only when the rules are unsure."""

import pytest

from app import router
from tests.cpu_clock import cpu_seconds  # D-0156: a time bound is CPU seconds (tests/cpu_clock.py)

LABELLED = [  # text, expected route: every one of these falls below the rules' confidence threshold
    ("مرحبا", "ai"), ("شكرا لك", "ai"), ("hello there", "ai"),
    ("how do I learn piano", "ai"), ("ما الفرق بين القهوة والشاي", "ai"),
    ("ما أفضل هاتف 2026", "hybrid"), ("أرخص رحلة إلى دبي", "hybrid"), ("best laptop for students", "hybrid"),
    # report 7, C-1: a bare topic is not a proven neutral lookup: search first, then an agent and the reviewer
    ("مكة", "hybrid"), ("Tesla", "hybrid"),
    # added in directive 3 (dialect, opinion, a contextless question, a recommendation with a time window)
    ("شلون", "ai"), ("وش رأيك", "ai"), ("هل هذا صحيح؟", "ai"), ("كم؟", "ai"),
    ("ما أرخص فندق في دبي هذا الأسبوع؟", "hybrid"),
]
# «لماذا السماء زرقاء» left this list: since directive 3 a stable-knowledge rule answers it (still ai), see
# tests/test_router.py::test_stable_knowledge_goes_to_ai_without_search.


@pytest.mark.parametrize("text,route", LABELLED)
def test_low_confidence_requests_go_to_the_classifier(text, route):
    rules = router._auto(text, router.signals(text))
    assert rules["confidence"] < router.CLASSIFIER_THRESHOLD
    d = router.decide(text)
    assert d["decided_by"] == "classifier" and d["route"] == route, d["reason"]
    c = d["classifier"]
    assert c["kind"] == router.CLASSIFIER_KIND and c["threshold"] == 0.7
    assert c["rules"]["route"] == rules["route"] and set(c["scores"]) == set(router.ROUTES)
    assert d["reason"].startswith("المصنّف الخفيف") or (d.get("search_gate") and d["gated_from"]["reason"].startswith("المصنّف الخفيف"))


def test_labelled_accuracy():
    right = sum(router.decide(t)["route"] == r for t, r in LABELLED)
    assert right / len(LABELLED) >= 0.9


@pytest.mark.parametrize("text", ["ابحث عن أسعار الذهب اليوم وقارنها", "what is 2+2", "من هو رئيس فرنسا",
                                  "Apple stock price", "اكتب قصيدة", "https://example.com"])
def test_clear_cases_stay_with_the_rules(text):
    rules = router._auto(text, router.signals(text))
    d = router.decide(text)
    assert d["decided_by"] == "rules" and "classifier" not in d
    assert d["route"] == rules["route"]


def test_user_override_beats_the_classifier():
    d = router.decide("مرحبا", "tools")  # report 7, C-1: tools mode gives raw results only to a neutral lookup
    assert d["route"] == "hybrid" and d.get("mode_refused") == "tools"
    d = router.decide("Tesla", "ai")
    assert d["route"] == "ai" and d["decided_by"] == "user"


def test_classifier_plan_matches_its_route():
    assert router.decide("مرحبا")["tool_plan"] == []
    d = router.decide("best laptop for students")
    assert d["tool_plan"] and d["tool_plan"][0]["tool"] in ("agos_search", "web_search")


def test_classifier_decision_is_logged(caplog):
    with caplog.at_level("INFO", logger="agos.router"):
        router.decide("hello there")
    assert any("router classifier" in r.message for r in caplog.records)


def test_weights_cover_every_feature():
    feats = router._features("كيف أختار أفضل 3 هواتف؟", router.signals("كيف أختار أفضل 3 هواتف؟"))
    assert set(feats) <= set(router.CLASSIFIER_WEIGHTS) and all(len(w) == 3 for w in router.CLASSIFIER_WEIGHTS.values())


def test_timing_clear_in_microseconds_low_confidence_in_milliseconds():
    n = 300
    t0 = cpu_seconds()
    for _ in range(n):
        router.decide("what is 2+2")
    clear = (cpu_seconds() - t0) / n
    t0 = cpu_seconds()
    for _ in range(n):
        router.decide("لماذا السماء زرقاء")
    low = (cpu_seconds() - t0) / n
    assert clear < 2e-3 and low < 5e-3  # generous bounds for slow CI; typical: tens of µs and well under 1 ms
    assert router.classify("لماذا السماء زرقاء")["us"] < 5000
