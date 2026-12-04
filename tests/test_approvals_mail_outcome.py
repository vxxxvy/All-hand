"""Roadmap P0: an approved mail.send is recorded as failed only with evidence that nothing was sent. An answer that
leaves the outcome open (5xx, a lost answer, a 200 without an id) is in_doubt: never retried automatically, resolved
only by a verified read-back (in:sent, exact Message-ID, sender, recipient, mailbox, SENT label). Gmail is a mock
transport: no real message is sent by these tests."""
import base64
import email
import email.policy
import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app import admin, approvals
from app.main import app
from tests.test_approvals import H, _connect, env  # noqa: F401  (env is the shared fixture)
from tests.test_mail_test_ledger import BAD

ACCOUNT, TO = "agos@example.com", "client@example.org"


class Gmail:
    """send_mode: ok | refuse:<status> (nothing kept) | accept:<status> (kept, then <status>) | drop (kept, answer
    lost) | noid (kept, 200 without an id) | connect (never reached)."""

    def __init__(self):
        self.send_mode, self.search_mode, self.read_mode = "ok", "ok", "ok"
        self.sent, self.store, self.incoming, self.queries = [], {}, {}, []
        self.labels, self.mailbox, self.token_ok = ["SENT"], ACCOUNT, True
        self.profile_mode = "ok"
        self.on_search = None  # on_search(self, n) before the n-th search is answered (Gmail's index changes)

    def handler(self, req: httpx.Request) -> httpx.Response:
        path, q = req.url.path, dict(req.url.params.multi_items())
        if path.endswith("/token"):
            if not self.token_ok:
                return httpx.Response(400, json={"error": "invalid_grant"})
            return httpx.Response(200, json={"access_token": "at-1", "expires_in": 3600})
        if path.endswith("/messages/send"):
            mode = self.send_mode
            if mode == "connect":
                raise httpx.ConnectError("refused", request=req)
            if mode.startswith("refuse:"):
                return httpx.Response(int(mode.split(":")[1]))
            raw = json.loads(req.content)["raw"]
            self.sent.append(raw)
            gid = f"gm-{len(self.store) + 1}"
            self.store[gid] = raw
            if mode == "drop":
                raise httpx.ReadTimeout("lost", request=req)
            if mode.startswith("accept:"):
                return httpx.Response(int(mode.split(":")[1]))
            if mode == "noid":
                return httpx.Response(200, json={})
            return httpx.Response(200, json={"id": gid})
        if path.endswith("/profile"):
            if self.profile_mode in BAD:
                return BAD[self.profile_mode]()
            return httpx.Response(200, json={"emailAddress": self.mailbox})
        if path.endswith("/messages") and "q" in q:
            self.queries.append(q["q"])
            if self.on_search:
                self.on_search(self, len(self.queries))
            if self.search_mode == "fail":
                return httpx.Response(503)
            if self.search_mode in BAD:
                return BAD[self.search_mode]()
            terms = q["q"].split()
            want = next(t for t in terms if t.startswith("rfc822msgid:")).removeprefix("rfc822msgid:")
            pool = [(g, r, self.labels) for g, r in self.store.items()] + [(g, r, l) for g, (r, l) in self.incoming.items()]
            hits = [{"id": g} for g, r, l in pool if ("in:sent" not in terms or "SENT" in l)
                    and (_msg(r)["Message-ID"] or "").strip() == want]
            if self.search_mode == "hide":
                hits = []
            if self.search_mode == "paged":
                return httpx.Response(200, json={"messages": hits, "nextPageToken": "p2"})
            return httpx.Response(200, json={"messages": hits} if hits else {})
        if "/messages/gm-" in path:
            if self.read_mode == "fail":
                return httpx.Response(503)
            if self.read_mode in BAD:
                return BAD[self.read_mode]()
            gid = path.rsplit("/", 1)[1]
            raw, labels = self.incoming.get(gid) or (self.store.get(gid), self.labels)
            if raw is None:
                return httpx.Response(404)
            m = _msg(raw)
            want = {h.lower() for h in req.url.params.get_list("metadataHeaders")}
            return httpx.Response(200, json={"id": gid, "labelIds": labels, "payload": {
                "headers": [{"name": k, "value": str(v)} for k, v in m.items() if k.lower() in want]}})
        return httpx.Response(404)


def _msg(raw):
    return email.message_from_bytes(base64.urlsafe_b64decode(raw), policy=email.policy.default)


def _raw(mid, frm, to):
    m = email.message.EmailMessage()
    m["From"], m["To"], m["Subject"], m["Message-ID"] = frm, to, "s", mid
    m.set_content("x")
    return base64.urlsafe_b64encode(m.as_bytes()).decode()


@pytest.fixture
def gm(env, monkeypatch):  # noqa: F811
    monkeypatch.setattr(admin, "MAIL_LOOKUP_DELAYS", (0.0, 0.0, 0.0))
    g = Gmail()
    monkeypatch.setattr(admin, "GOOGLE_TRANSPORT", httpx.MockTransport(g.handler))
    _connect()
    return TestClient(app), g


def _req():
    return approvals.create("mail.send", "t", {"to": TO, "subject": "s", "body": "b"})


def _status(rid):
    return approvals.get(rid)["status"]


def test_ok_send_is_done_with_a_verified_receipt(gm):
    c, g = gm
    r = _req()
    out = c.post(f"/api/admin/requests/{r['id']}/approve", headers=H)
    assert out.status_code == 200 and out.json()["request"]["status"] == "done"
    res = out.json()["request"]["result"]
    assert res["id"] == "gm-1" and res["state"] == "confirmed" and res["message_id_header"] == admin.request_message_id(r["id"])
    assert _msg(g.sent[0])["Message-ID"] == admin.request_message_id(r["id"])


@pytest.mark.parametrize("mode", ["accept:500", "accept:503", "drop", "noid", "refuse:500", "refuse:502"])
def test_post_send_ambiguity_is_in_doubt_not_failed(gm, mode):
    c, g = gm
    g.send_mode, g.search_mode = mode, "fail"
    r = _req()
    out = c.post(f"/api/admin/requests/{r['id']}/approve", headers=H)
    assert out.status_code == 409, out.text
    assert _status(r["id"]) == "in_doubt"
    n = len(g.sent)
    g.send_mode, g.search_mode = "ok", "ok"
    assert c.post(f"/api/admin/requests/{r['id']}/approve", headers=H).status_code == 409  # never resent
    assert len(g.sent) == n and _status(r["id"]) == "in_doubt"


@pytest.mark.parametrize("mode", ["refuse:400", "refuse:401", "refuse:403", "refuse:429", "connect"])
def test_definite_refusal_is_failed(gm, mode):
    c, g = gm
    g.send_mode = mode
    r = _req()
    assert c.post(f"/api/admin/requests/{r['id']}/approve", headers=H).status_code == 502
    assert _status(r["id"]) == "failed" and not g.sent


def test_token_failure_before_send_is_failed(gm):
    c, g = gm
    g.token_ok = False
    r = _req()
    assert c.post(f"/api/admin/requests/{r['id']}/approve", headers=H).status_code == 502
    assert _status(r["id"]) == "failed" and not g.sent


def test_accepted_then_error_resolved_by_verified_lookup(gm):
    c, g = gm
    g.send_mode = "accept:503"
    r = _req()
    out = c.post(f"/api/admin/requests/{r['id']}/approve", headers=H)
    assert out.status_code == 200, out.text
    res = out.json()["request"]["result"]
    assert out.json()["request"]["status"] == "done" and res["resolved_by"] == "in:sent rfc822msgid"
    assert res["proof"]["to"] == [TO] and res["proof"]["from"] == ACCOUNT and len(g.sent) == 1
    assert all(q.startswith("in:sent ") for q in g.queries)


def test_incoming_collision_does_not_resolve_an_unclear_send(gm):
    c, g = gm
    r = _req()
    g.incoming["gm-in"] = (_raw(admin.request_message_id(r["id"]), "stranger@example.org", ACCOUNT), ["INBOX"])
    g.send_mode = "refuse:500"
    assert c.post(f"/api/admin/requests/{r['id']}/approve", headers=H).status_code == 409
    assert _status(r["id"]) == "in_doubt" and not g.sent


def test_wrong_recipient_does_not_resolve(gm):
    c, g = gm
    r = _req()
    g.store["gm-x"] = _raw(admin.request_message_id(r["id"]), ACCOUNT, "someone-else@example.org")
    g.send_mode = "refuse:500"
    assert c.post(f"/api/admin/requests/{r['id']}/approve", headers=H).status_code == 409
    assert _status(r["id"]) == "in_doubt"


def test_read_back_without_sent_label_is_in_doubt(gm):
    c, g = gm
    g.labels = ["DRAFT"]
    r = _req()
    assert c.post(f"/api/admin/requests/{r['id']}/approve", headers=H).status_code == 409
    assert _status(r["id"]) == "in_doubt" and len(g.sent) == 1


def test_read_back_failure_after_an_id_is_done_but_only_accepted(gm):
    c, g = gm
    g.read_mode = "fail"
    r = _req()
    out = c.post(f"/api/admin/requests/{r['id']}/approve", headers=H)
    assert out.status_code == 200 and out.json()["request"]["result"]["state"] == "accepted"
    assert "confirmed_at" not in out.json()["request"]["result"]


def test_in_doubt_survives_a_restart_and_is_counted(gm):
    c, g = gm
    g.send_mode, g.search_mode = "drop", "fail"
    r = _req()
    c.post(f"/api/admin/requests/{r['id']}/approve", headers=H)
    assert approvals.counts().get("in_doubt") == 1  # read from the file: what a restarted process sees
    lst = c.get("/api/admin/requests", headers=H, params={"status": "in_doubt"}).json()["requests"]
    assert [x["id"] for x in lst] == [r["id"]] and lst[0]["result"]["unclear_answer"] == "ReadTimeout"


# ------------------------------------------------------------------ owner review of #511 (2a69e124)
def test_one_valid_and_one_invalid_candidate_is_in_doubt(gm):
    c, g = gm
    r = _req()
    mid = admin.request_message_id(r["id"])
    g.store["gm-ok"] = _raw(mid, ACCOUNT, TO)
    g.store["gm-bad"] = _raw(mid, ACCOUNT, "someone-else@example.org")
    g.send_mode = "refuse:500"
    assert c.post(f"/api/admin/requests/{r['id']}/approve", headers=H).status_code == 409
    assert _status(r["id"]) == "in_doubt" and "2 sent messages" in approvals.get(r["id"])["result"]["why"]


def test_a_further_result_page_is_in_doubt(gm):
    c, g = gm
    g.send_mode, g.search_mode = "accept:500", "paged"
    r = _req()
    assert c.post(f"/api/admin/requests/{r['id']}/approve", headers=H).status_code == 409
    assert _status(r["id"]) == "in_doubt" and len(g.sent) == 1


@pytest.mark.parametrize("where", ["profile", "search", "read"])
@pytest.mark.parametrize("bad", sorted(BAD))
def test_malformed_lookup_answers_are_in_doubt(gm, where, bad):
    c, g = gm
    g.send_mode = "accept:500"
    setattr(g, {"profile": "profile_mode", "search": "search_mode", "read": "read_mode"}[where], bad)
    r = _req()
    assert c.post(f"/api/admin/requests/{r['id']}/approve", headers=H).status_code == 409
    assert _status(r["id"]) == "in_doubt" and len(g.sent) == 1


def test_unexpected_reconciliation_error_is_in_doubt(gm, monkeypatch):
    """Any error while reconciling after the send (here: a bug-like KeyError) is in_doubt, never failed."""
    c, g = gm
    g.send_mode = "accept:500"

    async def boom(*a, **k):
        raise KeyError("x")
    monkeypatch.setattr(admin, "sent_candidates", boom)
    r = _req()
    assert c.post(f"/api/admin/requests/{r['id']}/approve", headers=H).status_code == 409
    assert _status(r["id"]) == "in_doubt" and len(g.sent) == 1


def test_unexpected_error_in_the_executor_is_in_doubt(gm, monkeypatch):
    c, g = gm

    async def boom(*a, **k):
        raise RuntimeError("unexpected")
    monkeypatch.setattr(admin, "_send_mail_request", boom)
    r = _req()
    assert c.post(f"/api/admin/requests/{r['id']}/approve", headers=H).status_code == 409
    assert _status(r["id"]) == "in_doubt"


def test_execution_timeout_is_in_doubt(gm, monkeypatch):
    import asyncio
    c, g = gm

    async def slow(*a, **k):
        await asyncio.sleep(5)
    monkeypatch.setattr(admin, "gmail_send", slow)
    monkeypatch.setattr(admin, "MAIL_EXEC_TIMEOUT", 0.2)
    r = _req()
    assert c.post(f"/api/admin/requests/{r['id']}/approve", headers=H).status_code == 409
    assert _status(r["id"]) == "in_doubt" and approvals.get(r["id"])["result"]["why"] == "execution timed out"


def test_executing_is_on_disk_before_the_send(gm, monkeypatch):
    c, g = gm
    seen = []
    real = admin.gmail_send

    async def spy(*a, **k):
        seen.append(approvals.get(r["id"])["status"])  # read from the file, as another process would
        return await real(*a, **k)
    monkeypatch.setattr(admin, "gmail_send", spy)
    r = _req()
    assert c.post(f"/api/admin/requests/{r['id']}/approve", headers=H).status_code == 200
    assert seen == ["executing"]


def test_the_executor_sends_nothing_if_the_request_was_recovered_first(gm, monkeypatch):
    c, g = gm
    real = approvals.claim

    def claim_then_recover(req_id, actor):
        out = real(req_id, actor)
        approvals.recover_stale(now=10 ** 12)  # another process closed it meanwhile
        return out
    monkeypatch.setattr(approvals, "claim", claim_then_recover)
    r = _req()
    assert c.post(f"/api/admin/requests/{r['id']}/approve", headers=H).status_code == 409
    assert not g.sent and _status(r["id"]) == "failed"


def test_recover_stale_rules(env):  # noqa: F811
    a, b, legacy, fresh = (_req() for _ in range(4))
    approvals.claim(a["id"], "o")                       # approved (claim_v=2), never executing
    approvals.claim(b["id"], "o")
    approvals.start(b["id"])                            # executing
    approvals.claim(fresh["id"], "o")
    approvals.start(fresh["id"])
    with approvals._LOCKED():                           # approved by older code: no claim_v, no lease
        d = approvals._load()
        x = next(x for x in d["requests"] if x["id"] == legacy["id"])
        x.update(status="approved", decided=1)
        approvals._save(d)
    import time
    out = approvals.recover_stale(now=time.time() + approvals.lease_seconds() / 2)
    assert [x["id"] for x in out] == [legacy["id"]] and _status(legacy["id"]) == "in_doubt"
    assert _status(a["id"]) == "approved" and _status(b["id"]) == "executing"  # leases not passed: untouched
    approvals.recover_stale(now=time.time() + approvals.lease_seconds() + 1)
    assert _status(a["id"]) == "failed" and approvals.get(a["id"])["result"]["sent"] is False
    assert _status(b["id"]) == "in_doubt" and _status(fresh["id"]) == "in_doubt"
    late = approvals.finish(b["id"], True, {"id": "gm-late"})  # a late answer never overrides the recovery
    assert late["status"] == "in_doubt" and late["late_result"]["result"] == {"id": "gm-late"}
    for rid in (a["id"], b["id"], legacy["id"]):
        with pytest.raises(approvals.ApprovalError):
            approvals.claim(rid, "o")                   # never executed again


@pytest.mark.parametrize("labels", [{"SENT": True}, "SENT", None])
def test_read_back_with_labels_that_are_not_a_list_is_in_doubt(gm, monkeypatch, labels):
    """A read-back whose labelIds is not a list of strings proves nothing, even when it 'contains' SENT
    (list({"SENT": True}) == ["SENT"]): the request stays in_doubt, never done."""
    c, g = gm
    g.send_mode = "accept:500"
    real = g.handler

    def handler(req):
        resp = real(req)
        if "/messages/gm-" in req.url.path and resp.status_code == 200:
            j = resp.json()
            j["labelIds"] = labels
            return httpx.Response(200, json=j)
        return resp
    monkeypatch.setattr(admin, "GOOGLE_TRANSPORT", httpx.MockTransport(handler))
    r = _req()
    assert c.post(f"/api/admin/requests/{r['id']}/approve", headers=H).status_code == 409
    assert _status(r["id"]) == "in_doubt" and len(g.sent) == 1


def test_read_back_of_another_message_id_is_in_doubt(gm, monkeypatch):
    c, g = gm
    g.send_mode = "accept:500"
    real = g.handler

    def handler(req):
        resp = real(req)
        if "/messages/gm-" in req.url.path and resp.status_code == 200:
            return httpx.Response(200, json={**resp.json(), "id": "gm-other"})
        return resp
    monkeypatch.setattr(admin, "GOOGLE_TRANSPORT", httpx.MockTransport(handler))
    r = _req()
    assert c.post(f"/api/admin/requests/{r['id']}/approve", headers=H).status_code == 409
    assert _status(r["id"]) == "in_doubt" and len(g.sent) == 1


def test_reconciliation_error_is_recorded_by_the_reconciliation_step(gm, monkeypatch):
    """The reconciliation step itself turns any error into in_doubt and keeps what Gmail answered; it does not
    rely on the outer executor guard (which would lose the reason and the unclear answer)."""
    c, g = gm
    g.send_mode = "accept:500"

    async def boom(*a, **k):
        raise KeyError("x")
    monkeypatch.setattr(admin, "resolve_unclear_send", boom)
    r = _req()
    assert c.post(f"/api/admin/requests/{r['id']}/approve", headers=H).status_code == 409
    res = approvals.get(r["id"])["result"]
    assert _status(r["id"]) == "in_doubt"
    assert res["why"] == "reconciliation error: KeyError" and res["unclear_answer"] == "HTTP 500", res


def test_save_fsyncs_the_record_before_it_replaces_the_file(env, monkeypatch):  # noqa: F811
    """start() must be durable before the send: the temp file is fsynced before os.replace publishes it."""
    import os
    order = []
    real_fsync, real_replace = os.fsync, os.replace
    monkeypatch.setattr(approvals.os, "fsync", lambda fd: (order.append("fsync"), real_fsync(fd))[1])
    monkeypatch.setattr(approvals.os, "replace", lambda a, b: (order.append("replace"), real_replace(a, b))[1])
    approvals.create("mail.send", "t", {"to": TO, "subject": "s", "body": "b"})
    assert order[:2] == ["fsync", "replace"], order


# ------------------------------------------------------------------ owner re-review of 6dd8b143
@pytest.mark.parametrize("n", [2, 3])
def test_a_second_message_appearing_in_a_later_lookup_is_in_doubt(gm, n):
    """One valid sent message in the first lookup, a second with the same Message-ID only in a later one (index
    lag): in_doubt, never done/confirmed, nothing resent."""
    c, g = gm
    g.send_mode = "accept:500"

    def hook(g, k):
        if k >= n and g.store:
            g.incoming["gm-dup"] = (next(iter(g.store.values())), ["SENT"])
    g.on_search = hook
    r = _req()
    assert c.post(f"/api/admin/requests/{r['id']}/approve", headers=H).status_code == 409
    assert _status(r["id"]) == "in_doubt" and len(g.sent) == 1 and len(g.queries) == n
    assert f"lookup {n}/3" in approvals.get(r["id"])["result"]["why"]


def test_two_different_candidates_in_different_lookups_are_in_doubt(gm):
    """Each lookup alone shows exactly one valid message, but not the same one: the union is two, in_doubt."""
    c, g = gm
    g.send_mode = "accept:500"

    def hook(g, k):
        if k == 2 and g.store:
            gid, raw = next(iter(g.store.items()))
            g.hidden = g.store.pop(gid)
            g.incoming["gm-dup"] = (raw, ["SENT"])
    g.on_search = hook
    r = _req()
    assert c.post(f"/api/admin/requests/{r['id']}/approve", headers=H).status_code == 409
    assert _status(r["id"]) == "in_doubt" and len(g.sent) == 1
    assert "across lookups" in approvals.get(r["id"])["result"]["why"]


def test_every_lookup_of_the_window_runs_before_a_verdict(gm):
    c, g = gm
    g.send_mode = "accept:500"
    r = _req()
    assert c.post(f"/api/admin/requests/{r['id']}/approve", headers=H).status_code == 200
    assert _status(r["id"]) == "done" and len(g.queries) == len(admin.MAIL_LOOKUP_DELAYS)


def _fail_dir_fsync(monkeypatch, when):
    """os.fsync on a directory fd raises once `when()` is true; file fsyncs keep working."""
    import os
    import stat
    real = os.fsync

    def fsync(fd):
        if when() and stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(5, "EIO on directory fsync")
        return real(fd)
    monkeypatch.setattr(approvals.os, "fsync", fsync)


def test_directory_fsync_failure_on_start_never_calls_gmail(gm, monkeypatch):
    """The executing record cannot be proven durable (directory fsync fails): Gmail is never called, and the
    request is left in a safe, recoverable state (never resent: failed with sent=false, or later in_doubt)."""
    c, g = gm
    r = _req()
    calls = []
    real_start = approvals.start

    def start(rid):
        calls.append(rid)
        return real_start(rid)
    monkeypatch.setattr(approvals, "start", start)
    broken = [True]
    _fail_dir_fsync(monkeypatch, lambda: bool(calls) and broken[0])
    sends = []

    async def no_send(*a, **k):
        sends.append(1)
        raise AssertionError("Gmail must not be called")
    monkeypatch.setattr(admin, "gmail_send", no_send)
    resp = c.post(f"/api/admin/requests/{r['id']}/approve", headers=H)
    assert resp.status_code == 409 and "لم يُنفَّذ شيء" in resp.json()["detail"], resp.text
    assert not sends and not g.sent
    st = approvals.get(r["id"])
    assert st["status"] in ("executing", "failed"), st
    broken[0] = False  # the disk is healthy again; a second approve never sends
    assert c.post(f"/api/admin/requests/{r['id']}/approve", headers=H).status_code == 409 and not g.sent
    approvals.recover_stale(now=time.time() + approvals.lease_seconds() + 1)
    assert approvals.get(r["id"])["status"] in ("failed", "in_doubt") and not g.sent


def test_directory_fsync_failure_on_claim_never_calls_gmail(gm, monkeypatch):
    c, g = gm
    r = _req()
    _fail_dir_fsync(monkeypatch, lambda: True)
    resp = c.post(f"/api/admin/requests/{r['id']}/approve", headers=H)
    assert resp.status_code >= 400 and "لم يُنفَّذ شيء" in resp.text, resp.text
    assert not g.sent


def test_save_raises_when_the_directory_fsync_fails(env, monkeypatch):  # noqa: F811
    _fail_dir_fsync(monkeypatch, lambda: True)
    with pytest.raises(approvals.ApprovalError, match="store_not_durable"):
        approvals.create("mail.send", "t", {"to": TO, "subject": "s", "body": "b"})


def test_a_candidate_gone_in_the_last_lookup_is_in_doubt_with_its_reason(gm):
    c, g = gm
    g.send_mode = "accept:500"
    g.on_search = lambda g, k: setattr(g, "search_mode", "hide" if k == len(admin.MAIL_LOOKUP_DELAYS) else "ok")
    r = _req()
    assert c.post(f"/api/admin/requests/{r['id']}/approve", headers=H).status_code == 409
    assert _status(r["id"]) == "in_doubt" and len(g.sent) == 1
    assert "no longer found" in approvals.get(r["id"])["result"]["why"]


def test_a_candidate_failing_a_check_in_an_earlier_lookup_is_in_doubt(gm):
    """Same message in every lookup, but the first read-back shows another recipient: a check failed once, so it
    never becomes proof even if later read-backs pass."""
    c, g = gm
    g.send_mode = "accept:500"
    good = {}

    def hook(g, k):
        gid, raw = next(iter(g.store.items()))
        if k == 1:
            good[gid] = raw
            g.store[gid] = _raw(_msg(raw)["Message-ID"], ACCOUNT, "someone.else@example.org")
        elif good:
            g.store[gid] = good[gid]
    g.on_search = hook
    r = _req()
    assert c.post(f"/api/admin/requests/{r['id']}/approve", headers=H).status_code == 409
    assert _status(r["id"]) == "in_doubt" and len(g.sent) == 1
    assert "recipient_mismatch" in approvals.get(r["id"])["result"]["why"]
