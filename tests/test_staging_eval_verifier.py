"""Directive 10, D1: a real-model staging evaluation is reviewed by a verifier of another vendor, configured in its
own variables (AGOS_EVAL_VERIFIER_*), or it does not run. A missing, plain-http, same-vendor or router verifier is a
refusal (exit 3) before any case, never a report whose reviews are the agents' model reading its own work."""
import asyncio
import importlib.util
import os
import stat as _stat
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("staging_eval_v", ROOT / "scripts" / "staging_eval.py")
se = importlib.util.module_from_spec(spec)
spec.loader.exec_module(se)

HOST = (lambda: "stage-1")
BASE = {"AGOS_ENV": "staging", "AGOS_EVAL_STAGING": "1", "AGOS_EVAL_MODEL": "openai/gpt-4o",
        "AGOS_EVAL_API_KEY": "k" * 20, "AGOS_EVAL_VERIFIER_BASE_URL": "https://api.anthropic.com/v1",
        "AGOS_EVAL_VERIFIER_MODEL": "claude-sonnet-4", "AGOS_EVAL_VERIFIER_API_KEY": "v" * 20}


def _root_marker(p):
    mode = (_stat.S_IFREG | 0o644) if p == se.MARKER_PATH else (_stat.S_IFDIR | 0o755)
    return SimpleNamespace(st_mode=mode, st_uid=0)


def _guard(env):
    se.guard("real", Path("/tmp/agos-eval"), env, exists=lambda p: False, read=lambda p: "agos-staging stage-1",
             hostname=HOST, lstat=_root_marker)


def test_a_complete_configuration_passes_the_guard():
    _guard(BASE)


@pytest.mark.parametrize("key", ["AGOS_EVAL_VERIFIER_BASE_URL", "AGOS_EVAL_VERIFIER_MODEL",
                                 "AGOS_EVAL_VERIFIER_API_KEY"])
@pytest.mark.parametrize("value", [None, "", "   "])
def test_a_missing_verifier_variable_is_refused(key, value):
    env = {k: v for k, v in BASE.items() if k != key}
    if value is not None:
        env[key] = value
    with pytest.raises(se.Refused, match=key):
        _guard(env)


def test_a_plain_http_verifier_is_refused():
    with pytest.raises(se.Refused, match="must be https"):
        _guard({**BASE, "AGOS_EVAL_VERIFIER_BASE_URL": "http://api.anthropic.com/v1"})


@pytest.mark.parametrize("key", se.DIRECT_VERIFIER)
def test_the_app_verifier_variables_set_directly_are_refused(key):
    with pytest.raises(se.Refused, match="AGOS_EVAL_VERIFIER_\\* only"):
        _guard({**BASE, key: ""})


def test_scripted_needs_no_verifier():
    se.guard("scripted", Path("/tmp/agos-eval"), {}, exists=lambda p: False)


def test_the_verifier_key_is_a_secret_scrubbed_from_reports():
    assert "AGOS_EVAL_VERIFIER_API_KEY" in se.SECRET_ENV
    assert se.scrub({"x": "has " + "v" * 20}, ["v" * 20]) == {"x": "has [REDACTED]"}


@pytest.fixture
def env(monkeypatch, tmp_path):
    for k in list(os.environ):
        if k.startswith("AGOS_VERIFIER_") or k.startswith("AGOS_EVAL_"):
            monkeypatch.delenv(k)
    from app import orchestrator
    monkeypatch.setattr(orchestrator, "_VERIFIER", [])

    def apply(extra):
        for k, v in {**BASE, **extra}.items():
            if k != "AGOS_ENV":
                monkeypatch.setenv(k, v)
        for k in se.STRIP:  # isolate() pops these; keep the test process's AGOS_ENV and paths intact
            if k.startswith("AGOS_VERIFIER_"):
                monkeypatch.delenv(k, raising=False)
        for src, dst in se.VERIFIER_ENV.items():
            if os.environ.get(src, "").strip():
                monkeypatch.setenv(dst, os.environ[src].strip())
    return apply


def test_isolate_maps_the_evaluation_verifier_onto_the_app_variables(monkeypatch, tmp_path):
    for k, v in {**BASE, "AGOS_VERIFIER_MODEL": "stale", "AGOS_EVAL_VERIFIER_VENDOR": "anthropic"}.items():
        monkeypatch.setenv(k, v)
    for k in ("AGOS_VAULT_PATH", "AGOS_EFFECTS_PATH", "AGOS_ENV", "AGOS_BYOK_KEK"):
        monkeypatch.setenv(k, os.environ.get(k, ""))
    se.isolate(tmp_path, "real")
    assert os.environ["AGOS_VERIFIER_BASE_URL"] == BASE["AGOS_EVAL_VERIFIER_BASE_URL"]
    assert os.environ["AGOS_VERIFIER_MODEL"] == "claude-sonnet-4"
    assert os.environ["AGOS_VERIFIER_KEY"] == "v" * 20 and os.environ["AGOS_VERIFIER_VENDOR"] == "anthropic"


def test_isolate_of_a_scripted_run_leaves_no_verifier(monkeypatch, tmp_path):
    for k, v in {**BASE, "AGOS_VERIFIER_MODEL": "stale", "AGOS_VERIFIER_BASE_URL": "https://x.invalid"}.items():
        monkeypatch.setenv(k, v)
    for k in ("AGOS_VAULT_PATH", "AGOS_EFFECTS_PATH", "AGOS_ENV", "AGOS_BYOK_KEK"):
        monkeypatch.setenv(k, os.environ.get(k, ""))
    se.isolate(tmp_path, "scripted")
    assert not any(k.startswith("AGOS_VERIFIER_") for k in os.environ)


def test_an_independent_verifier_is_recorded(env):
    env({})
    r = asyncio.run(se.reviewer("real", lambda role: se.real_model()))
    assert r["independent"] is True and r["config"]["model"] == "claude-sonnet-4"
    assert "api_key" not in r["config"] and "v" * 20 not in str(r)


@pytest.mark.parametrize("base,model", [
    ("https://api.openai.com/v1", "gpt-4o-mini"),           # same vendor, another model
    ("https://openrouter.ai/api/v1", "openai/gpt-4o"),      # the agents' own model behind the same gateway
    ("https://openrouter.ai/api/v1", "openrouter/auto"),    # a router may pick the agents' model
])
def test_a_verifier_that_is_not_independent_is_refused_before_any_case(env, base, model):
    env({"AGOS_EVAL_VERIFIER_BASE_URL": base, "AGOS_EVAL_VERIFIER_MODEL": model})
    with pytest.raises(se.Refused, match="not independent"):
        asyncio.run(se.reviewer("real", lambda role: se.real_model()))


def test_no_verifier_is_refused(env):
    env({"AGOS_EVAL_VERIFIER_BASE_URL": "", "AGOS_EVAL_VERIFIER_MODEL": ""})
    with pytest.raises(se.Refused, match="no verifier configured"):
        asyncio.run(se.reviewer("real", lambda role: se.real_model()))


def test_a_scripted_run_claims_no_independent_review():
    r = asyncio.run(se.reviewer("scripted", lambda role: None))
    assert r["independent"] is False and r["config"] is None
