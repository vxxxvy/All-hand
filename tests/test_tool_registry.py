"""Tool registry: tiers (auto / owner approval / forbidden), owner overrides and their limits, the approval round-trip
(the exact stored arguments run once), and the audit log."""
import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from app import admin, agents, approvals, tool_registry as reg, tools
from app.main import app

CODE = "test-admin-code-0123456789"
H = {"x-admin-code": CODE}


def run(c):
    return asyncio.run(c)


@pytest.fixture
def env(tmp_path, monkeypatch):
    (tmp_path / "v").mkdir()
    monkeypatch.setenv("AGOS_VAULT_PATH", str(tmp_path / "v" / "vault.json"))
    monkeypatch.delenv("AGOS_REQUESTS_PATH", raising=False)
    monkeypatch.delenv("AGOS_TOOLS_DIR", raising=False)
    monkeypatch.setenv("AGOS_BYOK_KEK", "k" * 48)
    monkeypatch.setenv("AGOS_ADMIN_CODE", CODE)
    admin._FAILS.clear()
    reg._AUDIT_MEM.clear()
    approvals.RUN_ID.set("")
    return tmp_path


@pytest.fixture
def counted(monkeypatch):
    """calculate, counting its real executions and recording the exact program it got."""
    seen = []
    real = tools.TOOLS["calculate"]["fn"]

    async def fn(program):
        seen.append(program)
        return await real(program)
    monkeypatch.setitem(tools.TOOLS, "calculate", {**tools.TOOLS["calculate"], "fn": fn})
    return seen


def test_every_builtin_is_registered_with_a_policy():
    b = reg.builtins()
    assert set(b) == set(tools.TOOLS) == set(reg.BUILTIN_POLICY)
    for name, spec in b.items():
        assert spec.source == "builtin" and spec.tier in reg.TIERS and spec.side_effect in reg.SIDE_EFFECTS
        assert spec.schema["type"] == "object" and spec.arg in spec.schema["properties"]
        assert spec.roles == frozenset(r.id for r in agents.ROLES.values() if name in r.tools)
    assert b["request_email"].side_effect == "message" and b["request_email"].tier == "approval"
    assert b["read_with_session"].tier == "approval" and b["read_with_session"].native_approval
    assert all(s.tier == "auto" for n, s in b.items() if n not in reg.NATIVE_APPROVAL)  # no behaviour change


def test_auto_runs_directly_and_role_gate_holds(env, counted):
    assert "= 3" in run(tools.call_tool("calculate", {"program": "1+2"}, {"calculate"}))
    assert counted == ["1+2"]
    out = run(tools.call_tool("calculate", {"program": "1+2"}, {"web_search"}))
    assert out.startswith("خطأ") and "غير متاحة" in out and counted == ["1+2"]


@pytest.mark.parametrize("name", ["Calculate", "calculate ", "mcp:x.calculate", "../calculate", "", None, "TOOLS"])
def test_unknown_names_are_refused_even_if_allowed(env, counted, name):
    out = run(tools.call_tool(name, {"program": "1"}, {name, "calculate"}))
    assert out.startswith("خطأ") and counted == []


def test_forbidden_is_refused_audited_and_hidden(env, counted):
    reg.set_override("calculate", "owner", tier="forbidden")
    approvals.RUN_ID.set("run-f")
    out = run(tools.call_tool("calculate", {"program": "2*2"}, {"calculate"}))
    assert "محظورة" in out and counted == []
    e = reg.audit_log()[0]
    assert e["event"] == "refused_forbidden" and e["tool"] == "calculate" and e["run_id"] == "run-f"
    assert "args_sha" in e and "2*2" not in json.dumps(e)  # the audit never stores argument values
    analyst = agents.ROLES["analyst"]
    assert "calculate" not in agents.role_tools(analyst, True)
    assert "- calculate:" not in agents.system_prompt(analyst, True)
    # the file is next to the vault, mode 600; no database involved
    assert oct((env / "v" / "tool_policy.json").stat().st_mode)[-3:] == "600"


def test_forbidden_cannot_be_bypassed_through_the_research_manager(env, monkeypatch):
    from app.research import manager
    reg.set_override("fetch_url", "owner", tier="forbidden")
    opened = []

    class Fake:
        tools = tools

        async def open_url(self, *a, **k):
            opened.append(a)
            return {"url": "https://x"}
    out, via = run(manager.ResearchManager.agent_tool(Fake(), "fetch_url", {"url": "https://example.com"}, {"fetch_url"}, None))
    assert "محظورة" in out and via is None and opened == []


def test_forbidden_cannot_be_bypassed_by_an_approved_request(env, counted):
    reg.set_override("calculate", "owner", tier="approval")
    out = run(tools.call_tool("calculate", {"program": "7*6"}, {"calculate"}))
    assert "pending owner approval" in out
    reg.set_override("calculate", "owner", tier="forbidden")
    rid = approvals.listing("pending")[0]["id"]
    with TestClient(app) as c:
        r = c.post(f"/api/admin/requests/{rid}/approve", headers=H)
    assert r.status_code == 409 and counted == []
    # and even past the route check, execute_approved refuses
    claimed = approvals.claim(rid, "owner")
    ok, res = run(reg.execute_approved(claimed))
    assert not ok and counted == []


def test_hand_edited_policy_cannot_make_money_or_message_auto(env):
    (env / "v" / "tool_policy.json").write_text(json.dumps({"overrides": {"request_email": {"tier": "auto"}}}))
    assert reg.tier_of("request_email") == "approval"
    with pytest.raises(reg.ToolPolicyError, match="auto_blocked"):
        reg.set_override("request_email", "owner", tier="auto")
    # tightening is always allowed
    assert reg.set_override("request_email", "owner", tier="forbidden")["tier"] == "forbidden"
    out = run(tools.call_tool("request_email", {"spec": {"to": "a@b.co", "subject": "s", "body": "b"}}, {"request_email"}))
    assert "محظورة" in out and approvals.listing() == []


def test_override_rules(env):
    with pytest.raises(reg.ToolPolicyError, match="unknown_tool"):
        reg.set_override("nope", "owner", tier="auto")
    with pytest.raises(reg.ToolPolicyError, match="bad_tier"):
        reg.set_override("calculate", "owner", tier="sometimes")
    with pytest.raises(reg.ToolPolicyError, match="builtin_side_effect_fixed"):
        reg.set_override("request_email", "owner", side_effect="read")
    with pytest.raises(reg.ToolPolicyError, match="builtin_roles_subset"):
        reg.set_override("run_shell", "owner", roles=["researcher"])
    with pytest.raises(reg.ToolPolicyError, match="bad_roles"):
        reg.set_override("calculate", "owner", roles=["root"])
    # a builtin can be taken from a role
    reg.set_override("calculate", "owner", roles=["writer"])
    assert "calculate" not in agents.role_tools(agents.ROLES["analyst"], True)
    assert "calculate" in agents.role_tools(agents.ROLES["writer"], True)
    # forbidden -> approval -> auto for a compute tool is fine; reset returns to the default
    reg.set_override("calculate", "owner", tier="forbidden")
    reg.set_override("calculate", "owner", tier="auto")
    assert reg.tier_of("calculate") == "auto"
    assert reg.reset_override("calculate", "owner") and reg.tier_of("calculate") == "auto"
    assert "calculate" in agents.role_tools(agents.ROLES["analyst"], True)
    events = [e["event"] for e in reg.audit_log()]
    assert events.count("override_set") == 3 and "override_reset" in events


def test_approval_round_trip_runs_exact_args_once(env, counted):
    reg.set_override("calculate", "owner", tier="approval")
    approvals.RUN_ID.set("run-a")
    out = run(tools.call_tool("calculate", {"program": "units = 12\nunits * 3"}, {"calculate"}))
    assert "pending owner approval" in out and "بانتظار موافقة المالك" in out and counted == []
    again = run(tools.call_tool("calculate", {"program": "units = 12\nunits * 3"}, {"calculate"}))
    pend = approvals.listing("pending")
    assert len(pend) == 1 and pend[0]["id"] in again  # the same call twice is one request
    r = pend[0]
    assert r["kind"] == "tool.call" and r["run_id"] == "run-a"
    assert r["payload"]["args"] == {"program": "units = 12\nunits * 3"} and r["payload"]["args_sha"]
    with TestClient(app) as c:
        assert c.post(f"/api/admin/requests/{r['id']}/approve").status_code in (401, 503)  # owner only
        res = c.post(f"/api/admin/requests/{r['id']}/approve", headers=H)
        assert res.status_code == 200, res.text
        assert res.json()["request"]["status"] == "done" and "36" in res.json()["request"]["result"]["output"]
        assert c.post(f"/api/admin/requests/{r['id']}/approve", headers=H).status_code == 409
    assert counted == ["units = 12\nunits * 3"]  # exactly once, exactly the stored program
    ev = [e["event"] for e in reg.audit_log(limit=500)]  # enough headroom for the full tool inventory
    assert "approval_requested" in ev and "approval_executed" in ev


def test_tampered_or_rejected_requests_never_run(env, counted):
    reg.set_override("calculate", "owner", tier="approval")
    run(tools.call_tool("calculate", {"program": "1+1"}, {"calculate"}))
    run(tools.call_tool("calculate", {"program": "2+2"}, {"calculate"}))
    a, b = sorted(approvals.listing("pending"), key=lambda r: r["payload"]["args"]["program"])
    d = json.loads(open(approvals.path()).read())
    for x in d["requests"]:
        if x["id"] == a["id"]:
            x["payload"]["args"]["program"] = "999*999"  # edited behind the owner's back
    open(approvals.path(), "w").write(json.dumps(d))
    with TestClient(app) as c:
        assert c.post(f"/api/admin/requests/{a['id']}/approve", headers=H).status_code == 502
        assert c.post(f"/api/admin/requests/{b['id']}/reject", headers=H, json={"reason": "no"}).status_code == 200
        assert c.post(f"/api/admin/requests/{b['id']}/approve", headers=H).status_code == 409
    assert counted == []
    assert {r["id"]: r["status"] for r in approvals.listing()} == {a["id"]: "failed", b["id"]: "rejected"}


def test_approval_tier_without_request_center_runs_nothing(tmp_path, monkeypatch, counted):
    monkeypatch.setenv("AGOS_VAULT_PATH", str(tmp_path / "missing" / "vault.json"))
    monkeypatch.setattr(reg, "effective", lambda spec, ov=None: reg.replace(spec, tier="approval"))
    out = run(tools.call_tool("calculate", {"program": "1+1"}, {"calculate"}))
    assert out.startswith("خطأ") and counted == []


def test_mail_requests_still_work(env):
    out = run(tools.call_tool("request_email", {"spec": {"to": "c@example.org", "subject": "s", "body": "b"}},
                              {"request_email"}))
    assert "بانتظار موافقة المالك" in out
    assert approvals.listing("pending")[0]["kind"] == "mail.send"


def test_admin_tools_api(env):
    with TestClient(app) as c:
        assert c.get("/api/admin/tools").status_code in (401, 503)
        d = c.get("/api/admin/tools", headers=H).json()
        by = {t["name"]: t for t in d["tools"]}
        assert by["request_email"]["allowed_tiers"] == ["approval", "forbidden"]
        assert by["calculate"]["allowed_tiers"] == ["auto", "approval", "forbidden"]
        assert c.put("/api/admin/tools/request_email/policy", headers=H, json={"tier": "auto"}).status_code == 400
        r = c.put("/api/admin/tools/run_python/policy", headers=H, json={"tier": "approval"})
        assert r.status_code == 200 and r.json()["tool"]["tier"] == "approval"
        assert c.put("/api/admin/tools/nope/policy", headers=H, json={"tier": "auto"}).status_code == 404
        assert c.delete("/api/admin/tools/run_python/policy", headers=H).json()["tool"]["tier"] == "auto"
        audit = c.get("/api/admin/tools/audit", headers=H).json()["audit"]
        assert audit[0]["event"] == "override_reset"
