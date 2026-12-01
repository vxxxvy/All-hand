"""Tool contracts (app/tool_contract.py): every tool has a complete contract, and every call goes through it:
input validation, size and per-run limits, timeout, retry (idempotent tools, transient failures only), deterministic
output verification and a durable usage log that holds hashes, never values."""
import asyncio
import dataclasses
import json
import os

import pytest
from fastapi.testclient import TestClient

from app import admin, approvals, tool_contract as tc, tool_registry as reg, tools
from app.main import app

CODE = "test-admin-code-0123456789"
H = {"x-admin-code": CODE}
ALL = set(tools.TOOLS)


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
    return tmp_path / "v"


def fake(monkeypatch, name, *results, delay=0.0):
    """Replace one builtin's function; it returns `results` in order and records what it received."""
    seen = []

    async def fn(v):
        seen.append(v)
        if delay:
            await asyncio.sleep(delay)
        r = results[min(len(seen), len(results)) - 1]
        if isinstance(r, Exception):
            raise r
        return r
    monkeypatch.setitem(tools.TOOLS, name, {**tools.TOOLS[name], "fn": fn})
    return seen


def contract(monkeypatch, name, **kw):
    schema, c = tc.BUILTIN[name]
    for k in ("retry", "limits"):
        if k in kw and isinstance(kw[k], dict):
            kw[k] = dataclasses.replace(getattr(c, k), **kw[k])
    monkeypatch.setitem(tc.BUILTIN, name, (schema, dataclasses.replace(c, **kw)))


def last(n=1):
    return tc.usage(n)


# ------------------------------------------------------------------ completeness (rule 5)
def test_every_tool_has_a_complete_contract(env):
    m = tc.manifest()
    assert set(m["tools"]) >= ALL and m["count"] == len(m["tools"]) and len(m["sha256"]) == 64
    assert set(tc.BUILTIN) == ALL  # a new builtin without a contract fails here
    for name, e in m["tools"].items():
        missing = [k for k in tc.REQUIRED if e.get(k) in (None, "", [], {})]
        assert not missing or (missing == ["roles"] and not reg.get(name).roles), (name, missing)
        assert e["version"] != "missing" and e["timeout_s"] > 0
        assert e["limits"]["max_calls_per_run"] >= 1 and e["limits"]["max_input_bytes"] > 0
        assert e["retry"]["attempts"] == 1 or e["idempotent"], name  # only idempotent tools are retried
        assert "kind" in e["auth"] and not any(c.isdigit() and len(str(v)) > 30 for v in e["auth"].values()
                                                for c in str(v))  # names, never values
        assert e["side_effect"] not in ("money", "message") or e["tier"] != "auto"


def test_contract_timeouts_are_above_the_tools_own_limits():
    c = {n: v[1] for n, v in tc.BUILTIN.items()}
    assert c["ask_owner"].timeout_s > 20 * 60  # the tool waits up to 20 minutes for the owner
    assert c["run_python"].timeout_s > 20 and c["run_shell"].timeout_s > 60


# ------------------------------------------------------------------ input
def test_every_accepted_input_form_still_works(env, monkeypatch):
    seen = fake(monkeypatch, "web_search", "نتائج")
    for args in ({"query": "قهوة"}, "قهوة", {"q": "قهوة"}):
        assert run(tools.call_tool("web_search", args, ALL)) == "نتائج"
    assert seen == ["قهوة", "قهوة", "قهوة"]
    w = fake(monkeypatch, "write_file", "كُتب a.txt (1 B).")
    for args in ({"path": "a.txt", "content": "x"}, {"spec": {"path": "a.txt", "content": "x"}},
                 json.dumps({"path": "a.txt", "content": "x"})):
        assert run(tools.call_tool("write_file", args, ALL)).startswith("كُتب")
    assert len(w) == 3


@pytest.mark.parametrize("name,args,why", [
    ("web_search", {"query": ""}, "فارغ"),
    ("web_search", {"query": "x" * 501}, "أطول"),
    ("fetch_url", {"url": "file:///etc/passwd"}, "الصيغة"),
    ("write_file", {"content": "x"}, "path: مطلوب"),
    ("write_file", {"path": "a", "content": 5}, "النوع"),
    ("request_email", {"spec": {"to": "a@b.c", "subject": "s"}}, "body: مطلوب"),
    ("ask_owner", {"spec": {"question": "q", "secret_name": "bad name"}}, "الصيغة"),
    ("web_search", {"query": ["a"]}, "النوع"),
])
def test_invalid_input_runs_nothing_and_says_why(env, monkeypatch, name, args, why):
    seen = fake(monkeypatch, name, "لا يجب أن يصل")
    out = run(tools.call_tool(name, args, ALL))
    assert out.startswith("خطأ") and why in out and "لم يُنفَّذ شيء" in out
    assert seen == []
    [u] = last()
    assert u["status"] == "invalid_input" and u["tool"] == name and u["attempts"] == 0


def test_input_over_the_size_limit_is_refused(env, monkeypatch):
    seen = fake(monkeypatch, "calculate", "1")
    out = run(tools.call_tool("calculate", {"program": "1+" * 30_000 + "1"}, ALL))
    assert out.startswith("خطأ") and "أكبر من حدها" in out and seen == []


def test_per_run_limit(env, monkeypatch):
    contract(monkeypatch, "calculate", limits={"max_calls_per_run": 2})
    fake(monkeypatch, "calculate", "2")
    approvals.RUN_ID.set("run-limit")
    outs = [run(tools.call_tool("calculate", {"program": "1+1"}, ALL)) for _ in range(3)]
    approvals.RUN_ID.set("run-other")
    assert run(tools.call_tool("calculate", {"program": "1+1"}, ALL)) == "2"  # counted per run
    approvals.RUN_ID.set("")
    assert outs[:2] == ["2", "2"] and outs[2].startswith("خطأ") and "حدها في هذه المهمة" in outs[2]
    assert tc.usage(2)[1]["status"] == "limit"


# ------------------------------------------------------------------ timeout and retry
def test_timeout_is_enforced_and_retried_only_for_idempotent_tools(env, monkeypatch):
    contract(monkeypatch, "fetch_url", timeout_s=0.05, retry={"attempts": 2, "backoff_s": 0.0})
    seen = fake(monkeypatch, "fetch_url", "نص", delay=0.5)
    out = run(tools.call_tool("fetch_url", {"url": "https://example.com"}, ALL))
    assert out.startswith("خطأ") and "انتهت مهلة" in out and len(seen) == 2
    assert last()[0]["status"] == "timeout" and last()[0]["attempts"] == 2
    contract(monkeypatch, "run_python", timeout_s=0.05)
    seen = fake(monkeypatch, "run_python", "x", delay=0.5)
    out = run(tools.call_tool("run_python", {"code": "print(1)"}, ALL))
    assert "انتهت مهلة" in out and len(seen) == 1  # not idempotent: never retried


def test_transient_failure_is_retried_and_the_retry_is_logged(env, monkeypatch):
    seen = fake(monkeypatch, "world_bank", "خطأ: HTTP 503 من الخادم", "[READ:https://api.worldbank.org] السكان 35")
    out = run(tools.call_tool("world_bank", {"query": "SAU SP.POP.TOTL"}, ALL))
    assert "السكان 35" in out and len(seen) == 2
    u = last()[0]
    assert u["status"] == "ok" and u["attempts"] == 2
    assert tc.stats()["world_bank"]["retried"] == 1


def test_permanent_failure_is_not_retried(env, monkeypatch):
    seen = fake(monkeypatch, "world_bank", "خطأ: رمز مؤشر غير معروف")
    assert run(tools.call_tool("world_bank", {"query": "SAU XX"}, ALL)).startswith("خطأ")
    assert len(seen) == 1 and last()[0]["status"] == "error"


def test_a_crashing_tool_is_a_logged_failure_not_a_crash(env, monkeypatch):
    fake(monkeypatch, "calculate", ZeroDivisionError("boom"))
    out = run(tools.call_tool("calculate", {"program": "1/0"}, ALL))
    assert out.startswith("خطأ") and "ZeroDivisionError" in out
    assert last()[0]["facts"]["exception"] == "ZeroDivisionError"


# ------------------------------------------------------------------ output verification
def test_output_is_verified_deterministically(env, monkeypatch):
    fake(monkeypatch, "calculate", "")
    assert "نتيجة فارغة" in run(tools.call_tool("calculate", {"program": "1"}, ALL))
    fake(monkeypatch, "write_file", "تم")  # no write confirmation from the sandbox
    out = run(tools.call_tool("write_file", {"path": "a.txt", "content": "x"}, ALL))
    assert out.startswith("خطأ") and "لم يؤكد" in out
    contract(monkeypatch, "read_file", limits={"max_output_chars": 100})
    fake(monkeypatch, "read_file", "س" * 500)
    out = run(tools.call_tool("read_file", {"path": "a.txt"}, ALL))
    assert out.startswith("س" * 100) and "قُطعت النتيجة عند 100" in out
    assert last()[0]["facts"]["truncated_from"] == 500


# ------------------------------------------------------------------ usage log
def test_usage_log_is_durable_and_holds_no_values(env, monkeypatch):
    secret = "sk-or-v1-" + "a" * 40
    fake(monkeypatch, "calculate", f"خطأ: رفض المفتاح {secret}")
    approvals.RUN_ID.set("run-log")
    run(tools.call_tool("calculate", {"program": f"x = '{secret}'"}, ALL))
    approvals.RUN_ID.set("")
    p = env / "tool_usage.jsonl"
    text = p.read_text(encoding="utf-8")
    assert secret not in text and "aaaaaaaaaaaaaaaaaaaa" not in text
    row = json.loads(text.strip().splitlines()[-1])
    assert row["tool"] == "calculate" and row["run_id"] == "run-log" and row["status"] == "error"
    assert len(row["in_sha"]) == 16 and row["in_bytes"] > 40 and row["ms"] >= 0 and row["version"] == "1"
    assert oct(os.stat(p).st_mode & 0o777) == "0o600"
    tc._MEM.clear()
    assert tc.usage(1)[0]["run_id"] == "run-log"  # read back from the file, not from process memory


def test_refusals_and_pending_approvals_are_logged_too(env, monkeypatch):
    run(tools.call_tool("no_such_tool", {}, ALL))
    run(tools.call_tool("calculate", {"program": "1"}, {"web_search"}))
    reg.set_override("calculate", "owner", tier="forbidden")
    run(tools.call_tool("calculate", {"program": "1"}, ALL))
    reg.set_override("calculate", "owner", tier="approval")
    seen = fake(monkeypatch, "calculate", "1")
    out = run(tools.call_tool("calculate", {"program": "1"}, ALL))
    assert out.startswith("بانتظار موافقة المالك") and seen == []
    st = [(u["tool"], u["status"], u.get("detail")) for u in reversed(tc.usage(4))]
    assert st == [("no_such_tool", "refused", "unknown"), ("calculate", "refused", "role"),
                  ("calculate", "refused", "forbidden"), ("calculate", "pending", None)]
    assert tc.usage(1)[0]["attempts"] == 1  # pending is never retried


def test_owner_approved_execution_goes_through_the_contract(env, monkeypatch):
    reg.set_override("calculate", "owner", tier="approval")
    seen = fake(monkeypatch, "calculate", "")
    run(tools.call_tool("calculate", {"program": "1+1"}, ALL))
    [req] = approvals.listing("pending")
    with TestClient(app) as c:
        r = c.post(f"/api/admin/requests/{req['id']}/approve", headers=H)
    assert r.status_code == 502 and seen == ["1+1"]  # it ran once, and its empty result counts as a failure
    assert tc.usage(1)[0]["status"] == "error"  # the empty result was caught by the verifier, after approval too


# ------------------------------------------------------------------ manifest
def test_manifest_snapshot_records_changes_in_the_audit_log(env):
    first = tc.snapshot()
    assert first["stored"] and {c["change"] for c in first["changes"]} == {"added"}
    assert tc.snapshot()["changes"] == []  # unchanged
    reg.set_override("fetch_url", "owner", tier="approval")
    ch = tc.snapshot()["changes"]
    assert ch == [{"tool": "fetch_url", "change": "changed", "fields": ["tier"]}]
    assert any(a["event"] == "contract_changed" and a["tool"] == "fetch_url" and a["detail"] == "tier"
               for a in reg.audit_log(20))
    stored = json.loads((env / "tool_manifest.json").read_text(encoding="utf-8"))
    assert stored["sha256"] == tc.manifest()["sha256"]


def test_admin_endpoints(env, monkeypatch):
    fake(monkeypatch, "calculate", "2")
    run(tools.call_tool("calculate", {"program": "1+1"}, ALL))
    with TestClient(app) as c:
        assert c.get("/api/admin/tools/manifest").status_code in (401, 403)
        m = c.get("/api/admin/tools/manifest", headers=H).json()
        u = c.get("/api/admin/tools/usage?tool=calculate", headers=H).json()
    assert m["count"] >= len(ALL) and m["tools"]["calculate"]["timeout_s"] == tc.BUILTIN["calculate"][1].timeout_s
    assert u["usage"][0]["tool"] == "calculate" and u["stats"]["calculate"]["calls"] >= 1 and u["durable"] is True


def test_mcp_tools_get_a_contract_without_retries():
    spec = reg.ToolSpec("mcp:srv.t", "d", {"type": "object", "required": ["a"], "properties": {"a": {"type": "string"}}},
                        "mcp:srv", "approval", "read", server="srv", remote_name="t")
    c = tc.contract_of(spec)
    assert c.idempotent is False and c.retry.attempts == 1 and c.timeout_s > 30
    assert tc.validate(tc.input_schema(spec), tc.canonical(spec, {})) == "input.a: مطلوب"
    assert tc.validate(tc.input_schema(spec), tc.canonical(spec, {"a": "x"})) is None
