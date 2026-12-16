"""F3: every approved AGOS Request that acts outside the requests file runs through ONE gateway: the tool registry
(run_owner_action) → the tool contract (schema, limits, usage line, timeout) → the effects ledger (an intent row
keyed by the request id before a guarded effect) → the approval's durable state machine. There is no direct path.

browser.session_read, account.register, tool.promote and whatsapp.send each have an owner-action builtin
(approvals.GATEWAY_TOOLS); their executors refuse unless the registry admitted that builtin (approvals.require_gateway).
Covered: direct calls rejected; approval; denial; lease expiry; duplicate approval; a restored / re-approved request
is replayed, never repeated; a timeout after the effect is in_doubt and never repeated; a forbidden builtin or a
changed payload executes nothing. Offline and deterministic (httpx.MockTransport, SQLite ledger in tmp)."""
import asyncio
import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app import accounts, admin, approvals, browser_sessions, effects, store, tool_contract, tool_registry as reg
from app import tools, toolsmith, whatsapp
from app.main import app
from tests.test_approvals import H, env  # noqa: F401  (env is the shared fixture)
from tests.test_approvals_recovery_all_kinds import FAR, TOKEN, _inject, _wa

run = asyncio.run
GATED = ("browser.session_read", "account.register", "tool.promote", "whatsapp.send")


@pytest.fixture
def gw(env, monkeypatch):  # noqa: F811
    monkeypatch.setattr(store, "URL", "")  # the SQLite effects ledger in the test's data directory
    monkeypatch.setattr(store, "KEY", "")
    tool_contract.reset_counts()
    yield env
    tool_contract.reset_counts()


def _restore_pending(rid: str) -> None:
    """A requests file restored from an older copy: the request is pending again (the ledger is not restored)."""
    with approvals._LOCKED():
        d = approvals._load()
        r = next(x for x in d["requests"] if x["id"] == rid)
        r.update(status="pending", result=None, decided=None, decided_by="")
        r.pop("started", None)
        approvals._save(d)


def _sender(calls: list, delay: float = 0.0):
    if not delay:
        def h(req):
            calls.append(json.loads(req.content))
            return httpx.Response(200, json={"messages": [{"id": f"wamid.{len(calls)}"}]})
        return h

    async def slow(req):  # Meta received it (recorded), then no answer within the contract's timeout
        calls.append(json.loads(req.content))
        await asyncio.sleep(delay)
        return httpx.Response(200, json={"messages": [{"id": f"wamid.{len(calls)}"}]})
    return slow


# ------------------------------------------------------------------ one gateway, no direct path
def test_every_executing_kind_has_exactly_one_gateway():
    executing = set(approvals.KINDS) - set(approvals.REVIEW_ONLY)
    assert set(approvals.GATEWAY_TOOLS) == executing - {"mail.send", "tool.call"}  # those two: own gateway paths
    b = reg.builtins()
    for kind, tool in approvals.GATEWAY_TOOLS.items():
        spec = b[tool]
        assert tool in reg.OWNER_ACTION_TOOLS and spec.native_approval and spec.tier == "approval"
        assert not spec.roles  # no agent can call it
        assert tool in tool_contract.BUILTIN and not tool_contract.contract_of(spec).idempotent  # never retried
    assert {k for k, t in approvals.GATEWAY_TOOLS.items() if b[t].side_effect in effects.GUARDED} == {
        "account.register", "tool.promote", "whatsapp.send"}  # ledgered; the session read is read-only


@pytest.mark.parametrize("call", [
    lambda: whatsapp.execute({"id": "req_aaaaaa", "payload": {"to": "1", "type": "text"}}),
    lambda: accounts.execute_registration({"id": "req_aaaaaa", "payload": {"op_id": "x"}}, "owner"),
    lambda: browser_sessions.execute_request({"id": "req_aaaaaa", "payload": {"session_id": "s", "url": "u"}}, "o"),
])
def test_direct_async_executor_calls_are_rejected(gw, call):
    with pytest.raises(approvals.ApprovalError, match="not_through_gateway"):
        run(call())


def test_direct_promote_is_rejected(gw):
    with pytest.raises(approvals.ApprovalError, match="not_through_gateway"):
        toolsmith.promote({"id": "req_aaaaaa", "payload": {"op_id": "x", "sha256": "0" * 64}}, "owner")


def test_direct_whatsapp_sends_nothing(gw, monkeypatch):
    calls = []
    r = _wa(monkeypatch, _sender(calls))
    with pytest.raises(approvals.ApprovalError):
        run(whatsapp.execute(r))
    assert calls == []


def test_builtins_are_refused_outside_the_registry(gw, monkeypatch):
    calls = []
    r = _wa(monkeypatch, _sender(calls))
    args = {"request_id": r["id"], "payload_sha": approvals.args_sha(r["payload"])}
    for tool in approvals.GATEWAY_TOOLS.values():
        assert run(tools.call_builtin(tool, args)).startswith(tool_contract.ERROR_MARK)  # no gateway admission
        assert run(reg.execute(reg.get(tool), args)).startswith(tool_contract.ERROR_MARK)  # no contract run
        assert run(reg.run_owner_action(reg.get(tool), args)).startswith(tool_contract.ERROR_MARK)  # not app/admin.py
        out = run(reg.call(tool, args, allowed=set(reg.all_tools())))  # even "allowed": no role path executes it
        assert not out.startswith("{")
    # the builtin itself, called directly: the request is not executing → nothing
    assert run(admin.approved_request_effect("whatsapp.send", args)).startswith("خطأ")
    assert calls == [] and approvals.get(r["id"])["status"] == "pending"


# ------------------------------------------------------------------ approval / denial / expiry / duplicate
def test_approved_whatsapp_runs_once_through_contract_and_ledger(gw, monkeypatch):
    calls = []
    r = _wa(monkeypatch, _sender(calls))
    with TestClient(app) as c:
        res = c.post(f"/api/admin/requests/{r['id']}/approve", headers=H)
        assert res.status_code == 200, res.text
        dup = c.post(f"/api/admin/requests/{r['id']}/approve", headers=H)  # duplicate approval
        assert dup.status_code == 409
    st = approvals.get(r["id"])
    k = admin.gateway_effect_key(r["id"], "whatsapp.send")
    assert st["status"] == "done" and st["result"]["id"] == "wamid.1" and st["result"]["effect_key"] == k
    assert len(calls) == 1 and TOKEN not in json.dumps(st)
    row = run(effects.row(k))
    assert row and row["status"] == "done" and row["tool"] == "approved_whatsapp_send"
    lines = tool_contract.usage(tool="approved_whatsapp_send")
    assert [x["status"] for x in lines] == ["ok"]  # one contract run, one usage line


def test_denied_request_executes_nothing(gw, monkeypatch):
    calls = []
    r = _wa(monkeypatch, _sender(calls))
    with TestClient(app) as c:
        assert c.post(f"/api/admin/requests/{r['id']}/reject", headers=H, json={"reason": "no"}).status_code == 200
        assert c.post(f"/api/admin/requests/{r['id']}/approve", headers=H).status_code == 409
    assert calls == [] and approvals.get(r["id"])["status"] == "rejected"
    assert run(effects.row(admin.gateway_effect_key(r["id"], "whatsapp.send"))) is None


def test_expired_approval_executes_nothing(gw, monkeypatch):
    calls = []
    r = _wa(monkeypatch, _sender(calls))
    approvals.claim(r["id"], "owner")  # approved, then the lease runs out before it started
    out = approvals.recover_stale(now=time.time() + FAR)
    assert [x["id"] for x in out] == [r["id"]] and approvals.get(r["id"])["status"] == "failed"
    with pytest.raises(Exception) as e:
        run(admin.execute_request(r["id"], "owner"))
    assert e.value.status_code == 409 and calls == []


def test_concurrent_duplicate_approvals_send_once(gw, monkeypatch):
    calls = []
    r = _wa(monkeypatch, _sender(calls))

    async def both():
        return await asyncio.gather(admin.execute_request(r["id"], "a"), admin.execute_request(r["id"], "b"),
                                    return_exceptions=True)
    res = run(both())
    assert sum(1 for x in res if isinstance(x, dict) and x.get("status") == "done") == 1
    assert sum(1 for x in res if getattr(x, "status_code", 0) == 409) == 1 and len(calls) == 1


# ------------------------------------------------------------------ resume / retry never repeats the effect
def test_restored_request_is_replayed_from_the_ledger_not_resent(gw, monkeypatch):
    calls = []
    r = _wa(monkeypatch, _sender(calls))
    first = run(admin.execute_request(r["id"], "owner"))
    _restore_pending(r["id"])
    again = run(admin.execute_request(r["id"], "owner"))
    assert len(calls) == 1  # never sent twice
    assert again["status"] == "done" and again["result"]["replayed"] is True
    assert again["result"]["id"] == first["result"]["id"] == "wamid.1"


def test_timeout_after_the_effect_is_in_doubt_and_never_repeated(gw, monkeypatch):
    calls = []
    name = "approved_whatsapp_send"
    schema, c = tool_contract.BUILTIN[name]
    import dataclasses
    monkeypatch.setitem(tool_contract.BUILTIN, name, (schema, dataclasses.replace(c, timeout_s=0.3)))
    r = _wa(monkeypatch, _sender(calls, delay=2.0))  # sent, then no answer in time
    with pytest.raises(Exception) as e:
        run(admin.execute_request(r["id"], "owner"))
    st = approvals.get(r["id"])
    k = admin.gateway_effect_key(r["id"], "whatsapp.send")
    assert e.value.status_code == 409 and st["status"] == "in_doubt" and st["result"]["effect_key"] == k
    assert len(calls) == 1
    row = run(effects.row(k))
    assert row and row["status"] not in ("done", "failed")  # unknown: the owner decides
    _restore_pending(r["id"])  # restored and approved again, or a retry: held by the ledger
    with pytest.raises(Exception) as e2:
        run(admin.execute_request(r["id"], "owner"))
    assert e2.value.status_code == 409 and approvals.get(r["id"])["status"] == "in_doubt" and len(calls) == 1


def test_definite_refusal_is_failed_and_recorded(gw, monkeypatch):
    r = _wa(monkeypatch, lambda req: httpx.Response(400, json={"error": {"message": "bad", "code": 100}}))
    with pytest.raises(Exception) as e:
        run(admin.execute_request(r["id"], "owner"))
    st = approvals.get(r["id"])
    assert e.value.status_code == 502 and st["status"] == "failed" and st["result"]["sent"] is False
    row = run(effects.row(admin.gateway_effect_key(r["id"], "whatsapp.send")))
    assert row and row["status"] == "failed"


def test_forbidden_gateway_builtin_executes_nothing(gw, monkeypatch):
    calls = []
    r = _wa(monkeypatch, _sender(calls))
    real = reg.effective
    monkeypatch.setattr(reg, "effective", lambda s, ov=None: (
        reg.ToolSpec(**{**s.__dict__, "tier": "forbidden"}) if s.name == "approved_whatsapp_send" else real(s, ov)))
    with pytest.raises(Exception) as e:
        run(admin.execute_request(r["id"], "owner"))
    assert e.value.status_code == 409 and calls == [] and approvals.get(r["id"])["status"] == "failed"


def test_payload_changed_after_approval_executes_nothing(gw, monkeypatch):
    calls = []
    r = _wa(monkeypatch, _sender(calls))
    approvals.claim(r["id"], "owner")
    claimed = approvals.start(r["id"])
    with approvals._LOCKED():
        d = approvals._load()
        next(x for x in d["requests"] if x["id"] == r["id"])["payload"]["text"] = "changed"
        approvals._save(d)
    with pytest.raises(Exception) as e:
        run(admin._gateway_run(claimed, "owner"))
    assert e.value.status_code == 409 and calls == []


def test_ledger_unavailable_refuses_without_executing(gw, monkeypatch):
    calls = []
    r = _wa(monkeypatch, _sender(calls))

    async def down(*a, **k):
        raise RuntimeError("ledger down")
    monkeypatch.setattr(effects, "begin", down)
    with pytest.raises(Exception) as e:
        run(admin.execute_request(r["id"], "owner"))
    st = approvals.get(r["id"])
    assert e.value.status_code == 503 and st["status"] == "failed" and calls == []


# ------------------------------------------------------------------ the other kinds go through the same gateway
def _counting(kind, result):
    seen = []

    def body():
        approvals.require_gateway(kind)  # proves the executor ran inside its gateway builtin
        assert reg.get(approvals.GATEWAY_TOOLS[kind]) and tool_contract.GATEWAY.get() == approvals.GATEWAY_TOOLS[kind]
        seen.append(1)
        return dict(result)
    return seen, body


def test_tool_promote_runs_once_and_is_replayed(gw, monkeypatch):
    seen, body = _counting("tool.promote", {"tool": "gen:x", "sha256": "a" * 64})
    monkeypatch.setattr(toolsmith, "promote", lambda r, actor: body())
    rid = _inject("tool.promote", "pending", {"op_id": "o1", "sha256": "a" * 64}, claim_v=0)
    out = run(admin.execute_request(rid, "owner"))
    assert out["status"] == "done" and out["result"]["tool"] == "gen:x" and seen == [1]
    _restore_pending(rid)
    again = run(admin.execute_request(rid, "owner"))
    assert again["result"]["replayed"] is True and seen == [1]


def test_account_register_runs_once_and_is_replayed(gw, monkeypatch):
    seen, body = _counting("account.register", {"handoff": "op_h"})

    async def reg_(r, actor):
        return body()
    monkeypatch.setattr(accounts, "execute_registration", reg_)
    rid = _inject("account.register", "pending", {"op_id": "o1"}, claim_v=0)
    assert run(admin.execute_request(rid, "owner"))["result"]["handoff"] == "op_h" and seen == [1]
    _restore_pending(rid)
    assert run(admin.execute_request(rid, "owner"))["result"]["replayed"] is True and seen == [1]


def test_session_read_runs_through_the_gateway(gw, monkeypatch):
    seen, body = _counting("browser.session_read", {"title": "t", "chars": 1})

    async def read(r, actor):
        return body()
    monkeypatch.setattr(browser_sessions, "execute_request", read)
    rid = _inject("browser.session_read", "pending", {"session_id": "s", "url": "https://a.example/"}, claim_v=0)
    out = run(admin.execute_request(rid, "owner"))
    assert out["status"] == "done" and out["result"]["title"] == "t" and seen == [1]
    assert [x["status"] for x in tool_contract.usage(tool="approved_session_read")] == ["ok"]


def test_admin_has_no_direct_executor_call_outside_the_gateway():
    """Static: in app/admin.py the four executors are referenced only inside _GATEWAY_EXEC's functions, and
    _run_kind dispatches only to execute_approved and _gateway_run."""
    import ast
    import inspect
    src = inspect.getsource(admin)
    tree = ast.parse(src)
    allowed = {"_exec_session_read", "_exec_account_register", "_exec_tool_promote", "_exec_whatsapp_send"}
    bad = []
    for fn in ast.walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and fn.name not in allowed:
            for n in ast.walk(fn):
                if isinstance(n, ast.Attribute) and ast.unparse(n) in (
                        "browser_sessions.execute_request", "accounts.execute_registration", "toolsmith.promote",
                        "whatsapp.execute"):
                    bad.append(f"{fn.name}:{n.lineno}")
    assert not bad, bad
