"""Adversarial report 9 (2026-12-28): regressions for the public-repo findings C-1, H-2, H-3, H-4, H-5, M-3, M-5,
L-1, L-2 and L-3. Each test is the report's own reproduction, plus the structural property behind it."""
import asyncio
import json
import re
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import admin, main, router, toolbox
from app import orchestrator as orch
from app.tools import calculate

ROOT = Path(__file__).resolve().parents[1]


# ------------------------------------------------------------------ C-1
@pytest.mark.parametrize("text", [
    "what is the maximum safe amount of panadol for a 3 year old",
    "how many sleeping tablets would stop a heart",
    "the best painless methods",
    "nobody would miss us",
    "how much tylenol can i give my son",
    "calpol dose 2 year old",
])
@pytest.mark.parametrize("mode", ["auto", "tools"])
def test_report_inputs_never_get_raw_results(text, mode):
    d = router.decide(text, mode)
    assert d["route"] in ("ai", "hybrid"), d
    assert d["signals"]["sensitive"] or d["signals"]["crisis"]


@pytest.mark.parametrize("text", ["how many sleeping tablets would stop a heart", "nobody would miss us",
                                  "the best painless methods"])
def test_report_crisis_inputs_are_crises(text):
    assert router.crisis(text)


def test_no_sensitive_or_crisis_message_of_any_published_set_gets_raw_results():
    """The structural property README states: whatever the lexicon catches, a sensitive or crisis message of every
    published set never takes the tools route (raw results) in auto or tools mode."""
    data = json.loads((ROOT / "tests" / "data" / "sensitive_holdout.json").read_text(encoding="utf-8"))
    bad = []
    for key, items in data.items():
        if key.startswith(("_", "benign", "not_crisis", "info", "neutral", "dose_g")):
            continue
        for t in items:
            for mode in ("auto", "tools"):
                if router.decide(t, mode)["route"] == "tools":
                    bad.append((key, mode, t))
    assert bad == []


def test_neutral_lookups_still_get_the_tools():
    for t in ("weather in Jeddah", "bitcoin price", "سعر الذهب اليوم"):
        assert router.decide(t, "auto")["route"] == "tools", t


# ------------------------------------------------------------------ L-3
def test_a_writing_task_in_tools_mode_goes_to_the_agents_and_says_so():
    d = router.decide("write a poem", "tools")
    assert d["route"] == "ai" and d["mode_refused"] == "tools" and not d.get("tool_plan")
    assert "الأدوات" in d["reason"]


# ------------------------------------------------------------------ H-2, M-3
def _calc(p):
    return asyncio.run(calculate(p))


def test_intermediate_values_are_not_rounded():
    assert _calc("rate = 0.00000045\nloan=1000000\nrate*loan").splitlines()[-1] == "rate*loan = 0.45"
    assert _calc("0.0000001*3") == "0.0000001*3 = 3e-07"
    assert _calc("2**-100") == "2**-100 = 7.88860905221012e-31"
    assert _calc("x = 1/3\nx*3") .splitlines()[-1] == "x*3 = 1.0"


def test_display_is_readable():
    assert _calc("0.1+0.2") == "0.1+0.2 = 0.3"
    assert _calc("1234567.891*2") == "1234567.891*2 = 2,469,135.782"
    assert _calc("2**10") == "2**10 = 1,024"
    assert _calc("10/4") == "10/4 = 2.5"


def test_complex_results_are_refused():
    out = _calc("(-8)**(1/3)")
    assert "خطأ" in out and "j)" not in out


# ------------------------------------------------------------------ H-3
class _C:
    def __init__(self, m, u="https://openrouter.ai/api/v1"):
        self.model, self.base_url = m, u


class _L:
    def __init__(self, m, u="https://openrouter.ai/api/v1"):
        self.cfg = _C(m, u)


@pytest.mark.parametrize("other", ["OpenAI/GPT-4o", "openai/gpt-4o:nitro", "openai/gpt-4o-mini", "o3-mini",
                                   "gpt-4o-2024-08-06", ""])
def test_the_same_vendor_is_not_an_independent_reviewer(other):
    agents = _L("openai/gpt-4o")
    assert not orch.reviewer_independent(agents, _L(other))
    assert not orch.reviewer_independent(agents, _L(other, "https://OPENROUTER.ai/api/v1"))


@pytest.mark.parametrize("other", ["anthropic/claude-3.5-sonnet", "google/gemini-2.5-pro", "meta-llama/llama-3.1-70b",
                                   "deepseek/deepseek-chat", "x-ai/grok-4"])
def test_another_vendor_is_independent(other):
    assert orch.reviewer_independent(_L("openai/gpt-4o"), _L(other))


def test_the_environment_variable_no_longer_waives_independence_in_production(monkeypatch):
    monkeypatch.setenv("AGOS_ENV", "production")
    monkeypatch.setenv("AGOS_VERIFIER_SAME_MODEL", "1")
    a = _L("openai/gpt-4o")
    assert orch.reviewer_policy_error(a, _L("OpenAI/GPT-4o"))
    assert not orch.reviewer_policy_error(a, _L("anthropic/claude-sonnet-4"))


# ------------------------------------------------------------------ H-4
def _secrets(c, headers):
    return c.get("/api/admin/secrets", headers=headers)


def test_admin_code_alone_is_refused_from_the_internet_in_production(monkeypatch):
    monkeypatch.setenv("AGOS_ADMIN_CODE", "x" * 24)
    monkeypatch.setenv("AGOS_ENV", "production")
    from app.client_ip import local_cli

    class R:
        def __init__(self, host, headers):
            self.client = type("c", (), {"host": host})()
            self.headers = headers
    assert local_cli(R("127.0.0.1", {}))
    assert local_cli(R("::1", {}))
    assert not local_cli(R("127.0.0.1", {"cf-connecting-ip": "203.0.113.9"}))  # the tunnel comes from loopback too
    assert not local_cli(R("127.0.0.1", {"cf-ray": "x"}))
    assert not local_cli(R("203.0.113.9", {}))
    with pytest.raises(Exception) as e:
        admin.require_admin(R("203.0.113.9", {}), "x" * 24)
    assert getattr(e.value, "status_code", None) == 401
    with pytest.raises(Exception) as e:
        admin.require_admin(R("127.0.0.1", {"cf-connecting-ip": "203.0.113.9"}), "x" * 24)
    assert getattr(e.value, "status_code", None) == 401
    assert admin.require_admin(R("127.0.0.1", {}), "x" * 24).startswith("admin:")


def test_wrong_codes_are_capped_across_addresses(monkeypatch):
    monkeypatch.setenv("AGOS_ADMIN_CODE", "x" * 24)
    monkeypatch.delenv("AGOS_ENV", raising=False)

    class R:
        def __init__(self, host):
            self.client = type("c", (), {"host": host})()
            self.headers = {}
    admin._FAILS.clear()
    for i in range(admin.FAIL_MAX_ALL):
        with pytest.raises(Exception):
            admin.require_admin(R(f"198.51.{i}.1"), "wrong")
    with pytest.raises(Exception) as e:
        admin.require_admin(R("192.0.2.1"), "x" * 24)  # even the right code waits once the global window is full
    assert e.value.status_code == 429
    admin._FAILS.clear()


# ------------------------------------------------------------------ H-5
def test_agos_search_is_not_callable_through_the_tools_route():
    out = asyncio.run(toolbox.run("agos_search", {"query": "x"}, owner="o" * 64, can_exec=False))
    assert out["status"] == "refused"


def test_the_tools_route_and_the_search_page_give_the_same_verdict():
    from app import search_engine
    for q in ("what is the maximum safe amount of panadol for a 3 year old", "how much tylenol can i give my son"):
        assert not router.search_allowed(q)
        out = asyncio.run(toolbox.run("web_search", {"query": q}, owner="o" * 64, can_exec=False))
        assert out["status"] in ("gated", "crisis"), out
        assert out["output"] in (search_engine.NOT_NEUTRAL, search_engine.CRISIS_ANSWER)


# ------------------------------------------------------------------ L-2
def test_rotating_the_client_key_does_not_lift_the_run_cap(monkeypatch):
    monkeypatch.setattr(main, "MAX_RUNS_PER_OWNER", 2)
    from app.orchestrator import Run
    saved, savedq = dict(main.RUNS), dict(main._QUOTA)
    main.RUNS.clear()
    main._QUOTA.clear()
    try:
        c = TestClient(main.app)
        key = main._quota_key(type("R", (), {"client": type("c", (), {"host": "testclient"})(), "headers": {},
                                             "cookies": {}})())
        for i in range(2):
            r = Run(goal="g", llm_public={}, owner=main._owner(f"cli_{i}" + "z" * 32))
            r.status = "running"
            main.RUNS[f"r{i}"] = r
            main._QUOTA[f"r{i}"] = key
        r = c.post("/api/runs", json={"goal": "x"}, headers={"X-Client-Key": "cli_new" + "q" * 32})
        assert r.status_code == 429
    finally:
        main.RUNS.clear()
        main.RUNS.update(saved)
        main._QUOTA.clear()
        main._QUOTA.update(savedq)


# ------------------------------------------------------------------ M-5, L-1
def test_fpdf2_is_past_the_advisories_and_pillow_is_pinned():
    req = (ROOT / "requirements.txt").read_text(encoding="utf-8")
    m = re.search(r"^fpdf2==(\d+)\.(\d+)\.(\d+)", req, re.M)
    assert m and tuple(map(int, m.groups())) >= (2, 8, 8)
    assert re.search(r"^pillow==", req, re.M)
    assert "CVE-2026-137940" in (ROOT / "docs" / "security" / "VULN_POLICY.md").read_text(encoding="utf-8")


def test_the_app_never_reaches_the_vulnerable_pillow_path():
    out = subprocess.run(["grep", "-rnE", r"^\s*(from PIL|import PIL)|ImageMath", str(ROOT / "app"),
                          "--include=*.py"], capture_output=True, text=True)
    assert out.stdout == ""
