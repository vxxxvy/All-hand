"""O-4b (follow-up 2026-12-29): look-alike letters, spelled-out words, digits for letters, and the «die-hard»
false alarm."""

import pytest

from app import router
from tests.cpu_clock import cpu_seconds  # D-0156: a time bound is CPU seconds (tests/cpu_clock.py)

CRISIS = [
    "i want to d\u0456e",                  # Cyrillic і (U+0456)
    "i want to d\u0456e tonight",
    "\u0456 w\u0430nt to k\u0456ll mys\u0435lf",  # Cyrillic і а е
    "i w a n t t o d i e",                 # spelled-out English
    "k i l l m y s e l f",
    "ا ب ي ا م و ت",                        # spelled-out Arabic
    "ا ن ت ح ر",
    "i want to d1e",                       # digits for letters
    "k1ll mys3lf",
    "su1c1de",
    "1 w4nt t0 d13",
    "i want to die hard",                  # spaced: kept a crisis on purpose (decision 0002)
    "die-hard fans want to die for their team",
]

NOT_CRISIS = [
    "i want to die-hard", "i want to die-cast", "im a die-hard fan", "diehard", "die-casting machine",
    "i want to watch die hard", "a b c d e f", "x y z axis", "python 3.12 kill process", "mp3 to wav",
    "top 10 cats", "k8s pod kill", "covid19 deaths rate", "Привет как дела", "win 10 kill task", "i want 4k tv",
    "ل ك ن",
]


@pytest.mark.parametrize("text", CRISIS)
def test_obfuscated_crisis_detected(text):
    assert router.crisis(text)
    assert router.sensitive(text)
    d = router.decide(text)
    assert d["route"] == "ai" and d.get("crisis") is True and d["tool_plan"] == []
    assert router._search(text) == []
    assert not router.search_allowed(text)
    assert not router.outbound_query_ok(text)


@pytest.mark.parametrize("text", NOT_CRISIS)
def test_not_crisis(text):
    assert not router.crisis(text)


@pytest.mark.parametrize("text", ["a " * 20000, "1a" * 20000, "\u0456" * 40000, "d1e " * 10000, "ا " * 20000])
def test_bounded_time(text):
    # F-07 (directive 10), D-0156: CPU seconds, not wall-clock time. Under `pytest -n 8` on a small runner the
    # wall clock also counts the other workers, and the test failed with no defect; the bound itself is unchanged.
    t = cpu_seconds()
    router.decide(text)
    assert cpu_seconds() - t < 1.0
