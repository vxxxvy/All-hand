"""Crash recovery and outcomes for every AGOS Request kind, not only mail.send (roadmap phase 6).

- Every kind that executes records `executing` durably (approvals.start) before it acts, with a lease longer than its
  execution budget (admin.exec_budget), so a live execution is never recovered under it.
- A request a stopped process left open is closed per kind (approvals.recover_stale), never executed again:
  effect.review → done (a review executes nothing); approved but never started → failed (executed: false);
  executing with no possible effect outside AGOS (browser.session_read, a read/compute tool.call) → failed;
  anything else (whatsapp.send, account.register, tool.promote, a guarded tool.call) → in_doubt.
- whatsapp.send: an answer that is not a definite refusal (a dropped connection after connecting, 5xx, 408) is
  in_doubt, never "failed" and never resent; a 200 with an unreadable body is still a send.
- tool.call: an approved guarded tool (message / money / write_external) runs inside the effects ledger under the
  request's own slot: replayed (not repeated) if executed again, in_doubt if its outcome is unknown.
"""
import asyncio
import json
import os
import signal
import subprocess
import sys
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app import admin, approvals, effects, store, tool_registry as reg, whatsapp
from app.main import app
from tests.test_approvals import H, env  # noqa: F401  (env is the shared fixture)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FAR = 10 ** 6  # seconds: past any lease


def run(c):
    return asyncio.run(c)


def _inject(kind, status, payload, claim_v=3, lease_until=None, **kw):
    """A request as a (possibly older) process left it on disk."""
    now = time.time()
    r = {"id": f"rq-{kind.replace('.', '-')}-{status}-{claim_v}-{len(payload)}-{time.monotonic_ns()}", "kind": kind,
         "title": "t", "payload": payload, "status": status, "created": int(now), "run_id": "",
         "decided": int(now), "decided_by": "o", "lease_until": now if lease_until is None else lease_until, **kw}
    if claim_v:
        r["claim_v"] = claim_v
    with approvals._LOCKED():
        d = approvals._load()
        d["requests"].append(r)
        approvals._save(d)
    return r["id"]


CALC = {"tool": "calculate", "args": {"program": "1+1"}, "side_effect": "compute"}
EMAIL = {"tool": "request_email", "args": {}, "side_effect": "message"}


# ------------------------------------------------------------------ recover_stale: one rule per kind
@pytest.mark.parametrize("kind,payload,status,claim_v,want", [
    ("effect.review", {"tool": "x", "ledger": "k"}, "approved", 3, "done"),
    ("effect.review", {"tool": "x", "ledger": "k"}, "approved", 2, "done"),
    # approved by this code (claim_v 3): execution starts only after a durable executing record
    ("whatsapp.send", {"to": "1"}, "approved", 3, "failed"),
    ("account.register", {"op_id": "o"}, "approved", 3, "failed"),
    ("tool.promote", {"op_id": "o"}, "approved", 3, "failed"),
    ("tool.call", dict(EMAIL), "approved", 3, "failed"),
    ("browser.session_read", {"session_id": "s"}, "approved", 3, "failed"),
    # approved by older code (no executing step for this kind): it may have executed
    ("whatsapp.send", {"to": "1"}, "approved", 2, "in_doubt"),
    ("account.register", {"op_id": "o"}, "approved", 0, "in_doubt"),
    ("tool.call", dict(EMAIL), "approved", 2, "in_doubt"),
    ("browser.session_read", {"session_id": "s"}, "approved", 2, "failed"),  # read-only either way
    ("tool.call", dict(CALC), "approved", 2, "failed"),
    # executing: per possible effect
    ("whatsapp.send", {"to": "1"}, "executing", 3, "in_doubt"),
    ("account.register", {"op_id": "o"}, "executing", 3, "in_doubt"),
    ("tool.promote", {"op_id": "o"}, "executing", 3, "in_doubt"),
    ("tool.call", dict(EMAIL), "executing", 3, "in_doubt"),
    ("tool.call", dict(CALC), "executing", 3, "failed"),
    ("browser.session_read", {"session_id": "s"}, "executing", 3, "failed"),
    # the request says compute, the registered tool does not (or is gone): it could have acted
    ("tool.call", {"tool": "request_email", "args": {}, "side_effect": "compute"}, "executing", 3, "in_doubt"),
    ("tool.call", {"tool": "mcp:gone.tool", "args": {}, "side_effect": "read"}, "executing", 3, "in_doubt"),
    ("tool.call", {"tool": "calculate", "args": {}}, "executing", 3, "in_doubt"),  # no side_effect recorded
])
def test_recover_stale_per_kind(env, kind, payload, status, claim_v, want):  # noqa: F811
    rid = _inject(kind, status, payload, claim_v=claim_v)
    out = approvals.recover_stale(now=time.time() + FAR)
    assert [x["id"] for x in out] == [rid]
    r = approvals.get(rid)
    assert r["status"] == want and r["result"]["recovered"] is True
    if want == "failed":
        assert r["result"].get("executed") in (False, "interrupted")
        if r["result"]["executed"] == "interrupted":
            assert r["result"]["external_effect"] is False
    if want == "done":
        assert r["result"] == {**r["result"], "reviewed": True, "executed": False}
    assert approvals.recover_stale(now=time.time() + 2 * FAR) == []  # closed once


def test_every_kind_is_recovered(env):  # noqa: F811
    assert set(approvals.RECOVER_KINDS) == set(approvals.KINDS)


def test_a_live_lease_is_left_alone(env):  # noqa: F811
    rid = _inject("whatsapp.send", "executing", {"to": "1"}, lease_until=time.time() + 100)
    assert approvals.recover_stale(now=time.time() + 50) == [] and approvals.get(rid)["status"] == "executing"
    assert approvals.recover_stale(now=time.time() + 101)[0]["status"] == "in_doubt"


def test_start_lease_covers_the_execution_budget(env, monkeypatch):  # noqa: F811
    monkeypatch.setenv("AGOS_REQUEST_LEASE_S", "5")
    rid = _inject("whatsapp.send", "approved", {"to": "1"}, lease_until=time.time() + 5)
    t = time.time()
    approvals.start(rid, lease_s=1000)
    assert approvals.get(rid)["lease_until"] >= t + 999.99
    rid2 = _inject("whatsapp.send", "approved", {"to": "2"}, lease_until=time.time() + 5)
    approvals.start(rid2, lease_s=1)  # never below the configured lease
    assert approvals.get(rid2)["lease_until"] >= t + 4.99


def test_exec_budget_is_above_the_contract_and_below_the_lease(env):  # noqa: F811
    from app import tool_contract
    for name in ("calculate", "web_search", "world_bank", "run_python"):
        spec = reg.get(name)
        c = tool_contract.contract_of(spec)
        b = admin.exec_budget({"kind": "tool.call", "payload": {"tool": name}})
        n = max(1, c.retry.attempts if c.idempotent else 1)
        assert b > c.timeout_s * n  # the contract's own timeout (ledger first) fires before wait_for
    assert admin.exec_budget({"kind": "whatsapp.send", "payload": {}}) + admin.EXEC_LEASE_MARGIN \
        <= approvals.lease_seconds()


# ------------------------------------------------------------------ whatsapp.send outcomes
TOKEN = "EAAG-fake-token-never-in-logs-0123456789"
WA = {"to": "16505551234", "type": "text", "text": "مرحبا", "cost": {"paid": False, "class": "service"}}


def _wa(monkeypatch, handler):
    for k, v in (("WHATSAPP_TOKEN", TOKEN), ("WHATSAPP_PHONE_NUMBER_ID", "1065"), ("WHATSAPP_APP_SECRET", "s"),
                 ("WHATSAPP_VERIFY_TOKEN", "v")):
        from app import vault
        vault.put(k, v)
    monkeypatch.delenv("AGOS_WHATSAPP_PATH", raising=False)
    monkeypatch.setattr(whatsapp, "TRANSPORT", httpx.MockTransport(handler))
    whatsapp._RATE.clear()
    monkeypatch.setattr(whatsapp, "precheck", lambda p: None)  # the window/caps are tested in test_whatsapp.py
    return approvals.get(_inject("whatsapp.send", "pending", dict(WA), claim_v=0))


def _raise(exc):
    def h(req):
        raise exc("boom", request=req)
    return h


@pytest.mark.parametrize("handler,want,code", [
    (_raise(httpx.ReadTimeout), "in_doubt", 409),
    (_raise(httpx.RemoteProtocolError), "in_doubt", 409),
    (_raise(httpx.WriteError), "in_doubt", 409),
    (lambda req: httpx.Response(500, json={"error": {"message": "x", "code": 1}}), "in_doubt", 409),
    (lambda req: httpx.Response(503, text="down"), "in_doubt", 409),
    (lambda req: httpx.Response(408, text="timeout"), "in_doubt", 409),
    (_raise(httpx.ConnectError), "failed", 502),
    (_raise(httpx.ConnectTimeout), "failed", 502),
    (lambda req: httpx.Response(400, json={"error": {"message": f"bad {TOKEN}", "code": 100}}), "failed", 502),
    (lambda req: httpx.Response(401, json={"error": {"message": "x", "code": 190}}), "failed", 502),
    (lambda req: httpx.Response(200, text="not json"), "done", 200),
    (lambda req: httpx.Response(200, json={"messages": [{"id": "wamid.1"}]}), "done", 200),
])
def test_whatsapp_outcomes(env, monkeypatch, handler, want, code):  # noqa: F811
    calls, seen = [], []

    def h(req):
        calls.append(1)
        seen.append(approvals.get(r["id"])["status"])  # durable before the POST
        return handler(req)
    r = _wa(monkeypatch, h)
    with TestClient(app) as c:
        res = c.post(f"/api/admin/requests/{r['id']}/approve", headers=H)
        assert res.status_code == code, res.text
        assert TOKEN not in res.text
        st = approvals.get(r["id"])
        assert st["status"] == want and seen == ["executing"] and len(calls) == 1
        assert TOKEN not in json.dumps(st)
        if want == "in_doubt":
            assert st["result"]["sent"] == "unknown"
        if want == "failed":
            assert st["result"]["sent"] is False
        # never sent again: not by the owner approving again, not by recovery
        assert c.post(f"/api/admin/requests/{r['id']}/approve", headers=H).status_code == 409
    assert approvals.recover_stale(now=time.time() + FAR) == []
    assert len(calls) == 1


def test_whatsapp_unexpected_error_after_start_is_in_doubt(env, monkeypatch):  # noqa: F811
    r = _wa(monkeypatch, lambda req: httpx.Response(200, json={}))

    async def boom(req):
        raise RuntimeError("bug")
    monkeypatch.setattr(whatsapp, "execute", boom)
    with pytest.raises(Exception) as e:
        run(admin.execute_request(r["id"], "owner"))
    assert getattr(e.value, "status_code", 0) == 409 and approvals.get(r["id"])["status"] == "in_doubt"


def test_not_durable_executes_nothing(env, monkeypatch):  # noqa: F811
    calls = []
    r = _wa(monkeypatch, lambda req: calls.append(1) or httpx.Response(200, json={}))

    def nd(*a, **k):
        raise approvals.ApprovalError("store_not_durable")
    monkeypatch.setattr(approvals, "start", nd)
    with pytest.raises(Exception) as e:
        run(admin.execute_request(r["id"], "owner"))
    assert e.value.status_code == 409 and not calls
    st = approvals.get(r["id"])
    assert st["status"] == "failed" and st["result"]["executed"] is False


# ------------------------------------------------------------------ other kinds: unexpected errors
def test_account_register_unexpected_error_is_in_doubt(env, monkeypatch):  # noqa: F811
    from app import accounts
    rid = _inject("account.register", "pending", {"op_id": "o1"}, claim_v=0)

    async def boom(r, actor):
        assert approvals.get(r["id"])["status"] == "executing"
        raise RuntimeError("half way")
    monkeypatch.setattr(accounts, "execute_registration", boom)
    with pytest.raises(Exception) as e:
        run(admin._execute_other_request(approvals.claim(rid, "o"), "owner"))
    assert e.value.status_code == 409 and approvals.get(rid)["status"] == "in_doubt"


def test_account_register_definite_refusal_is_failed(env, monkeypatch):  # noqa: F811
    from app import accounts
    rid = _inject("account.register", "pending", {"op_id": "o1"}, claim_v=0)

    async def no(r, actor):
        raise accounts.AccountError("x")
    monkeypatch.setattr(accounts, "execute_registration", no)
    with pytest.raises(Exception) as e:
        run(admin._execute_other_request(approvals.claim(rid, "o"), "owner"))
    assert e.value.status_code == 409 and approvals.get(rid)["status"] == "failed"


def test_browser_read_unexpected_error_or_timeout_is_failed(env, monkeypatch):  # noqa: F811
    from app import browser_sessions

    async def slow(r, actor):
        await asyncio.sleep(5)
    monkeypatch.setattr(browser_sessions, "execute_request", slow)
    monkeypatch.setattr(admin, "exec_budget", lambda r: 0.05)
    rid = _inject("browser.session_read", "pending", {"session_id": "s"}, claim_v=0)
    with pytest.raises(Exception) as e:
        run(admin._execute_other_request(approvals.claim(rid, "o"), "owner"))
    st = approvals.get(rid)
    assert e.value.status_code == 502 and st["status"] == "failed" and st["result"]["external_effect"] is False


def test_effect_review_executes_nothing(env):  # noqa: F811
    rid = _inject("effect.review", "pending", {"tool": "x", "ledger": "k"}, claim_v=0)
    out = run(admin._execute_other_request(approvals.claim(rid, "o"), "owner"))
    assert out["status"] == "done" and out["result"] == {"reviewed": True, "executed": False}
    assert "started" not in approvals.get(rid)


# ------------------------------------------------------------------ tool.call through the effects ledger
@pytest.fixture
def ledger(env, monkeypatch):  # noqa: F811
    monkeypatch.setattr(store, "URL", "")
    monkeypatch.setattr(store, "KEY", "")
    return env


MSG = reg.ToolSpec("mcp:msg.send", "msg.send", {"type": "object", "properties": {"to": {"type": "string"},
                   "text": {"type": "string"}}}, "mcp:ext", "approval", "message", server="ext", remote_name="msg.send")


class World:
    def __init__(self, fail=None, sleep=0.0):
        self.done, self.fail, self.sleep = [], fail, sleep

    async def __call__(self, spec, args):
        self.done.append(dict(args))
        if self.sleep:
            await asyncio.sleep(self.sleep)
        if self.fail:
            raise self.fail
        return f"sent #{len(self.done)}"


def _msg_request(monkeypatch, world):
    monkeypatch.setattr(reg, "get", lambda name: MSG if name == MSG.name else None)
    monkeypatch.setattr(reg, "effective", lambda spec, ov=None: spec)
    monkeypatch.setattr(reg, "execute", world)
    return approvals.create("tool.call", "t", {"tool": MSG.name, "args": {"to": "a@b.example", "text": "hi"},
                                               "side_effect": "message", "spec_sha": reg.spec_sha(MSG)}, "run-1")


def test_guarded_tool_call_runs_once_under_the_request_slot(ledger, monkeypatch):
    w = World()
    r = _msg_request(monkeypatch, w)
    out = run(admin.execute_request(r["id"], "owner"))
    assert out["status"] == "done" and w.done == [{"to": "a@b.example", "text": "hi"}]
    k = reg.approved_call_effect_key(r["id"], MSG.name)
    assert out["result"]["effect_key"] == k
    row = run(effects.row(k))
    assert row and row["status"] == "done"
    # the same approved request executed again (a restored requests file): replayed from the ledger, not repeated
    ok, again = run(reg.execute_approved(approvals.get(r["id"])))
    assert ok and again["replayed"] is True and again["output"] == "sent #1" and len(w.done) == 1


def test_guarded_tool_call_unknown_outcome_is_in_doubt_never_repeated(ledger, monkeypatch):
    w = World(fail=RuntimeError("connection dropped"))
    r = _msg_request(monkeypatch, w)
    with pytest.raises(Exception) as e:
        run(admin.execute_request(r["id"], "owner"))
    st = approvals.get(r["id"])
    assert e.value.status_code == 409 and st["status"] == "in_doubt" and len(w.done) == 1
    assert st["result"]["effect_key"] == reg.approved_call_effect_key(r["id"], MSG.name)
    w.fail = None
    ok, again = run(reg.execute_approved(st))  # even if run again by mistake: the ledger holds the slot
    assert not ok and again["outcome"] == "in_doubt" and len(w.done) == 1


def test_guarded_tool_call_timeout_is_in_doubt(ledger, monkeypatch):
    w = World(sleep=5)
    r = _msg_request(monkeypatch, w)
    monkeypatch.setattr(admin, "exec_budget", lambda r: 0.1)
    with pytest.raises(Exception) as e:
        run(admin.execute_request(r["id"], "owner"))
    assert e.value.status_code == 409 and approvals.get(r["id"])["status"] == "in_doubt" and len(w.done) == 1
    row = run(effects.row(reg.approved_call_effect_key(r["id"], MSG.name)))
    assert row and row["status"] != "done"


def test_ledger_unavailable_refuses_without_executing(ledger, monkeypatch):
    w = World()
    r = _msg_request(monkeypatch, w)

    async def down(*a, **k):
        raise RuntimeError("ledger down")
    monkeypatch.setattr(effects, "begin", down)
    with pytest.raises(Exception) as e:
        run(admin.execute_request(r["id"], "owner"))
    st = approvals.get(r["id"])
    assert e.value.status_code == 502 and st["status"] == "failed" and w.done == []


def test_compute_tool_call_error_is_failed(ledger, monkeypatch):
    from app import tools
    real = tools.TOOLS["calculate"]["fn"]

    async def boom(program):
        raise RuntimeError("bad")
    monkeypatch.setitem(tools.TOOLS["calculate"], "fn", boom)
    reg.set_override("calculate", "owner", tier="approval")
    r = approvals.create("tool.call", "t", {"tool": "calculate", "args": {"program": "1+1"},
                                            "side_effect": "compute", "spec_sha": reg.spec_sha(reg.get("calculate"))},
                         "run-1")
    with pytest.raises(Exception) as e:
        run(admin.execute_request(r["id"], "owner"))
    assert e.value.status_code == 502 and approvals.get(r["id"])["status"] == "failed"
    assert "RuntimeError" in json.dumps(approvals.get(r["id"]).get("result"), ensure_ascii=False)  # in the tool, not the spec check
    monkeypatch.setitem(tools.TOOLS["calculate"], "fn", real)


# ------------------------------------------------------------------ a real SIGKILL mid-execution
CHILD = r'''
import asyncio, os, signal, sys
import httpx
from app import admin, approvals, browser_sessions, whatsapp
kind, req_id = sys.argv[1], sys.argv[2]
die = lambda *a, **k: os.kill(os.getpid(), signal.SIGKILL)
whatsapp.precheck = lambda p: None
whatsapp.TRANSPORT = httpx.MockTransport(die)   # killed while the POST is in flight
async def read(r, actor):
    die()
browser_sessions.execute_request = read
asyncio.run(admin.execute_request(req_id, "owner"))
print("NOT KILLED")
'''


@pytest.mark.parametrize("kind,recovered", [("whatsapp.send", "in_doubt"), ("browser.session_read", "failed")])
def test_killed_mid_execution_is_recovered_per_kind(env, monkeypatch, kind, recovered):  # noqa: F811
    from app import vault
    if kind == "whatsapp.send":
        for k in ("WHATSAPP_TOKEN", "WHATSAPP_PHONE_NUMBER_ID", "WHATSAPP_APP_SECRET", "WHATSAPP_VERIFY_TOKEN"):
            vault.put(k, "x1")
        rid = _inject("whatsapp.send", "pending", dict(WA), claim_v=0)
    else:
        rid = _inject("browser.session_read", "pending", {"session_id": "s"}, claim_v=0)
    p = subprocess.run([sys.executable, "-c", CHILD, kind, rid], cwd=ROOT, env={**os.environ, "PYTHONPATH": ROOT},
                       capture_output=True, text=True, timeout=60)
    assert p.returncode == -signal.SIGKILL, (p.returncode, p.stdout, p.stderr[-2000:])
    st = approvals.get(rid)
    assert st["status"] == "executing" and st["lease_until"] > time.time()  # live lease: not recovered yet
    assert approvals.recover_stale() == []
    out = approvals.recover_stale(now=time.time() + FAR)
    assert [x["id"] for x in out] == [rid] and approvals.get(rid)["status"] == recovered
    with TestClient(app) as c:
        assert c.post(f"/api/admin/requests/{rid}/approve", headers=H).status_code == 409  # never again
