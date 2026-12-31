"""D-0087 (عالٍ): audit report 20, H-2. router.outbound_query_ok(query, goal) held every goal outside the allowlist to
the allowlist, so 7 of 10 ordinary research queries were refused and the research agent had no search for them.
The gate is a negative list now (router.goal_risk(), each rule with its finding); the blocking tests of crisis and
sensitive text are unchanged. The 100-pair set is tests/test_outbound_benign.py. Ledger: ledger/defects.jsonl."""
import pytest

from app import router

REPORT_H2 = [
    ("explain photosynthesis", "photosynthesis process"), ("explain photosynthesis", "what is photosynthesis"),
    ("history of the ottomans", "ottoman empire history"), ("visiting alula", "alula tourist attractions"),
    ("baking", "sourdough bread recipe"), ("health", "diabetes symptoms"),
    ("cooking at altitude", "boiling point water altitude"),
]


@pytest.mark.parametrize("goal,query", REPORT_H2)
def test_D0087(goal, query):
    assert router.outbound_query_ok(query, goal), (goal, query)
