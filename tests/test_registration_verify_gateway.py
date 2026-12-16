"""F3: the verification read of an owner-reported registration (app/accounts.py verify_registration) uses the
registration's captured browser session only through the unified path: app/admin.py run_registration_verify →
tool_registry.run_owner_action → tool_contract.run (classification `read`, owner tier/policy, schema, per-run limit,
usage line) → builtin registration_verify_read → browser_sessions.use, which itself refuses outside its gateway
builtins. Direct calls of any piece read nothing. Offline (signed mock worker)."""
import ast
import pathlib

import pytest

from app import accounts, admin, browser_sessions as bs, operations, tool_contract, tool_registry as reg, tools
from ops_env import run
from test_operational_registration import ID, ME, _policy, _to_owner_reported, env  # noqa: F401  (fixture)

ROOT = pathlib.Path(__file__).resolve().parents[1]
TOOL = "registration_verify_read"


def _reported(env):  # noqa: F811
    _, w, notes, c = env
    _policy(c)
    accounts.request_registration("shop.example", ID)
    op, _ = _to_owner_reported(c, notes)
    return op, w, notes


def _me_renders(w):
    return [r for r in w.renders if r["url"].startswith(ME)]


# ------------------------------------------------------------------ classification and policy
def test_the_verify_read_is_a_classified_owner_only_builtin():
    spec = reg.get(TOOL)
    assert spec is not None and spec.source == "builtin" and spec.side_effect == "read"
    assert spec.tier == "approval" and spec.native_approval and not spec.roles  # no agent role has it
    assert TOOL in reg.OWNER_ACTION_TOOLS and reg.RISK_OVERRIDE[TOOL] == "high"
    c = tool_contract.contract_of(spec)
    assert c.idempotent is False and c.limits.max_calls_per_run == 3  # one session use per attempt, never retried
    assert set(bs.SESSION_USE_TOOLS) == {"approved_session_read", TOOL}


# ------------------------------------------------------------------ no direct path reads with the session
def test_browser_session_use_refuses_outside_its_gateway(env):  # noqa: F811
    op, w, _ = _reported(env)
    sid = op["data"]["session_id"]
    n = len(w.renders)
    res = run(bs.use(sid, ME, run_id=op["run_id"], actor="test"))
    assert not res.ok and res.failure == "session_not_through_gateway" and not res.text
    assert len(w.renders) == n  # the worker was never asked
    assert any(a["action"] == "refused" and a.get("reason") == "not_through_gateway" and a["session_id"] == sid
               for a in bs.audit(50))  # the refusal is audited


def test_the_builtin_and_its_entries_refuse_outside_the_registry(env):  # noqa: F811
    op, w, _ = _reported(env)
    args = {"op_id": op["id"], "actor": "test"}
    n = len(w.renders)
    assert run(accounts.registration_verify_effect(args)).startswith(tool_contract.ERROR_MARK)  # no admission
    assert run(tools.call_builtin(TOOL, args)).startswith(tool_contract.ERROR_MARK)  # no gateway admission
    assert run(reg.execute(reg.get(TOOL), args)).startswith(tool_contract.ERROR_MARK)  # no contract run
    assert run(reg.run_owner_action(reg.get(TOOL), args)).startswith(tool_contract.ERROR_MARK)  # not app/admin.py
    out = run(reg.call(TOOL, args, allowed=set(reg.all_tools())))  # even "allowed": no role path executes it
    assert not out.startswith("{") and out.startswith("خطأ")
    ok, res = run(reg.execute_approved({"id": "req_abcdef12", "decided_by": "owner", "payload": {
        "tool": TOOL, "args": args, "args_sha": __import__("app.approvals").approvals.args_sha(args)}}))
    assert ok is False and "لم يُنفَّذ شيء" in res["error"]  # never as an approved tool.call either
    assert len(w.renders) == n and operations.get(op["id"])["status"] == "owner_reported"
    assert int(operations.get(op["id"])["data"].get("verify_attempts") or 0) == 0


# ------------------------------------------------------------------ the unified path, with receipts
def test_owner_verify_goes_through_registry_contract_and_leaves_receipts(env):  # noqa: F811
    op, w, notes = _reported(env)
    c = env[3]
    w.answer = "exists"
    tool_contract.reset_counts()
    r = c.post(f"/api/accounts-signup/registrations/{op['id']}/verify", headers={"x-admin-code": admin_code()})
    assert r.status_code == 200, r.text
    assert operations.get(op["id"])["status"] == "active" and len(_me_renders(w)) == 1
    assert [u["status"] for u in tool_contract.usage(tool=TOOL)] == ["ok"]  # the contract's usage line
    ev = [a for a in reg.audit_log(50) if a["event"] == "registration_verify"]
    assert ev and ev[-1]["tool"] == TOOL and ev[-1]["detail"] == "ok"
    recs = [x for x in operations.get(op["id"])["receipts"] if x.get("kind") == "registration.verify"]
    assert recs and recs[-1]["ok"] is True and operations.verify(op["id"])[0] is True  # the operation's receipt
    uses = [a for a in bs.audit(50) if a["action"] == "used"]
    assert uses and ":verif" in uses[-1]["actor"]


def test_sweep_verification_also_goes_through_the_gateway(env):  # noqa: F811
    op, w, _ = _reported(env)
    w.answer = "exists"
    out = run(operations.sweep_all())
    assert out["errors"] == [] and out["verified"] == 1 and operations.get(op["id"])["status"] == "active"
    assert [u["status"] for u in tool_contract.usage(tool=TOOL)][-1:] == ["ok"]


def test_owner_forbidding_the_verify_read_reads_nothing_and_uses_no_attempt(env, monkeypatch):  # noqa: F811
    op, w, notes = _reported(env)
    w.answer = "exists"
    real = reg.effective
    monkeypatch.setattr(reg, "effective", lambda s, ov=None: (
        reg.ToolSpec(**{**s.__dict__, "tier": "forbidden"}) if s.name == TOOL else real(s, ov)))
    n = len(_me_renders(w))
    for _ in range(accounts.VERIFY_MAX_ATTEMPTS + 1):
        run(accounts.verify_registration(op["id"]))
    got = operations.get(op["id"])
    assert got["status"] == "owner_reported" and got["data"]["verify_last"] == "gateway_refused"
    assert int(got["data"].get("verify_attempts") or 0) == 0 and len(_me_renders(w)) == n
    assert not any("اكتمل تسجيل" in x["text"] for x in notes)
    assert [a for a in reg.audit_log(50) if a["event"] == "registration_verify"][-1]["detail"] == "forbidden"


def test_a_failed_render_through_the_gateway_is_a_failed_attempt_not_active(env, monkeypatch):  # noqa: F811
    op, w, notes = _reported(env)
    w.answer = "absent"
    run(accounts.verify_registration(op["id"]))
    got = operations.get(op["id"])
    assert got["status"] == "owner_reported" and got["data"]["verify_last"] == "no_account_id"
    assert int(got["data"]["verify_attempts"]) == 1
    assert [u["status"] for u in tool_contract.usage(tool=TOOL)][-1:] == ["ok"]  # the receipt says ok=False


# ------------------------------------------------------------------ static: no other caller
def _calls(attr: str):
    out = []
    for p in sorted((ROOT / "app").rglob("*.py")):
        rel = p.relative_to(ROOT).as_posix()
        tree = ast.parse(p.read_text(encoding="utf-8"))
        for fn in ast.walk(tree):
            if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for n in ast.walk(fn):
                    if isinstance(n, ast.Call):
                        f = n.func
                        name = f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else ""
                        if name == attr:
                            out.append((rel, fn.name))
    return sorted(set(out))


def test_the_session_is_used_only_by_its_gateway_builtins():
    """Every call of browser_sessions.use in app/ sits in a gateway executor; the render is reached only from use;
    the verification gateway is entered only from verify_registration."""
    uses = [x for x in _calls("use") if x[0] != "app/browser_sessions.py" or x[1] in ("execute_request",)]
    assert uses == [("app/accounts.py", "registration_verify_effect"), ("app/browser_sessions.py", "execute_request")]
    assert _calls("_render_with_session") == [("app/browser_sessions.py", "use")]
    assert _calls("run_registration_verify") == [("app/accounts.py", "verify_registration")]
    assert _calls("registration_verify_effect") == [("app/tools.py", "_registration_verify_read")]


def admin_code() -> str:
    from ops_env import H
    return H["x-admin-code"]


@pytest.fixture(autouse=True)
def _counts():
    tool_contract.reset_counts()
    yield
    tool_contract.reset_counts()
