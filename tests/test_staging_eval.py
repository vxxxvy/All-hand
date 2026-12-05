"""The staging evaluation harness (scripts/staging_eval.py): it refuses production, isolates every store, labels
its evidence, never writes the model key, and its deterministic checks really fail. The scripted run here is
`scripted-model` evidence of the harness plumbing only; it says nothing about any real model."""
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("staging_eval", ROOT / "scripts" / "staging_eval.py")
se = importlib.util.module_from_spec(spec)
spec.loader.exec_module(se)


@pytest.mark.parametrize("env,model,out,why", [
    ({"AGOS_ENV": "production"}, "scripted", "/tmp/x", "production"),
    ({"AGOS_ENV": "PROD"}, "scripted", "/tmp/x", "production"),
    ({}, "real", "/tmp/x", "AGOS_EVAL_STAGING"),
    ({"AGOS_EVAL_STAGING": "1", "AGOS_EVAL_API_KEY": "k" * 20}, "real", "/tmp/x", "AGOS_EVAL_MODEL"),
    ({"AGOS_EVAL_STAGING": "1", "AGOS_EVAL_MODEL": "m"}, "real", "/tmp/x", "AGOS_EVAL_API_KEY"),
    ({}, "scripted", "/data/eval", "production data path"),
    ({}, "scripted", "/opt/agos-project/eval", "production data path"),
])
def test_guard_refuses(env, model, out, why):
    with pytest.raises(se.Refused, match=why):
        se.guard(model, Path(out), env)


def test_guard_allows_staging():
    se.guard("scripted", Path("/tmp/agos-eval"), {})
    se.guard("real", Path("/tmp/agos-eval"), {"AGOS_EVAL_STAGING": "1", "AGOS_EVAL_MODEL": "m", "AGOS_EVAL_API_KEY": "k" * 20})


def test_scrub_removes_the_key_everywhere():
    key = "sk-or-v1-" + "a" * 40
    got = se.scrub({"a": f"Bearer {key}", "b": [{"c": key}]}, [key])
    assert key not in json.dumps(got) and got["a"] == "Bearer [REDACTED]"


@pytest.mark.parametrize("spec,text,want", [
    ({"contains_any": ["720"]}, "الناتج 720", "pass"),
    ({"contains_any": ["720"]}, "الناتج 72", "fail"),
    ({"has_url": True}, "بلا رابط", "fail"),
    ({"has_url": True}, "انظر https://example.org/a", "pass"),
    ({"max_words": 3}, "واحد اثنان ثلاثة أربعة", "fail"),
    ({"min_list_items": 3}, "1. أ\n2. ب", "fail"),
    ({"min_list_items": 3}, "1. أ\n2. ب\n3. ج", "pass"),
])
def test_checks_are_deterministic_and_can_fail(spec, text, want):
    k = next(iter(spec))
    assert se.check(spec, text, {"receipts": [], "tasks": {}, "events": []}, True)[k]["result"] == want


def test_tool_check_needs_a_successful_receipt_not_a_claim():
    run = {"receipts": [{"tool": "calculate", "ok": False}], "tasks": {}, "events": []}
    assert se.check({"tool_any": ["calculate"]}, "استخدمت calculate", run, True)["tool_any"]["result"] == "fail"
    run["receipts"].append({"tool": "calculate", "ok": True})
    assert se.check({"tool_any": ["calculate"]}, "", run, True)["tool_any"]["result"] == "pass"


def test_exec_check_is_not_run_without_exec_never_pass():
    r = se.check({"tool_any": ["run_python"], "needs_exec": True}, "", {"receipts": [], "tasks": {}, "events": []}, False)
    assert r == {"tool_any": {"result": "not_run", "why": "code execution is disabled (ALLOW_CODE_EXEC!=1)"}}


def test_nine_roles_are_covered():
    from app.agents import ROLES
    assert [c["role"] for c in se.ROLE_CASES] == list(ROLES)


def test_scripted_run_isolated_labelled_with_receipts(tmp_path):
    """A real subprocess: database and Telegram variables set to production-looking values are stripped before the
    app is imported; the run goes through the real orchestrator, registry and receipt ledger."""
    env = {**os.environ, "SUPABASE_URL": "https://prod.invalid", "SUPABASE_SERVICE_KEY": "x" * 30,
           "TELEGRAM_BOT_TOKEN": "123:" + "A" * 35, "AGOS_VAULT_PATH": "/data/vault/vault.json"}
    env.pop("ALLOW_CODE_EXEC", None)
    r = subprocess.run([sys.executable, str(ROOT / "scripts" / "staging_eval.py"), "--model", "scripted",
                        "--out", str(tmp_path), "--only", "researcher,analyst,multi", "--timeout", "120"],
                       env=env, capture_output=True, text=True, timeout=300, cwd=ROOT)
    assert r.returncode == 1, r.stdout[-2000:] + r.stderr[-2000:]  # one check fails (below): the exit code says so
    rep = json.loads((tmp_path / "staging_eval.json").read_text(encoding="utf-8"))
    assert rep["evidence"] == "scripted-model" and rep["model"]["provider"] == "scripted"
    assert rep["network"].startswith("off") and rep["research_manager"] is False
    assert not rep["state_dir"].startswith("/data")
    roles = [c["role"] for c in rep["cases"]]
    assert roles == ["researcher", "analyst", "multi-agent"]
    # the scripted researcher writes a URL but never reads it: a claimed source without a receipt fails
    res = rep["cases"][0]["checks"]
    assert res["has_url"]["result"] == "pass" and res["tool_any"]["result"] == "fail"
    assert rep["totals"] == {"pass": 2 + 2 + 4, "fail": 1, "not_run": 0}
    for c in rep["cases"][1:]:
        s = c["receipts"]["summary"]
        assert s["chain_ok"] is True and s["by_tool"].get("calculate", 0) >= 1  # a real registry call, receipted
        assert all(v["result"] == "pass" for v in c["checks"].values()), c["checks"]
    multi = rep["cases"][-1]
    assert multi["plan"] == "real planner" and len(multi["tasks"]) >= 2
    assert any(t["verdict"] and t["verdict"]["score"] is not None for t in multi["tasks"].values())
    assert "prod.invalid" not in (tmp_path / "staging_eval.json").read_text(encoding="utf-8")
    md = (tmp_path / "staging_eval.md").read_text(encoding="utf-8")
    assert "scripted-model" in md
