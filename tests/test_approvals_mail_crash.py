"""Owner review of #511: an approved mail.send whose process is killed (SIGKILL, no exception handler runs) must not
stay approved/executing forever and must never be sent again. A child process approves and is killed at a chosen
point; a restarted app (its lifespan recovery and the requests listing) closes the request:
- killed after the claim, before the executing record: provably nothing sent → failed;
- killed after the executing record (before the send, after Gmail accepted, after the read-back but before
  finish()): the send may have happened → in_doubt.
Gmail is a mock transport in the child; the child appends every message Gmail "kept" to a file."""
import json
import os
import signal
import subprocess
import sys
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app import admin, approvals
from app.main import app
from tests.test_approvals import H, _connect, env  # noqa: F401  (env is the shared fixture)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

CHILD = r'''
import asyncio, json, os, signal, sys
import httpx
from app import admin, approvals
point, req_id, kept = sys.argv[1], sys.argv[2], sys.argv[3]
die = lambda: os.kill(os.getpid(), signal.SIGKILL)

def handler(req):
    p = req.url.path
    if p.endswith("/token"):
        return httpx.Response(200, json={"access_token": "at", "expires_in": 3600})
    if p.endswith("/messages/send"):
        if point == "before_send":
            die()
        with open(kept, "a") as f:
            f.write(json.loads(req.content)["raw"] + "\n")
            f.flush(); os.fsync(f.fileno())
        if point == "after_accept":
            die()
        return httpx.Response(200, json={"id": "gm-1"})
    if p.endswith("/profile"):
        return httpx.Response(200, json={"emailAddress": "agos@example.com"})
    if "/messages/gm-1" in p:
        return httpx.Response(200, json={"id": "gm-1", "labelIds": ["SENT"], "payload": {"headers": [
            {"name": "Message-ID", "value": admin.request_message_id(req_id)},
            {"name": "From", "value": "agos@example.com"}, {"name": "To", "value": "client@example.org"}]}})
    return httpx.Response(404)

admin.GOOGLE_TRANSPORT = httpx.MockTransport(handler)
if point == "after_claim":
    approvals.start = lambda *a, **k: die()
if point == "before_finish":
    approvals.finish = lambda *a, **k: die()
if point == "before_ledger_result":  # Gmail accepted, the ledger has not recorded the result yet
    from app import effects
    async def _die(*a, **k):
        die()
    effects.finish = _die
asyncio.run(admin.execute_request(req_id, "owner"))
print("NOT KILLED")
'''


def _kept(path):
    try:
        with open(path) as f:
            return [x for x in f.read().splitlines() if x]
    except FileNotFoundError:
        return []


@pytest.mark.parametrize("point,on_disk,recovered", [
    ("after_claim", "approved", "failed"),
    ("before_send", "executing", "in_doubt"),
    ("after_accept", "executing", "in_doubt"),
    ("before_finish", "executing", "in_doubt"),
    ("before_ledger_result", "executing", "in_doubt"),
])
def test_killed_mid_execution_is_recovered_never_resent(env, monkeypatch, tmp_path, point, on_disk, recovered):  # noqa: F811
    _connect()
    monkeypatch.setenv("AGOS_REQUEST_LEASE_S", "1")
    r = approvals.create("mail.send", "t", {"to": "client@example.org", "subject": "s", "body": "b"})
    kept = str(tmp_path / "kept.txt")
    p = subprocess.run([sys.executable, "-c", CHILD, point, r["id"], kept], cwd=ROOT, env={**os.environ,
                       "PYTHONPATH": ROOT}, capture_output=True, text=True, timeout=60)
    assert p.returncode == -signal.SIGKILL, (p.returncode, p.stdout, p.stderr[-2000:])
    n_kept = len(_kept(kept))
    assert n_kept == (1 if point in ("after_accept", "before_finish", "before_ledger_result") else 0)
    assert approvals.get(r["id"])["status"] == on_disk  # what the killed process left behind

    # a new process: the parent stands in for the restarted app; its Gmail would accept any send
    sends = []

    def gmail(req):
        if req.url.path.endswith("/messages/send"):
            sends.append(1)
        return httpx.Response(200, json={"access_token": "at", "expires_in": 3600, "id": "gm-9"})
    monkeypatch.setattr(admin, "GOOGLE_TRANSPORT", httpx.MockTransport(gmail))
    time.sleep(1.2)  # the child's lease (1 s) has passed
    with TestClient(app) as c:  # lifespan: the recovery loop runs at startup
        deadline = time.time() + 10
        while approvals.get(r["id"])["status"] == on_disk and time.time() < deadline:
            time.sleep(0.05)
        assert approvals.get(r["id"])["status"] == recovered
        res = approvals.get(r["id"])["result"]
        assert res["recovered"] is True
        if recovered == "failed":
            assert res["sent"] is False
        lst = c.get("/api/admin/requests", headers=H).json()
        assert next(x for x in lst["requests"] if x["id"] == r["id"])["status"] == recovered
        again = c.post(f"/api/admin/requests/{r['id']}/approve", headers=H)
        assert again.status_code == 409  # never executed again
    assert not sends and len(_kept(kept)) == n_kept  # no second message, ever

    # the requests file is rolled back (backup restore) and the owner approves again: the effects ledger, keyed by
    # the request id, still holds the slot once the killed process may have started the send
    from tests.test_mail_send_ledger import _back_to_pending
    _back_to_pending(r["id"])
    with TestClient(app) as c:
        again = c.post(f"/api/admin/requests/{r['id']}/approve", headers=H)
    if point == "after_claim":  # nothing was started in the ledger: this is the one and only send
        assert again.status_code == 200 and len(sends) == 1 and n_kept == 0
    elif point == "before_finish":  # the ledger recorded the receipt before the kill: replayed, not resent
        st = approvals.get(r["id"])
        assert again.status_code == 200 and st["status"] == "done" and st["result"]["replayed"] is True
        assert st["result"]["request_id"] == r["id"] and not sends and len(_kept(kept)) == n_kept
    else:
        assert again.status_code == 409 and approvals.get(r["id"])["status"] == "in_doubt"
        assert not sends and len(_kept(kept)) == n_kept


def test_a_live_execution_is_not_recovered_under_it(env, monkeypatch):  # noqa: F811
    """The lease is longer than the executor's timeout: a sweep during a live send leaves it alone."""
    assert admin.MAIL_EXEC_TIMEOUT < approvals.lease_seconds()
    _connect()
    r = approvals.create("mail.send", "t", {"to": "client@example.org", "subject": "s", "body": "b"})
    approvals.claim(r["id"], "o")
    approvals.start(r["id"])
    assert approvals.recover_stale() == [] and approvals.get(r["id"])["status"] == "executing"
