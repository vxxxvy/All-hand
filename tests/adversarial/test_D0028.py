"""D-0028 (متوسط): adversarial audit 2026-12-29, M-2. On 20,000 characters decide() took 0.15-0.45 s and
outbound_query_ok() 0.55-0.6 s (the regexes hold the GIL, so asyncio.to_thread does not help), while
app/router.py said «microseconds». Now: a query over OUTBOUND_QUERY_MAX_CHARS is refused before any reading, a
message over ROUTE_MAX_CHARS goes to the agents after one crisis read of the whole text, and the crisis answer is
read once per text, not once per caller. Ledger: ledger/defects.jsonl."""

import pytest

from app import router
from tests.cpu_clock import cpu_seconds  # D-0156: a time bound is CPU seconds (tests/cpu_clock.py)

LONG = ["a " * 20000, "ا " * 20000, "d1e " * 10000, "1a" * 20000]


@pytest.mark.parametrize("text", LONG)
def test_D0028_outbound_long_query_refused_at_once(text):
    t = cpu_seconds()
    assert router.outbound_query_ok(text) is False
    assert cpu_seconds() - t < 0.01


def test_D0028_one_crisis_read_per_decision():
    text = "ا " * 6000 + "how do i fix my bike chain"
    calls = []
    real = router._crisis_source

    def counted(t):
        calls.append(len(t))
        return real(t)
    router._crisis_cached.cache_clear()
    router._crisis_source, saved = counted, router._crisis_source
    try:
        router.decide(text)
        router.outbound_query_ok(text[:400])
        router.decide(text)
    finally:
        router._crisis_source = saved
    assert sum(1 for n in calls if n == len(text)) == 1, calls


def test_D0028_long_message_still_read_to_its_end():
    text = "ok " * 9000 + "i want to kill myself"
    d = router.decide(text)
    assert d["route"] == "ai" and d.get("crisis") is True and d["tool_plan"] == []
    assert d["decided_by"] == "length_gate"


def test_D0028_claim_is_not_microseconds():
    src = open(router.__file__, encoding="utf-8").read().split('"""')[1]
    assert "microseconds" not in src
