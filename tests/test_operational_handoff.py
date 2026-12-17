"""Browser hand-off to the owner: pause on a human step, a short-lived owner-only link, resume in the same session
(also after a restart), expiry, unauthorized access, and cleanup when the task ends."""
import time

import pytest
from fastapi.testclient import TestClient

from app import approvals, browser_sessions as bs, operations
from app.main import app, run_ended
from gateway_helper import admitted, run_as  # noqa: F401
from ops_env import H, run, setup

URL = "https://shop.example/login"


@pytest.fixture
def env(tmp_path, monkeypatch):
    w, notes = setup(tmp_path, monkeypatch)
    return tmp_path, w, notes


def _start(run_id="run1", reason="login"):
    return run_as("browser_handoff", bs.request_handoff(URL, reason, run_id=run_id, purpose="read my orders"))


def test_link_is_https_fragment_short_lived_and_owner_only(env):
    _, w, notes = env
    r = _start()
    tok, op = r["token"], r["op"]
    assert op["status"] == "waiting_owner" and len(w.logins) == 1
    assert len(notes) == 1 and f"https://agos.example/handoff#t={tok}" in notes[0]["text"]
    assert "?" not in notes[0]["text"].split("https://agos.example")[1]  # no token or credential in a query
    assert "token_sha" not in op["data"] and tok not in str(operations.get(op["id"])["data"])  # only its hash is kept
    assert op["data"]["expires"] - time.time() <= bs.HANDOFF_TTL_S
    c = TestClient(app)
    assert c.post("/api/handoff/open", headers={"x-handoff-token": tok}).status_code == 401  # not signed in
    assert c.post("/api/handoff/open", headers=H).status_code == 400  # signed in, no token
    assert c.post("/api/handoff/open", headers={**H, "x-handoff-token": tok + "x"}).status_code == 400
    o = c.post("/api/handoff/open", headers={**H, "x-handoff-token": tok})
    assert o.status_code == 200 and o.json()["host"] == "shop.example"
    page = c.get("/handoff")
    assert page.headers["cache-control"] == "no-store" and page.headers["referrer-policy"] == "no-referrer"
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]


def test_no_link_without_tls(tmp_path, monkeypatch):
    w, notes = setup(tmp_path, monkeypatch, public="http://agos.example")
    with pytest.raises(bs.SessionError, match="no_tls"):
        _start()
    assert w.logins == {} and notes == [] and operations.find("handoff") == []


def test_owner_completes_and_task_resumes_in_same_session(env):
    _, w, notes = env
    r = _start()
    tok, op_id = r["token"], r["op"]["id"]
    c = TestClient(app)
    hh = {**H, "x-handoff-token": tok}
    assert c.get("/api/handoff/frame", headers=hh).status_code == 200
    assert c.post("/api/handoff/input", json={"events": [{"t": "click", "x": 5, "y": 5}]}, headers=hh).status_code == 200
    d = c.post("/api/handoff/done", headers=hh)
    assert d.status_code == 200, d.text
    h = d.json()["handoff"]
    assert h["status"] == "resumed" and h["data"]["session_id"]
    m = bs.describe(h["data"]["session_id"])
    assert m["status"] == "active" and m["handoff"] == op_id and m["run_id"] == "run1"
    # the success is backed by a deterministic check, recorded in a verifiable receipt chain
    full = operations.get(op_id)
    assert any((x.get("facts") or {}).get("evidence") == "session_captured" for x in full["receipts"])
    assert operations.verify(op_id)[0] is True
    # the link is spent: it opens nothing any more
    assert c.post("/api/handoff/open", headers=hh).status_code == 400
    # asking again returns the same hand-off, nothing new is started (no duplicate side effect)
    again = _start()
    assert again["duplicate"] is True and again["op"]["id"] == op_id and len(w.logins) == 0
    # the task ends: its hand-off closes and its task-scoped session is revoked
    out = run(bs.close_for_run("run1"))
    assert out["sessions"] == 1 and m["id"] in w.revoked
    assert operations.get(op_id)["status"] == "closed" and bs.describe(m["id"])["status"] == "revoked"


def test_resume_after_restart_is_at_most_once(env):
    _, w, _ = env
    r = _start()
    op_id = r["op"]["id"]
    operations.transition(op_id, "owner_done", reason="owner confirmed", resume_point="capture")
    bs.LOGINS.clear()  # the process restarted: in-memory login state is gone, the durable operation is not
    assert run(bs.sweep_handoffs()) == 1
    op = operations.get(op_id)
    assert op["status"] == "resumed" and op["data"]["session_id"]
    n_sessions = len([s for s in bs.listing() if s.get("handoff") == op_id])
    assert run(bs.sweep_handoffs()) == 0 and run(bs.resume_handoff(op_id))["status"] == "resumed"
    assert len([s for s in bs.listing() if s.get("handoff") == op_id]) == n_sessions == 1  # captured once


def test_capture_interrupted_midway_is_not_repeated(env):
    r = _start()
    op_id = r["op"]["id"]
    operations.transition(op_id, "owner_done", reason="x")
    with operations._tx() as c:  # a capture that started and never recorded its end (killed in the middle)
        operations._write_step(c, operations._locked(c, op_id), "capture", "started", "", insert=True)
    out = run(bs.resume_handoff(op_id))
    assert out["status"] == "failed" and "in_doubt" in str(operations.get(op_id)["receipts"][-1])
    assert [s for s in bs.listing() if s.get("handoff") == op_id] == []


def test_expired_link_refused_and_owner_told(env):
    _, w, notes = env
    r = _start()
    tok, op_id = r["token"], r["op"]["id"]
    operations.update_data(op_id, {"expires": int(time.time()) - 1})
    c = TestClient(app)
    res = c.post("/api/handoff/open", headers={**H, "x-handoff-token": tok})
    assert res.status_code == 400 and operations.get(op_id)["status"] == "expired"
    assert any("انتهت مهلة" in n["text"] for n in notes)
    assert c.post("/api/handoff/done", headers={**H, "x-handoff-token": tok}).status_code == 400


def test_agent_tool_waits_and_never_sees_the_link(env, monkeypatch):
    monkeypatch.setenv("AGOS_HANDOFF_WAIT_S", "0")
    tok = approvals.RUN_ID.set("run7")
    try:
        out = run_as("browser_handoff", bs.browser_handoff({"url": URL, "reason": "captcha"}))
    finally:
        approvals.RUN_ID.reset(tok)
    op = operations.find("handoff", run_id="run7")[0]
    assert out.startswith("خطأ") and op["id"] in out and "#t=" not in out and "agos.example" not in out
    assert op["data"]["reason"] == "captcha" and op["status"] == "waiting_owner"


def test_run_end_closes_open_handoffs(env):
    _, w, _ = env
    r = _start(run_id="run9")

    class R:
        id, status, source = "run9", "cancelled", "web"
    out = run(run_ended(R()))
    assert out["handoffs"] == 1 and operations.get(r["op"]["id"])["status"] == "closed" and w.logins == {}

    class P:  # interrupted/paused runs resume later: nothing is closed
        id, status, source = "run10", "interrupted", "web"
    r2 = _start(run_id="run10")
    run(run_ended(P()))
    assert operations.get(r2["op"]["id"])["status"] == "waiting_owner"
