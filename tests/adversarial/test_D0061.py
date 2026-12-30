"""D-0061: the requests store keeps its newest KEEP (500) entries "but never drops a pending one"; every other status
was eligible, so a request still approved or executing (its effect under way) or in_doubt (waiting for the owner's
decision) was the first one dropped whenever it was the oldest non-pending entry: a request filed long ago and approved
late is exactly that. The executor's finish() then found no request (StopIteration inside the coroutine), the outcome
of the external action was recorded nowhere, and recover_stale() could no longer see it."""
import json

import pytest

from app import approvals

MAIL = {"to": "a@example.com", "subject": "s", "body": "b"}


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("AGOS_REQUESTS_PATH", str(tmp_path / "requests.json"))
    return tmp_path / "requests.json"


def _history(store, n):  # n finished requests filed after the first one (an ordinary long-lived store)
    d = json.loads(store.read_text())
    for i in range(n):
        d["requests"].append({"id": f"req_old{i:04d}", "kind": "mail.send", "title": "t", "payload": MAIL,
                              "run_id": "", "source": "agent", "status": "done", "created": 1, "decided": 1,
                              "decided_by": "owner", "result": {}})
    store.write_text(json.dumps(d))


@pytest.mark.parametrize("state", ["executing", "approved", "in_doubt"])
def test_an_open_request_survives_the_retention_cap(store, state):
    a = approvals.create("mail.send", "first", MAIL)
    _history(store, approvals.KEEP - 1)
    approvals.claim(a["id"], "owner")
    if state != "approved":
        approvals.start(a["id"])
    if state == "in_doubt":
        approvals.finish(a["id"], False, {"why": "timeout"}, in_doubt=True)
    approvals.create("mail.send", "new", MAIL)  # one more request: the store is over KEEP
    got = approvals.get(a["id"])
    assert got is not None and got["status"] == state  # was None: the open request was dropped
    if state != "in_doubt":
        assert approvals.finish(a["id"], True, {"sent": True})["status"] == "done"  # was StopIteration


def test_the_store_still_drops_finished_history(store):
    approvals.create("mail.send", "first", MAIL)
    _history(store, approvals.KEEP + 10)
    approvals.create("mail.send", "new", MAIL)
    rs = approvals.listing()
    assert len(rs) <= approvals.KEEP + 1 and sum(r["status"] == "pending" for r in rs) == 2
