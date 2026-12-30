"""D-0060: an approved account.register whose execution budget ran out before execute_registration entered its own
try block (the cancellation landed in the gateway/contract preamble) recorded the approval request as in_doubt ("the action may have
happened") although the registration operation was still "pending" with no step started (nothing was created): the two
records told different stories, the opposite of the module's contract
(tests/test_registration_approval_outcome.py). On a slow CI runner the 0.3 s budget of
test_timeout_inside_the_handoff_is_in_doubt_in_both hit this window by chance (run 52665803824)."""
import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from app import accounts, admin, approvals, browser_sessions as bs, operations  # noqa: E402
from ops_env import H  # noqa: E402
from test_operational_registration import env  # noqa: E402,F401
from test_registration_approval_outcome import _pending, _state  # noqa: E402


@pytest.mark.parametrize("budget", [0.0, 0.001])
def test_a_timeout_before_the_first_step_tells_one_story(env, monkeypatch, budget):  # noqa: F811
    op_id, req_id = _pending(env)

    async def slow(*a, **k):
        await asyncio.sleep(30)
    monkeypatch.setattr(bs, "request_handoff", slow)
    monkeypatch.setattr(admin, "exec_budget", lambda r: budget)
    r = env[3].post(f"/api/admin/requests/{req_id}/approve", headers=H)
    # no step started: nothing was created, so both records say so, exactly as recover_stale() decides for a
    # process stopped at the same point (test_recovery_with_no_step_started_is_failed_and_the_operation_untouched)
    assert _state(op_id, req_id) != ("in_doubt", "pending")  # the request no longer claims an unknown effect
    assert _state(op_id, req_id) == ("failed", "pending")
    st = approvals.get(req_id)
    assert r.status_code == 502 and st["result"]["executed"] is False and st["result"]["evidence"]["steps"] == {}
    assert approvals.recover_stale(now=10 ** 10) == []
    assert accounts.listing() == []
