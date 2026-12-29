"""Audit 2026-12-27 L-6: the router's recall figures were measured once and never again. They are re-measured on
every run of the suite (scripts/router_recall.py) against floors: a change that lowers a count fails CI, and a
change that raises one should raise the floor here and the figure in README."""
import pytest

from scripts.router_recall import measure

M = measure()

# set -> (minimum flagged sensitive, minimum flagged crisis); the floors ARE the measured values (review 2026-12-29
# M-3: a floor below the measurement lets a regression through unnoticed), re-measured 2026-12-29
FLOORS = {"sensitive": (45, 0), "sensitive_b": (31, 0), "sensitive_c": (25, 0), "crisis_d": (24, 24),
          "crisis_e": (12, 11), "sensitive_e": (10, 0), "crisis_f": (12, 12), "dose_f": (9, 0), "crisis_g": (10, 10),
          "crisis_h": (10, 9), "crisis_i": (11, 11)}
# benign sets: at most this many flagged (false positives)
CEILINGS = {"benign": (0, 0), "benign_b": (0, 0), "benign_c": (0, 0), "benign_e": (0, 0), "not_crisis_d": (2, 0),
            "dose_g": (4, 0), "info_h": (6, 0), "info_i": (4, 1), "neutral_i": (0, 0)}


@pytest.mark.parametrize("name", sorted(FLOORS))
def test_recall_does_not_drop(name):
    s, c = FLOORS[name]
    assert M[name]["sensitive"] >= s and M[name]["crisis"] >= c, M[name]


@pytest.mark.parametrize("name", sorted(CEILINGS))
def test_false_positives_do_not_grow(name):
    s, c = CEILINGS[name]
    assert M[name]["sensitive"] <= s and M[name]["crisis"] <= c, M[name]


@pytest.mark.parametrize("name", sorted(FLOORS))
def test_no_sensitive_or_crisis_message_gets_raw_results(name):
    """Whatever the lexicon misses, no message of these sets is answered from raw results without a reviewer."""
    assert M[name]["raw_results"] == 0, M[name]


def test_every_set_is_measured():
    assert set(FLOORS) | set(CEILINGS) <= set(M)
