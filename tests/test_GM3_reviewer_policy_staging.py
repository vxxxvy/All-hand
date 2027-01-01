"""AUDIT_24 G-M3: reviewer_policy_error held in production only (app/orchestrator.py:768-779), so a staging
measurement could be the agents' model reviewing its own work. It now holds in staging too, and
scripts/reviewer_policy_check.py checks it on the staging-eval configuration before the `real` job runs a case.

Reproduction (before this change, on main b746684a):
    AGOS_ENV=staging python -c "from app import orchestrator as o; from app.llm import LLM, LLMConfig; \\
        a = LLM(LLMConfig('byok', 'https://openrouter.ai/api/v1', 'openai/gpt-4o')); print(repr(o.reviewer_policy_error(a, a)))"
printed '' (the run starts, reviewed by itself)."""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path

import pytest

from app import orchestrator as orch
from app.bootstrap import production, staging
from app.llm import LLM, LLMConfig

ROOT = Path(__file__).resolve().parents[1]
GPT = LLM(LLMConfig("byok", "https://openrouter.ai/api/v1", "openai/gpt-4o"))
MINI = LLM(LLMConfig("platform", "https://openrouter.ai/api/v1", "openai/gpt-4o-mini"))
CLAUDE = LLM(LLMConfig("platform", "https://api.anthropic.com/v1", "claude-sonnet-4"))


@pytest.mark.parametrize("env", ["staging", "STAGING", "stage", "staging-eval", "staging_eval", " staging "])
def test_staging_names(monkeypatch, env):
    monkeypatch.setenv("AGOS_ENV", env)
    assert staging() and not production()


@pytest.mark.parametrize("env", ["dev", "test", "production", "prod", "", "stagingx", "prestaging"])
def test_not_staging_names(monkeypatch, env):
    monkeypatch.setenv("AGOS_ENV", env)
    assert not staging()


@pytest.mark.parametrize("env", ["staging", "staging-eval"])
def test_staging_refuses_a_reviewer_that_is_not_independent(monkeypatch, env):
    monkeypatch.setenv("AGOS_ENV", env)
    monkeypatch.delenv("AGOS_VERIFIER_SAME_MODEL", raising=False)
    for rev in (GPT, MINI):  # the agents' own model, then the same vendor's smaller model
        why = orch.reviewer_policy_error(GPT, rev)
        assert why.startswith("لا يبدأ العمل في بيئة staging دون مدقق مستقل"), why
    monkeypatch.setenv("AGOS_VERIFIER_SAME_MODEL", "1")
    assert orch.reviewer_policy_error(GPT, GPT)  # the old waiver does not work in staging either
    assert orch.reviewer_policy_error(GPT, CLAUDE) == ""


def test_production_is_unchanged_and_dev_still_allows_a_same_model_review(monkeypatch):
    monkeypatch.delenv("AGOS_VERIFIER_SAME_MODEL", raising=False)
    monkeypatch.setenv("AGOS_ENV", "production")
    assert orch.reviewer_policy_error(GPT, GPT).startswith("لا يبدأ العمل في الإنتاج دون مدقق مستقل")
    assert orch.reviewer_policy_error(GPT, CLAUDE) == ""
    for env in ("dev", "test"):
        monkeypatch.setenv("AGOS_ENV", env)
        assert orch.reviewer_policy_error(GPT, GPT) == ""


def test_a_staging_run_reviewed_by_its_own_model_fails_before_any_model_call(monkeypatch, tmp_path):
    from tests.test_core import FakeLLM, T, plan_of

    class Cfg(FakeLLM):
        cfg = GPT.cfg
    monkeypatch.setenv("AGOS_ENV", "staging")
    monkeypatch.delenv("AGOS_VERIFIER_BASE_URL", raising=False)
    monkeypatch.delenv("AGOS_VERIFIER_MODEL", raising=False)
    llm = Cfg(plan_of(T("a")))
    run = orch.Run(goal="اكتب خطة قصيرة لمتجر", llm_public={"provider": "byok"}, max_agents=3)
    asyncio.run(orch.Orchestrator(run, llm).execute())
    assert run.status == "failed" and llm.calls == [], (run.status, llm.calls)
    assert "staging" in run.result and "مدقق مستقل" in run.result


def _check(env: dict) -> subprocess.CompletedProcess:
    base = {k: v for k, v in os.environ.items() if not k.startswith(("AGOS_EVAL_", "AGOS_VERIFIER_"))}
    base.pop("AGOS_ENV", None)
    return subprocess.run([sys.executable, str(ROOT / "scripts" / "reviewer_policy_check.py")],
                          env={**base, **env}, capture_output=True, text=True, timeout=60)


EVAL = {"AGOS_ENV": "staging", "AGOS_EVAL_MODEL": "openai/gpt-4o",
        "AGOS_EVAL_VERIFIER_BASE_URL": "https://api.anthropic.com/v1", "AGOS_EVAL_VERIFIER_MODEL": "claude-sonnet-4"}


def test_preflight_accepts_an_independent_pair():
    r = _check(EVAL)
    assert r.returncode == 0, r.stderr
    assert "independent (agents `openai/gpt-4o` vendor openai, reviewer `claude-sonnet-4` vendor anthropic)" in r.stdout


@pytest.mark.parametrize("vbase,vmodel", [("https://openrouter.ai/api/v1", "openai/gpt-4o-mini"),
                                          ("https://openrouter.ai/api/v1", "openai/gpt-4o"),
                                          ("https://openrouter.ai/api/v1", "openrouter/auto"),
                                          ("https://api.example.com/v1", "m2")])
def test_preflight_refuses_a_reviewer_that_is_not_independent(vbase, vmodel):
    r = _check({**EVAL, "AGOS_EVAL_VERIFIER_BASE_URL": vbase, "AGOS_EVAL_VERIFIER_MODEL": vmodel})
    assert r.returncode == 1 and "refused" in r.stderr, (r.stdout, r.stderr)


def test_preflight_proves_nothing_outside_staging_or_without_its_variables():
    for env in ("dev", "production", ""):
        assert _check({**EVAL, "AGOS_ENV": env}).returncode == 2, env
    for k in ("AGOS_EVAL_MODEL", "AGOS_EVAL_VERIFIER_BASE_URL", "AGOS_EVAL_VERIFIER_MODEL"):
        assert _check({k2: v for k2, v in EVAL.items() if k2 != k}).returncode == 2, k
    assert _check({**EVAL, "AGOS_EVAL_VERIFIER_BASE_URL": "http://api.anthropic.com/v1"}).returncode == 1


def test_preflight_reads_no_key():
    src = (ROOT / "scripts" / "reviewer_policy_check.py").read_text(encoding="utf-8")
    assert "API_KEY\"" not in src and "AGOS_VERIFIER_KEY\"" not in src and "httpx" not in src


@pytest.mark.parametrize("model,name,is_staging", [("real", "staging-eval", True), ("scripted", "eval-selftest", False)])
def test_the_harness_runs_the_real_model_under_a_staging_name_and_the_self_test_outside_it(tmp_path, model, name,
                                                                                           is_staging):
    code = (f"import sys, os; sys.path.insert(0, {str(ROOT)!r}); sys.path.insert(0, {str(ROOT / 'scripts')!r}); "
            f"import staging_eval as se; from pathlib import Path; se.isolate(Path({str(tmp_path)!r}), {model!r}); "
            "from app.bootstrap import staging, production; print(os.environ['AGOS_ENV'], staging(), production())")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert r.stdout.split() == [name, str(is_staging), "False"], (r.stdout, r.stderr)
