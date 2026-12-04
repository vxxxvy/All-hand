"""Roadmap P0: an approved mail.send is recorded as failed only with evidence that nothing was sent. An answer that
leaves the outcome open (5xx, a lost answer, a 200 without an id) is in_doubt: never retried automatically, resolved
only by a verified read-back (in:sent, exact Message-ID, sender, recipient, mailbox, SENT label). Gmail is a mock
transport: no real message is sent by these tests."""
import base64
import email
import email.policy
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app import admin, approvals
from app.main import app
from tests.test_approvals import H, _connect, env  # noqa: F401  (env is the shared fixture)

ACCOUNT, TO = "agos@example.com", "client@example.org"


class Gmail:
    """send_mode: ok | refuse:<status> (nothing kept) | accept:<status> (kept, then <status>) | drop (kept, answer
    lost) | noid (kept, 200 without an id) | connect (never reached)."""

    def __init__(self):
        self.send_mode, self.search_mode, self.read_mode = "ok", "ok", "ok"
        self.sent, self.store, self.incoming, self.queries = [], {}, {}, []
        self.labels, self.mailbox, self.token_ok = ["SENT"], ACCOUNT, True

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
            return httpx.Response(200, json={"emailAddress": self.mailbox})
        if path.endswith("/messages") and "q" in q:
            self.queries.append(q["q"])
            if self.search_mode == "fail":
                return httpx.Response(503)
            terms = q["q"].split()
            want = next(t for t in terms if t.startswith("rfc822msgid:")).removeprefix("rfc822msgid:")
            pool = [(g, r, self.labels) for g, r in self.store.items()] + [(g, r, l) for g, (r, l) in self.incoming.items()]
            hits = [{"id": g} for g, r, l in pool if ("in:sent" not in terms or "SENT" in l)
                    and (_msg(r)["Message-ID"] or "").strip() == want]
            return httpx.Response(200, json={"messages": hits} if hits else {})
        if "/messages/gm-" in path:
            if self.read_mode == "fail":
                return httpx.Response(503)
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
