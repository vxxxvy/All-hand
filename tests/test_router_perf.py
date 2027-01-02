"""The routing rules' time bound (app/router.py docstring; ROUTE_MAX_CHARS, OUTBOUND_QUERY_MAX_CHARS).

Independent review of #636 (2026-12-30, D-0048): the docstring cited this file, which did not exist, and
outbound_query_ok() took about 0.4 s per query when the run's goal was a 20,000-character task text (the request's
maximum): the goal was read through every rule again on every query. The bounds below are wide (a slow CI runner)
and still far below what the defect measured."""
import random
import time

from app import router as R
from tests.cpu_clock import cpu_seconds  # D-0156: a time bound is CPU seconds (tests/cpu_clock.py)

WORDS = "سوق التجزئة في جدة تحليل خطة market research plan competitors pricing growth".split()


def _goal(n: int) -> str:
    rnd = random.Random(1)
    return " ".join(rnd.choice(WORDS) for _ in range(n // 3))[:n]


def _best(fn, runs: int = 3) -> float:
    best = float("inf")
    for _ in range(runs):
        t = time.perf_counter()
        fn()
        best = min(best, time.perf_counter() - t)
    return best


def test_a_goal_longer_than_route_max_chars_is_never_searched_word_for_word():
    goal = _goal(20000)
    assert len(goal) > R.ROUTE_MAX_CHARS
    assert R.verbatim_search_ok(goal) is False
    assert R.decide(goal)["decided_by"] == "length_gate"


def test_outbound_query_with_a_20000_character_goal_is_fast():
    goal = _goal(20000)
    t = cpu_seconds()
    R.outbound_query_ok("retail market size jeddah", goal)
    first = cpu_seconds() - t
    assert first < 0.15, first  # was ~0.4 s on every query
    assert _best(lambda: R.outbound_query_ok("pricing trends in retail", goal)) < 0.1


def test_a_goal_is_read_once_per_run_not_once_per_query():
    goal = _goal(R.ROUTE_MAX_CHARS)  # the longest goal still read by the rules
    R.outbound_query_ok("retail market size jeddah", goal)
    later = _best(lambda: R.outbound_query_ok("competitor pricing in saudi retail", goal))
    assert later < 0.05, later


def test_a_long_goal_still_does_not_let_its_own_words_out():
    goal = _goal(20000)
    assert R.outbound_query_ok(goal[:400], goal) is False  # a copy of the goal, under OUTBOUND_QUERY_MAX_CHARS
    assert R.outbound_query_ok("x" * (R.OUTBOUND_QUERY_MAX_CHARS + 1), goal) is False


def test_routing_a_maximal_message_is_bounded():
    assert _best(lambda: R.decide(_goal(20000)), runs=2) < 1.0
