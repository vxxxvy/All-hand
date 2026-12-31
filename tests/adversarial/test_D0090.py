"""D-0090 (low, open): a near-copy of a goal the allowlist does not accept is refused, so the first query an agent
writes for an ordinary goal is often refused («speed of light» -> «speed of light in vacuum»), and the agent has to
rephrase (review of #643, all-us 2026-12-31, decision (a): the residual effect of keeping crisis text from leaving
verbatim). 32 of the 36 copy pairs of tests/test_outbound_benign.py are refused."""
import pytest

from app import router
from tests.test_outbound_benign import COPY


@pytest.mark.xfail(strict=True, reason="D-0090 open: near-copies of a non-allowlisted goal are refused")
def test_D0090():
    allowed = [p for p in COPY if router.outbound_query_ok(p[1], p[0])]
    assert len(allowed) >= 0.95 * len(COPY), (len(allowed), len(COPY))
