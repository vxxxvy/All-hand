"""The owner's mail test as an owner-authorized external action (phase E): it runs through the tool registry
(owner_mail_self_test: tier, contract) and the effects ledger under the owner's Idempotency-Key, never twice for one
key (replay, unknown outcome held, restart, concurrency), and the answer tells "accepted" (Gmail returned an id) from
"confirmed" (read back with the SENT label). Gmail is a mock transport: no real message is sent by these tests."""
import asyncio
import base64
import email
import email.message
import hashlib
import json
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient

from app import admin, effects, tool_contract, tool_registry
from app.main import app
from tests.test_admin_vault import CODE, FakeGoogle, H, env  # noqa: F401  (env is the shared fixture)

K1 = "owner-test-key-0000000001"
K2 = "owner-test-key-0000000002"


# Malformed 200 answers (roadmap P0 review of #511): each must be inconclusive, never a verdict.
BAD = {"badjson": lambda: httpx.Response(200, text="{not json"),
       "notobj": lambda: httpx.Response(200, json=["x"]),
       "badshape": lambda: httpx.Response(200, json={"messages": "x", "emailAddress": 7, "labelIds": "SENT",
                                                     "payload": []})}


class Gmail(FakeGoogle):
    """FakeGoogle plus control over the send, the lookup by Message-ID and the read-back.
    send_mode: ok | refuse:<status> (rejected, nothing kept) | accept:<status> (kept, then answers <status>) |
               noid (kept, 200 without an id) | drop (kept, the answer is lost) | connect (never reaches Gmail)."""

    def __init__(self):
        super().__init__()
        self.labels = ["SENT"]
        self.send_mode = "ok"
        self.read_mode = "ok"  # ok | fail
        self.search_mode = "ok"  # ok | hide (Gmail rewrote the Message-ID) | fail
        self.gate = None  # a threading.Event the send waits on (concurrency)
        self.store = {}  # Gmail id -> raw, every message Gmail kept
        self.searches = 0
        self.lag = 0  # the first `lag` lookups find nothing (Gmail's search index lags a just-accepted message)
        self.queries = []  # every search query Gmail received
        self.incoming = {}  # Gmail id -> (raw, labels): messages that arrived in the mailbox (not sent by AGOS)
        self.on_search = None  # called as on_search(self, n) before the n-th search is answered (index changes)
        self.mailbox = "agos.test@gmail.com"  # the address users/me/profile answers (the token's real mailbox)
        self.profile_mode = "ok"  # ok | fail

    def _keep(self, raw):
        self.sent.append(raw)
        gid = f"gm-{len(self.store) + 1}"
        self.store[gid] = raw
        return gid

    def handler(self, req):
        u = str(req.url)
        if u.startswith(admin.GMAIL + "/messages/send"):
            mode = self.send_mode
            if mode == "connect":
                raise httpx.ConnectError("refused", request=req)
            if mode.startswith("refuse:"):
                return httpx.Response(int(mode.split(":")[1]), json={"error": "x"})
            gid = self._keep(json.loads(req.content)["raw"])
            if self.gate is not None:
                self.gate.wait(5)
            if mode == "drop":
                raise httpx.ReadTimeout("response lost", request=req)
            if mode.startswith("accept:"):
                return httpx.Response(int(mode.split(":")[1]), json={"error": "backendError"})
            if mode == "noid":
                return httpx.Response(200, json={})
            if mode == "nojson":
                return httpx.Response(200, text="ok")
            return httpx.Response(200, json={"id": gid, "threadId": "th-" + gid})
        q = parse_qs(urlparse(u).query)
        if u.startswith(admin.GMAIL + "/messages?") and "q" in q:
            self.searches += 1
            if self.on_search:
                self.on_search(self, self.searches)
            if self.search_mode == "fail":
                return httpx.Response(503)
            if self.search_mode in BAD:
                return BAD[self.search_mode]()
            query = q["q"][0]
            self.queries.append(query)
            terms = query.split()
            want = next(t for t in terms if t.startswith("rfc822msgid:")).removeprefix("rfc822msgid:")
            sent_only = "in:sent" in terms
            pool = [(gid, raw, self.labels) for gid, raw in self.store.items()]
            pool += [(gid, raw, labels) for gid, (raw, labels) in self.incoming.items()]
            hits = [] if self.search_mode == "hide" or self.searches <= self.lag else [
                {"id": gid} for gid, raw, labels in pool
                if (not sent_only or "SENT" in labels)
                and (email.message_from_bytes(base64.urlsafe_b64decode(raw))["Message-ID"] or "").strip() == want]
            if self.search_mode == "paged":
                return httpx.Response(200, json={"messages": hits, "nextPageToken": "p2"})
            return httpx.Response(200, json={"messages": hits} if hits else {})
        if u.startswith(admin.GMAIL + "/profile"):
            if self.profile_mode == "fail":
                return httpx.Response(503)
            if self.profile_mode in BAD:
                return BAD[self.profile_mode]()
            return httpx.Response(200, json={"emailAddress": self.mailbox})
        if u.startswith(admin.GMAIL + "/messages/gm-"):
            if self.read_mode == "fail":
                return httpx.Response(503)
            if self.read_mode in BAD:
                return BAD[self.read_mode]()
            gid = u.rsplit("/", 1)[1].split("?")[0]
            raw, labels = self.incoming.get(gid) or (self.store.get(gid), self.labels)
            if raw is None:
                return httpx.Response(404)
            if q["format"] == ["minimal"]:
                return httpx.Response(200, json={"id": gid, "labelIds": labels})
            assert q["format"] == ["metadata"]  # headers only: the body is never read
            m = email.message_from_bytes(base64.urlsafe_b64decode(raw))
            want = {h.lower() for h in q.get("metadataHeaders", [])}
            hs = [{"name": k, "value": str(v)} for k, v in m.items() if k.lower() in want]
            return httpx.Response(200, json={"id": gid, "labelIds": labels, "payload": {"headers": hs}})
        return super().handler(req)


def connect(c, g):
    c.put("/api/admin/secrets/GOOGLE_OAUTH_CLIENT_ID", json={"value": "cid.apps.googleusercontent.com"}, headers=H)
    c.put("/api/admin/secrets/GOOGLE_OAUTH_CLIENT_SECRET", json={"value": "cs-test"}, headers=H)
    url = c.post("/api/admin/google/start", headers=H).json()["auth_url"]
    q = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
    g.challenge = q["code_challenge"]
    ok = c.get("/api/oauth/google/callback", params={"state": q["state"], "code": "auth-code"}, follow_redirects=False)
    assert "google=connected" in ok.headers["location"]


@pytest.fixture
def mail(env, monkeypatch):  # noqa: F811
    monkeypatch.setenv("AGOS_TOOL_BACKOFF_SCALE", "0")
    monkeypatch.setattr(admin, "MAIL_LOOKUP_DELAYS", (0.0, 0.0, 0.0))
    effects.reset()
    tool_contract.reset_counts()
    g = Gmail()
    monkeypatch.setattr(admin, "GOOGLE_TRANSPORT", httpx.MockTransport(g.handler))
    c = TestClient(app)
    connect(c, g)
    yield c, g
    effects.reset()


def post(c, key=None, headers=H):
    return c.post("/api/admin/mail/test", headers={**headers, **({"idempotency-key": key} if key else {})})


def test_confirmed_receipt_is_signed_and_goes_through_the_ledger(mail):
    c, g = mail
    r = post(c, K1)
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["state"] == "confirmed" and not j["replayed"] and j["to"] == "agos.test@gmail.com" and j["id"] == "gm-1"
    rec = j["receipt"]
    assert rec["state"] == "confirmed" and rec["labels"] == ["SENT"] and rec["confirmed_at"]
    assert rec["mac"] == effects.mac({k: v for k, v in rec.items() if k != "mac"})  # keyed: not forgeable without KEK
    assert K1 not in json.dumps(rec)  # the key itself is not stored in the receipt, only its hash
    assert len(g.sent) == 1 and b"To: agos.test@gmail.com" in base64.urlsafe_b64decode(g.sent[0])
    chain = "owner-mail-test:" + hashlib.sha256(K1.encode()).hexdigest()[:40]
    rows = asyncio.run(effects.chain_effects(chain))
    assert [(x["tool"], x["status"]) for x in rows] == [("owner_mail_self_test", "done")]
    ev = [e for e in tool_registry.audit_log(20) if e["event"] == "owner_mail_test"]
    assert ev and ev[-1]["detail"] == "ok" and ev[-1]["actor"]


def test_same_key_replays_and_never_sends_twice(mail):
    c, g = mail
    a = post(c, K1).json()
    b = post(c, K1).json()
    assert b["replayed"] and b["id"] == a["id"] and b["receipt"] == a["receipt"]
    assert len(g.sent) == 1
    d = post(c, K2).json()  # another key: another (owner-authorized) message
    assert not d["replayed"] and d["id"] != a["id"] and len(g.sent) == 2


def test_replay_survives_a_restart(mail):
    c, g = mail
    a = post(c, K1).json()
    effects.reset()  # a new process: the ledger file is the only memory
    b = post(c, K1).json()
    assert b["replayed"] and b["id"] == a["id"] and len(g.sent) == 1


def test_accepted_is_not_reported_as_confirmed(mail):
    """Gmail returned an id but the read-back failed: accepted (the provider's answer), never confirmed."""
    c, g = mail
    g.read_mode = "fail"
    j = post(c, K2).json()
    assert j["state"] == "accepted" and j["receipt"]["confirm_error"] == "HTTPException" and "confirmed_at" not in j["receipt"]


def test_read_back_without_sent_label_is_in_doubt_not_accepted(mail):
    """P0 (roadmap phase 1.2): a read-back that shows no SENT label contradicts the send; it is no longer a note on an
    accepted receipt. The outcome is unknown and the key is held, never sent again."""
    c, g = mail
    g.labels = ["DRAFT"]
    r = post(c, K1)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "in_doubt", r.text
    g.labels = ["SENT"]
    assert post(c, K1).status_code == 409 and len(g.sent) == 1


@pytest.mark.parametrize("status", sorted(admin.GMAIL_DEFINITE_REFUSAL))
def test_definite_refusal_is_failed_and_a_retry_may_send(mail, status):
    c, g = mail
    g.send_mode = f"refuse:{status}"
    r = post(c, K1)
    assert r.status_code == 502 and not g.sent
    g.send_mode = "ok"
    r = post(c, K1)  # Gmail rejected the request: the ledger lets the same key try again
    assert r.status_code == 200 and r.json()["state"] == "confirmed" and len(g.sent) == 1


def test_connection_never_made_is_failed_and_a_retry_may_send(mail):
    c, g = mail
    g.send_mode = "connect"
    assert post(c, K1).status_code == 502 and not g.sent
    g.send_mode = "ok"
    assert post(c, K1).json()["state"] == "confirmed" and len(g.sent) == 1


@pytest.mark.parametrize("status", [500, 502, 503, 504, 408, 409])
def test_accepted_then_error_is_found_by_message_id_never_resent(mail, status):
    """Owner review of PR #506: Gmail keeps the message, then answers an error. The receipt comes from the lookup."""
    c, g = mail
    g.send_mode = f"accept:{status}"
    r = post(c, K1)
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["receipt"]["resolved_by"] == "in:sent rfc822msgid" and j["receipt"]["unclear_answer"] == f"HTTP {status}"
    assert j["state"] == "confirmed" and j["id"] == "gm-1" and len(g.sent) == 1
    g.send_mode = "ok"
    again = post(c, K1).json()
    assert again["replayed"] and again["id"] == "gm-1" and len(g.sent) == 1


@pytest.mark.parametrize("mode", ["accept:500", "accept:503", "noid", "nojson", "drop"])
@pytest.mark.parametrize("search", ["hide", "fail"])
def test_unclear_answer_not_resolved_is_held_never_resent(mail, mode, search):
    """Accepted by Gmail, but not findable (Message-ID rewritten) or the lookup fails: unknown, never a second send."""
    c, g = mail
    g.send_mode, g.search_mode = mode, search
    r = post(c, K1)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "in_doubt", r.text
    # not found: the whole window is searched; a failed lookup ends it at once (a gap is never a verdict)
    assert len(g.sent) == 1 and g.searches == (len(admin.MAIL_LOOKUP_DELAYS) if search == "hide" else 1)
    g.send_mode, g.search_mode = "ok", "ok"
    for _ in range(2):
        r = post(c, K1)
        assert r.status_code == 409 and r.json()["detail"]["code"] == "in_doubt"
    assert len(g.sent) == 1
    effects.reset()
    assert post(c, K1).status_code == 409 and len(g.sent) == 1  # still held after a restart


def test_5xx_without_acceptance_is_still_never_resent(mail):
    """A 500 where Gmail really kept nothing: indistinguishable from the case above, so it is held too (no evidence
    that nothing was accepted is a reason to retry)."""
    c, g = mail
    g.send_mode = "refuse:500"  # rejected without keeping, but 500 is not a definite refusal
    r = post(c, K1)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "in_doubt" and not g.sent
    g.send_mode = "ok"
    assert post(c, K1).status_code == 409 and not g.sent


def test_the_message_id_is_deterministic_per_key(mail):
    c, g = mail
    post(c, K1)
    raw = base64.urlsafe_b64decode(g.sent[0])
    assert f"Message-ID: {admin.mail_test_message_id(K1)}".encode() in raw
    assert admin.mail_test_message_id(K1) != admin.mail_test_message_id(K2) and K1.encode() not in raw


def test_token_failure_sends_nothing_and_may_retry(mail, monkeypatch):
    c, g = mail

    async def no_token():
        raise admin.HTTPException(502, "token refresh failed")
    monkeypatch.setattr(admin, "access_token", no_token)
    assert post(c, K1).status_code == 502 and not g.sent


def test_unknown_outcome_is_held_never_resent(mail):
    c, g = mail
    g.send_mode = "drop"  # the request reached Gmail, the answer was lost
    g.search_mode = "hide"
    r = post(c, K1)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "in_doubt" and len(g.sent) == 1
    g.send_mode = "ok"
    r = post(c, K1)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "in_doubt"
    assert len(g.sent) == 1  # never a second message for the same key
    effects.reset()
    assert post(c, K1).status_code == 409 and len(g.sent) == 1  # still held after a restart


def test_concurrent_same_key_sends_once(mail):
    import threading
    c, g = mail
    g.gate = threading.Event()

    async def both():
        tr = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=tr, base_url="http://t") as ac:
            hd = {**H, "idempotency-key": K1}
            t1 = asyncio.create_task(ac.post("/api/admin/mail/test", headers=hd))
            await asyncio.sleep(0.3)
            t2 = asyncio.create_task(ac.post("/api/admin/mail/test", headers=hd))
            await asyncio.sleep(0.3)
            g.gate.set()
            return await asyncio.gather(t1, t2)

    r1, r2 = asyncio.run(both())
    assert len(g.sent) == 1
    codes = sorted([r1.status_code, r2.status_code])
    assert codes[0] == 200 and codes[1] in (200, 409)
    if codes[1] == 200:
        assert r1.json()["id"] == r2.json()["id"]


def test_many_retries_of_one_key_keep_replaying(mail):
    c, g = mail
    first = post(c, K1).json()
    for _ in range(8):  # beyond the contract's per-run limit (3): each request is its own run, the slot is the key's
        assert post(c, K1).json()["id"] == first["id"]
    assert len(g.sent) == 1


def test_account_changed_under_the_same_key_is_not_sent(mail, monkeypatch):
    c, g = mail
    post(c, K1)
    real = admin.google_account
    monkeypatch.setattr(admin, "google_account", lambda p: {**real(p), "email": "other@gmail.com"})
    r = post(c, K1)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "replay_conflict" and len(g.sent) == 1


def test_ledger_unavailable_sends_nothing(mail, monkeypatch):
    c, g = mail

    async def down(*a, **k):
        raise effects.LedgerUnavailable("down")
    monkeypatch.setattr(effects, "begin", down)
    r = post(c, K1)
    assert r.status_code == 503 and not g.sent


def test_forbidden_by_the_owner_sends_nothing(mail):
    c, g = mail
    tool_registry.set_override("owner_mail_self_test", "owner", tier="forbidden")
    try:
        assert post(c, K1).status_code == 409 and not g.sent
    finally:
        tool_registry.set_override("owner_mail_self_test", "owner", tier="approval")


def test_key_validation_auth_and_generated_key(mail):
    c, g = mail
    assert post(c, "short").status_code == 400
    assert post(c, "bad key with spaces!!!!").status_code == 400
    assert post(c, K1, headers={}).status_code == 401
    assert not g.sent
    j = post(c).json()  # no key: one is issued so a retry can reuse it
    assert len(j["idempotency_key"]) >= 16 and len(g.sent) == 1
    assert post(c, j["idempotency_key"]).json()["replayed"] and len(g.sent) == 1


def test_no_agent_can_reach_the_self_test():
    from app.agents import ROLES
    assert not any("owner_mail_self_test" in r.tools for r in ROLES.values())
    spec = tool_registry.get("owner_mail_self_test")
    assert spec and spec.native_approval and spec.side_effect == "message" and spec.tier == "approval"
    every = {t for r in ROLES.values() for t in r.tools}
    out = asyncio.run(tool_registry.call("owner_mail_self_test", {"spec": {"to": "x@y.z", "idempotency_key": K1}},
                                         every))
    assert out.startswith(tool_contract.ERROR_MARK)


# ------------------------------------------------------------------ independent re-review of 4deda068
def test_found_on_a_later_lookup_when_the_index_lags(mail):
    """Gmail kept the message, answered 503, and its search finds it only on the second lookup: resolved, one send."""
    c, g = mail
    g.send_mode, g.lag = "accept:503", 1
    r = post(c, K1)
    assert r.status_code == 200 and r.json()["receipt"]["resolved_by"] == "in:sent rfc822msgid", r.text
    assert g.searches == len(admin.MAIL_LOOKUP_DELAYS) and len(g.sent) == 1  # the whole window, never the first hit


def test_the_lookup_waits_between_attempts(mail, monkeypatch):
    c, g = mail
    slept = []

    async def sleep(s):
        slept.append(s)
    monkeypatch.setattr(admin, "MAIL_LOOKUP_DELAYS", (0.0, 2.0, 5.0))
    monkeypatch.setattr(admin.asyncio, "sleep", sleep)
    g.send_mode, g.search_mode = "accept:500", "hide"
    assert post(c, K1).status_code == 409
    assert slept == [2.0, 5.0] and g.searches == 3 and sum(admin.MAIL_LOOKUP_DELAYS) < 40  # the contract's timeout


def test_token_transport_failure_sends_nothing_and_may_retry(mail, monkeypatch):
    """A network error while refreshing the token happens before the send: a definite failure, not an unknown."""
    c, g = mail
    real = admin.access_token

    async def no_token():
        raise httpx.ConnectError("token endpoint down")
    monkeypatch.setattr(admin, "access_token", no_token)
    r = post(c, K1)
    assert r.status_code == 502 and r.json()["detail"]["code"] != "in_doubt" and not g.sent
    monkeypatch.setattr(admin, "access_token", real)
    assert post(c, K1).json()["state"] == "confirmed" and len(g.sent) == 1


def test_the_send_uses_the_token_obtained_before_it(mail, monkeypatch):
    """The token is taken once, before the send: a token failure can never happen after the request might have left."""
    c, g = mail
    calls = []
    real = admin.access_token

    async def counted():
        calls.append(1)
        return await real()
    monkeypatch.setattr(admin, "access_token", counted)
    assert post(c, K1).status_code == 200
    assert len(calls) == 1  # one before the send, reused by the read-back; none inside gmail_send


@pytest.mark.parametrize("mode", ["noid", "nojson"])
def test_gmail_send_never_claims_success_without_a_message_id(mail, mode):
    """Also for the other callers (approved mail.send, monitor): a 200 without an id is not a receipt."""
    import asyncio
    c, g = mail
    g.send_mode = mode


    from app import effects

    async def go():  # as inside the monitor's ledger slot (the only paths that may send are ledger slots)
        t = effects.ACTIVE.set(("k" * 64, "monitor_alert_mail"))
        try:
            return await admin.gmail_send("agos.test@gmail.com", "s", "b")
        finally:
            effects.ACTIVE.reset(t)
    from gateway_helper import admitted
    with pytest.raises(admin.GmailUnclearReply), admitted("monitor_alert_mail"):  # inside its builtin (admin._http)
        asyncio.run(go())
    assert len(g.sent) == 1


# ------------------------------------------------------------------ P0: proof of sending (roadmap phase 1)
def _raw(mid, frm="stranger@example.org", to="agos.test@gmail.com"):
    m = email.message.EmailMessage()
    m["From"], m["To"], m["Subject"], m["Message-ID"] = frm, to, "re", mid
    m.set_content("x")
    return base64.urlsafe_b64encode(m.as_bytes()).decode()


def test_incoming_message_id_collision_is_not_a_send_receipt(mail):
    """An incoming message that carries the test's Message-ID (anyone can write any Message-ID) must not be taken as
    proof that AGOS sent it. Gmail answered 500 and kept nothing: the outcome stays unknown, no receipt."""
    c, g = mail
    g.incoming["gm-in-1"] = (_raw(admin.mail_test_message_id(K1)), ["INBOX", "UNREAD"])
    g.send_mode = "refuse:500"
    r = post(c, K1)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "in_doubt", r.text
    assert not g.sent and all(q.split()[0] == "in:sent" for q in g.queries) and g.queries


@pytest.mark.parametrize("frm,to,labels", [
    ("stranger@example.org", "agos.test@gmail.com", ["SENT"]),   # wrong sender, even if labelled SENT
    ("agos.test@gmail.com", "someone@example.org", ["SENT"]),     # wrong recipient
    ("agos.test@gmail.com", "agos.test@gmail.com", ["INBOX"]),    # right headers, but not a sent message
])
def test_lookup_hit_with_wrong_metadata_is_not_a_receipt(mail, frm, to, labels):
    c, g = mail
    g.incoming["gm-in-1"] = (_raw(admin.mail_test_message_id(K1), frm, to), labels)
    g.send_mode = "refuse:503"
    r = post(c, K1)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "in_doubt", r.text
    assert not g.sent


def test_lookup_in_another_mailbox_is_not_a_receipt(mail):
    """The token answers for another mailbox than the connected account: nothing it finds proves AGOS's send."""
    c, g = mail
    g.send_mode, g.mailbox = "accept:500", "other@gmail.com"
    r = post(c, K1)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "in_doubt" and len(g.sent) == 1


def test_read_back_in_another_mailbox_is_not_confirmed(mail):
    c, g = mail
    g.mailbox = "other@gmail.com"
    r = post(c, K1)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "in_doubt" and len(g.sent) == 1


def test_read_back_with_another_message_id_is_in_doubt(mail, monkeypatch):
    c, g = mail
    real = admin.mail_test_message_id
    monkeypatch.setattr(admin, "gmail_metadata", _meta_with_mid("<other@x>", admin.gmail_metadata))
    r = post(c, K1)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "in_doubt" and real(K1) != "<other@x>"


def _meta_with_mid(mid, real):
    async def meta(gid, *, token):
        out = await real(gid, token=token)
        return {**out, "message_id": mid}
    return meta


def test_multiple_sent_matches_are_in_doubt(mail):
    """Two sent messages with the one deterministic Message-ID: something sent twice. Not a single receipt."""
    c, g = mail
    mid = admin.mail_test_message_id(K1)
    g.store["gm-x1"] = _raw(mid, "agos.test@gmail.com", "agos.test@gmail.com")
    g.store["gm-x2"] = _raw(mid, "agos.test@gmail.com", "agos.test@gmail.com")
    g.send_mode = "refuse:500"
    r = post(c, K1)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "in_doubt", r.text


def test_lookup_read_back_failure_is_in_doubt(mail):
    c, g = mail
    g.send_mode, g.read_mode = "accept:500", "fail"
    r = post(c, K1)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "in_doubt" and len(g.sent) == 1


def test_verified_lookup_receipt_carries_the_proof(mail):
    c, g = mail
    g.send_mode = "accept:502"
    j = post(c, K1).json()
    rec = j["receipt"]
    assert j["state"] == "confirmed" and rec["resolved_by"] == "in:sent rfc822msgid"
    assert rec["proof"] == {"message_id": admin.mail_test_message_id(K1), "from": "agos.test@gmail.com",
                            "to": ["agos.test@gmail.com"], "mailbox": "agos.test@gmail.com", "sent_label": True}


# ------------------------------------------------------------------ owner review of #511 (2a69e124)
def test_one_valid_and_one_invalid_candidate_is_in_doubt(mail):
    """A sent message that passes every check and another sent message with the same Message-ID that fails one:
    uniqueness is decided on ALL candidates, so this is in_doubt, not a receipt."""
    c, g = mail
    mid = admin.mail_test_message_id(K1)
    g.store["gm-ok"] = _raw(mid, "agos.test@gmail.com", "agos.test@gmail.com")
    g.store["gm-bad"] = _raw(mid, "stranger@example.org", "agos.test@gmail.com")
    g.send_mode = "refuse:500"
    r = post(c, K1)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "in_doubt", r.text


def test_a_further_result_page_is_in_doubt(mail):
    c, g = mail
    g.send_mode, g.search_mode = "accept:500", "paged"
    r = post(c, K1)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "in_doubt" and len(g.sent) == 1


@pytest.mark.parametrize("where", ["profile", "search", "read"])
@pytest.mark.parametrize("bad", sorted(BAD))
def test_malformed_lookup_answers_are_in_doubt(mail, where, bad):
    c, g = mail
    g.send_mode = "accept:500"
    setattr(g, {"profile": "profile_mode", "search": "search_mode", "read": "read_mode"}[where], bad)
    r = post(c, K1)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "in_doubt", r.text
    assert len(g.sent) == 1
    g.send_mode, g.profile_mode, g.search_mode, g.read_mode = "ok", "ok", "ok", "ok"
    assert post(c, K1).status_code == 409 and len(g.sent) == 1  # held, never resent


@pytest.mark.parametrize("where", ["profile", "read"])
@pytest.mark.parametrize("bad", sorted(BAD))
def test_malformed_read_back_after_an_id_is_only_accepted(mail, where, bad):
    """Gmail returned an id; a malformed read-back proves nothing more: accepted, never confirmed."""
    c, g = mail
    setattr(g, "profile_mode" if where == "profile" else "read_mode", bad)
    j = post(c, K1).json()
    assert j["state"] == "accepted" and j["receipt"]["confirm_error"] and "confirmed_at" not in j["receipt"]


# ------------------------------------------------------------------ owner re-review of 6dd8b143 (index lag)
def _dup_on(n):
    """From the n-th search on, a second SENT message with the same Message-ID becomes visible (lagging index)."""
    def hook(g, k):
        if k >= n and g.store:
            g.incoming["gm-dup"] = (next(iter(g.store.values())), ["SENT"])
    return hook


@pytest.mark.parametrize("n", [2, 3])
def test_a_second_message_appearing_in_a_later_lookup_is_in_doubt(mail, n):
    """The first lookup sees exactly one valid sent message; a later lookup also sees a second one with the same
    Message-ID. Stopping at the first hit would have confirmed it: it must be in_doubt, never confirmed, never resent."""
    c, g = mail
    g.send_mode, g.on_search = "accept:503", _dup_on(n)
    r = post(c, K1)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "in_doubt", r.text
    assert g.searches == n and len(g.sent) == 1
    g.send_mode, g.on_search = "ok", None
    assert post(c, K1).status_code == 409 and len(g.sent) == 1


def test_a_lookup_failing_after_a_hit_is_in_doubt(mail):
    c, g = mail
    g.send_mode = "accept:503"
    g.on_search = lambda g, k: setattr(g, "search_mode", "fail" if k == 2 else "ok")
    r = post(c, K1)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "in_doubt", r.text
    assert len(g.sent) == 1


def test_a_candidate_gone_in_the_last_lookup_is_in_doubt(mail):
    c, g = mail
    g.send_mode = "accept:503"
    g.on_search = lambda g, k: setattr(g, "search_mode", "hide" if k == len(admin.MAIL_LOOKUP_DELAYS) else "ok")
    r = post(c, K1)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "in_doubt", r.text
    assert len(g.sent) == 1
