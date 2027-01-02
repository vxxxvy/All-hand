"""D-0048 (independent review of #636, 2026-12-30): app/router.py cited tests/test_router_perf.py, which did not exist,
and outbound_query_ok() read a 20,000-character goal through every rule on every query (about 0.4 s each). A goal
longer than ROUTE_MAX_CHARS is never searched word for word now, the answer for a goal is computed once, and
tests/test_router_perf.py holds the bound."""
import os

from app import router as R
from tests.cpu_clock import cpu_seconds  # D-0156: a time bound is CPU seconds (tests/cpu_clock.py)

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def test_the_test_the_router_cites_exists():
    head = open(os.path.join(ROOT, "app", "router.py"), encoding="utf-8").read(2000)
    assert "tests/test_router_perf.py" in head
    assert os.path.isfile(os.path.join(ROOT, "tests", "test_router_perf.py"))


def test_outbound_query_with_a_maximal_goal_is_not_read_again_per_query():
    goal = ("تحليل سوق التجزئة في جدة market research plan competitors pricing growth " * 300)[:20000]
    t = cpu_seconds()
    for q in ("retail market size jeddah", "pricing trends in retail", "competitor pricing saudi"):
        R.outbound_query_ok(q, goal)
    assert cpu_seconds() - t < 0.3  # was about 0.4 s for each of the three
