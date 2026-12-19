"""An approved account.register: the approval request (requests file) and the registration operation (operations
journal) always tell the same story, and the durable state of both is what is checked here, not only the exception.

- evidence nothing was done (policy changed, operation failed/revoked, hand-off refused) → both failed;
- the hand-off was opened → request done, operation awaiting_owner;
- a step may have acted and nothing proves the outcome (a step started earlier, an unexpected error, a timeout, a
  stopped process) → both in_doubt, nothing repeated (no second account record, no second hand-off).

Before this fix (main 4554e5cb): registration_in_doubt was raised as an HTTPException and recorded the request as
"failed" while the operation was in_doubt; pending -> in_doubt was not an allowed transition, so the operation
stayed "pending"; and a second execution on a non-pending operation always returned done.
"""
import asyncio
import os
import signal
import subprocess
import sys
import time

import pytest

from app import accounts, admin, approvals, browser_sessions as bs, operations
from ops_env import H, run
from test_operational_registration import ID, _policy, env  # noqa: F401  (env is the shared fixture)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FAR = 10 ** 6


def _pending(env):  # noqa: F811
    _, _, _, c = env
    _policy(c)
    tok = approvals.RUN_ID.set("run1")
    try:
        run(accounts.account_register({"service": "shop.example", "identifier": ID, "purpose": "orders"}))
    finally:
        approvals.RUN_ID.reset(tok)
    op = operations.find("registration")[0]
    assert op["status"] == "pending"
    return op["id"], op["data"]["request_id"]


def _state(op_id, req_id):
    return approvals.get(req_id)["status"], operations.get(op_id)["status"]


def _steps(op_id):
    return {x["step"]: x["status"] for x in operations.steps(op_id)}


def _handoffs():
    return [o for o in operations.find("handoff")]


def test_success_both_done(env):  # noqa: F811
    op_id, req_id = _pending(env)
    r = env[3].post(f"/api/admin/requests/{req_id}/approve", headers=H)
    assert r.status_code == 200, r.text
    assert _state(op_id, req_id) == ("done", "awaiting_owner")
    assert _steps(op_id) == {"record_account": "done", "open_handoff": "done"}


def test_a_step_started_earlier_is_in_doubt_in_both_records_never_repeated(env):  # noqa: F811
    op_id, req_id = _pending(env)

    async def crashed():  # a previous attempt stopped inside the step: the step row stays unknown
        raise RuntimeError("stopped")
    with pytest.raises(RuntimeError):
        run(operations.step(op_id, "record_account", crashed))
    assert _steps(op_id) == {"record_account": "unknown"}
    r = env[3].post(f"/api/admin/requests/{req_id}/approve", headers=H)
    assert r.status_code == 409
    assert _state(op_id, req_id) == ("in_doubt", "in_doubt")  # was ("failed", "pending") before the fix
    st = approvals.get(req_id)
    assert st["result"]["op_id"] == op_id and st["result"]["unclear_answer"] == "registration_in_doubt"
    assert accounts.listing() == [] and _handoffs() == []  # the step was not run again
    assert env[3].post(f"/api/admin/requests/{req_id}/approve", headers=H).status_code == 409
    assert approvals.recover_stale(now=time.time() + FAR) == []


def test_unexpected_error_inside_a_step_is_in_doubt_in_both(env, monkeypatch):  # noqa: F811
    op_id, req_id = _pending(env)
    real = accounts.create

    def half(*a, **k):
        real(*a, **k)  # the account record is written, then something breaks
        raise RuntimeError("disk")
    monkeypatch.setattr(accounts, "create", half)
    r = env[3].post(f"/api/admin/requests/{req_id}/approve", headers=H)
    assert r.status_code == 409
    assert _state(op_id, req_id) == ("in_doubt", "in_doubt")
    assert _steps(op_id) == {"record_account": "unknown"} and _handoffs() == []


def test_timeout_inside_the_handoff_is_in_doubt_in_both(env, monkeypatch):  # noqa: F811
    op_id, req_id = _pending(env)

    async def slow(*a, **k):
        await asyncio.sleep(30)
    monkeypatch.setattr(bs, "request_handoff", slow)
    monkeypatch.setattr(admin, "exec_budget", lambda r: 0.3)
    r = env[3].post(f"/api/admin/requests/{req_id}/approve", headers=H)
    assert r.status_code == 409
    assert _state(op_id, req_id) == ("in_doubt", "in_doubt")
    assert _steps(op_id) == {"record_account": "done", "open_handoff": "unknown"}


def test_refused_handoff_is_failed_in_both_and_the_password_is_revoked(env, monkeypatch):  # noqa: F811
    op_id, req_id = _pending(env)

    async def refused(*a, **k):
        raise bs.SessionError("worker_refused")
    monkeypatch.setattr(bs, "request_handoff", refused)
    r = env[3].post(f"/api/admin/requests/{req_id}/approve", headers=H)
    assert r.status_code == 409
    assert _state(op_id, req_id) == ("failed", "failed")
    assert _steps(op_id) == {"record_account": "done", "open_handoff": "failed"}
    acc = accounts._load()["accounts"][operations.get(op_id)["data"]["account_id"]]
    assert acc["secrets"] and all(s["state"] == "revoked" for s in acc["secrets"])


def test_policy_changed_is_failed_in_both_and_nothing_created(env):  # noqa: F811
    op_id, req_id = _pending(env)
    _policy(env[3], automation_allowed=False)
    r = env[3].post(f"/api/admin/requests/{req_id}/approve", headers=H)
    assert r.status_code == 409
    assert _state(op_id, req_id) == ("failed", "failed")
    assert _steps(op_id) == {} and accounts.listing() == []


@pytest.mark.parametrize("op_status,want", [("in_doubt", "in_doubt"), ("failed", "failed"),
                                            ("awaiting_owner", "done")])
def test_executing_again_reports_the_operation_state(env, op_status, want):  # noqa: F811
    """A second execution for the same operation (a restored requests file): never done unless the operation is."""
    op_id, req_id = _pending(env)
    assert env[3].post(f"/api/admin/requests/{req_id}/approve", headers=H).status_code == 200
    if op_status == "in_doubt":
        operations.transition(op_id, "in_doubt", reason="t")
    elif op_status == "failed":
        operations.transition(op_id, "failed", reason="t")
    rid = approvals.create("account.register", "again", {"op_id": op_id})["id"]
    r = env[3].post(f"/api/admin/requests/{rid}/approve", headers=H)
    assert approvals.get(rid)["status"] == want and r.status_code == (200 if want == "done" else 409)
    assert operations.get(op_id)["status"] == op_status and len(_handoffs()) == 1  # nothing opened again


# ------------------------------------------------------------------ recovery reads the operation
def _claim_start(req_id):
    approvals.claim(req_id, "owner")
    approvals.start(req_id)
    return approvals.get(req_id)


def test_recovery_step_open_is_in_doubt_in_both(env):  # noqa: F811
    op_id, req_id = _pending(env)
    _claim_start(req_id)

    async def crashed():
        raise RuntimeError("stopped")
    with pytest.raises(RuntimeError):
        run(operations.step(op_id, "record_account", crashed))
    out = approvals.recover_stale(now=time.time() + FAR)
    assert [x["id"] for x in out] == [req_id]
    assert _state(op_id, req_id) == ("in_doubt", "in_doubt")
    assert approvals.get(req_id)["result"]["evidence"]["steps"] == {"record_account": "unknown"}


def test_recovery_after_the_handoff_opened_is_done(env):  # noqa: F811
    op_id, req_id = _pending(env)
    r = _claim_start(req_id)
    from app import admin
    run(admin._gateway_run(r, "owner"))  # completed (through the gateway), then the process stopped before finish()
    approvals.recover_stale(now=time.time() + FAR)
    assert _state(op_id, req_id) == ("done", "awaiting_owner")
    assert approvals.get(req_id)["result"]["executed"] is True


def test_recovery_with_no_step_started_is_failed_and_the_operation_untouched(env):  # noqa: F811
    op_id, req_id = _pending(env)
    _claim_start(req_id)
    approvals.recover_stale(now=time.time() + FAR)
    assert _state(op_id, req_id) == ("failed", "pending")
    assert approvals.get(req_id)["result"]["executed"] is False and _steps(op_id) == {}


# ------------------------------------------------------------------ a real SIGKILL
CHILD = r'''
import asyncio, os, signal, sys
import httpx
from app import accounts, admin, approvals, browser_sessions as bs, telegram
from test_browser_sessions import MockWorker
point, req_id = sys.argv[1], sys.argv[2]
die = lambda *a, **k: os.kill(os.getpid(), signal.SIGKILL)
bs.WORKER_TRANSPORT = httpx.MockTransport(MockWorker())
telegram.notify_event = lambda *a, **k: True
from app import tools
tools._resolve_public = lambda h: None if h in ("127.0.0.1", "internal.example") else "93.184.216.34"
if point == "in_record":
    real = accounts.create
    def create(*a, **k):
        real(*a, **k)
        die()
    accounts.create = create
if point == "before_finish":
    approvals.finish = die
asyncio.run(admin.execute_request(req_id, "owner"))
print("NOT KILLED")
'''


@pytest.mark.parametrize("point,want", [("in_record", ("in_doubt", "in_doubt")),
                                        ("before_finish", ("done", "awaiting_owner"))])
def test_killed_mid_registration_both_records_agree_after_restart(env, point, want):  # noqa: F811
    op_id, req_id = _pending(env)
    pp = os.pathsep.join([ROOT, os.path.join(ROOT, "tests")])
    p = subprocess.run([sys.executable, "-c", CHILD, point, req_id], cwd=ROOT, env={**os.environ, "PYTHONPATH": pp},
                       capture_output=True, text=True, timeout=60)
    assert p.returncode == -signal.SIGKILL, (p.returncode, p.stdout, p.stderr[-2000:])
    operations.reset()  # a new process: nothing cached from before
    assert approvals.get(req_id)["status"] == "executing"
    approvals.recover_stale(now=time.time() + FAR)
    assert _state(op_id, req_id) == want
    n_acc, n_h = len(accounts.listing()), len(_handoffs())
    assert env[3].post(f"/api/admin/requests/{req_id}/approve", headers=H).status_code == 409
    assert (len(accounts.listing()), len(_handoffs())) == (n_acc, n_h)  # nothing repeated


def test_recovery_between_steps_is_in_doubt(env):  # noqa: F811
    """record_account done, open_handoff never started: something was created, so not "nothing happened"."""
    op_id, req_id = _pending(env)
    _claim_start(req_id)

    async def recorded():
        return {"account_id": "acc_x"}
    run(operations.step(op_id, "record_account", recorded))
    approvals.recover_stale(now=time.time() + FAR)
    assert _state(op_id, req_id) == ("in_doubt", "in_doubt")
