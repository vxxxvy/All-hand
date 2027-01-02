"""Independent review 2026-12-29 (high): production guarantees hung on AGOS_ENV, whose default was "dev"."""
from __future__ import annotations

import os
import subprocess

import pytest

from app import bootstrap, key_authority
from tests.cpu_clock import cpu_seconds  # D-0156: a time bound is CPU seconds (tests/cpu_clock.py)

ROOT = os.path.join(os.path.dirname(__file__), "..")


@pytest.mark.parametrize("value, prod", [
    (None, True), ("", True), ("  ", True), ("production", True), ("PROD", True),
    ("dev", False), ("staging", False), ("test", False),
])
def test_unset_environment_is_production(monkeypatch, value, prod):
    if value is None:
        monkeypatch.delenv("AGOS_ENV", raising=False)
    else:
        monkeypatch.setenv("AGOS_ENV", value)
    assert bootstrap.production() is prod
    assert bootstrap.env_explicit() is bool((value or "").strip())


def test_unset_environment_refuses_a_same_vendor_reviewer(monkeypatch):
    from app import orchestrator as orch
    from app.llm import LLM, LLMConfig
    monkeypatch.delenv("AGOS_ENV", raising=False)
    a = LLM(LLMConfig(provider="byok", base_url="https://api.openai.com/v1", model="gpt-4o"))
    assert orch.reviewer_policy_error(a, a)  # before: "dev" by default, so a server without AGOS_ENV accepted it


def test_aad_name_can_stay_dev_after_production_is_named(monkeypatch):
    monkeypatch.setenv("AGOS_ENV", "production")
    monkeypatch.delenv("AGOS_KEY_AAD_ENV", raising=False)
    assert key_authority.env_name() == "production"
    monkeypatch.setenv("AGOS_KEY_AAD_ENV", "dev")
    assert key_authority.env_name() == "dev"
    monkeypatch.delenv("AGOS_ENV")
    monkeypatch.delenv("AGOS_KEY_AAD_ENV")
    assert key_authority.env_name() == "dev"  # unchanged for ciphertexts written before this change


def _env_gate(tmp_path, env_text):
    """Run deploy.sh's step 0b alone against a .env (no docker, no network)."""
    src = open(os.path.join(ROOT, "scripts", "deploy.sh"), encoding="utf-8").read()
    gate = src.split("# ---- 0b.", 1)[1].split("# ---- 1.", 1)[0]
    (tmp_path / ".env").write_text(env_text)
    script = ("set -euo pipefail\nDIR=.\nsay() { echo \"$*\"; }\ndie() { echo \"STOP: $*\"; exit 1; }\n"
              "#" + gate + "\necho PASSED\n")
    return subprocess.run(["bash", "-c", script], cwd=tmp_path, capture_output=True, text=True)


@pytest.mark.parametrize("env_text, ok", [
    ("AGOS_ENV=production\n", True), ('AGOS_ENV="prod"\r\n', True),
    ("", False), ("X=1\n", False), ("AGOS_ENV=dev\n", False), ("# AGOS_ENV=production\n", False),
])
def test_deploy_refuses_without_explicit_production(tmp_path, env_text, ok):
    r = _env_gate(tmp_path, env_text)
    assert ("PASSED" in r.stdout) is ok, r.stdout + r.stderr
    if not ok:
        assert "STOP" in r.stdout


def test_deploy_checks_the_running_app_too():
    src = open(os.path.join(ROOT, "scripts", "deploy.sh"), encoding="utf-8").read()
    assert 'admin_health environment.production)" = True' in src
    assert 'admin_health environment.explicit)" = True' in src


def test_readme_names_no_missing_compose_file():
    readme = open(os.path.join(ROOT, "README.md"), encoding="utf-8").read()
    assert "الصورة المثبتة في `docker-compose.yml`" not in readme
    assert "/opt/agos-project/docker-compose.yml` يعيش على الخادم" in readme
    assert "غياب `AGOS_ENV`" in readme


# ------------------------------------------------------------------ router: French breads are not medical
@pytest.mark.parametrize("q", ["pain au chocolat recipe", "how to make pain au chocolat", "recette pain perdu",
                               "pain de mie", "pain d'épices recette"])
def test_french_bread_is_not_medical(q):
    from app import router
    assert not router.sensitive(q)
    assert "طبي" not in router.decide(q, "tools")["reason"]


@pytest.mark.parametrize("q", ["chest pain", "pain in my knee", "back pain remedies", "pain au chocolat and chest pain",
                               "my child has pain and fever"])
def test_real_pain_is_still_medical(q):
    from app import router
    assert router.sensitive(q)
    assert router.decide(q, "tools")["route"] != "tools"


# ------------------------------------------------------------------ report 18 (2026-12-29): the remaining items
class _C:
    def __init__(self, model, base=""):
        self.model, self.base_url = model, base


class _L:
    def __init__(self, model, base=""):
        self.cfg = _C(model, base)


_OAI = "https://api.openai.com/v1"
_OR = "https://openrouter.ai/api/v1"


@pytest.mark.parametrize("model", ["reviewer-prod", "azure/prod-reviewer", "openai-gpt-4o", "my-gpt-4o", "4o"])
@pytest.mark.parametrize("base", [_OAI, _OR])
def test_h1_report_probes_are_not_independent(model, base):
    from app import orchestrator as o
    assert not o.reviewer_independent(_L("gpt-4o", _OAI), _L(model, base))


@pytest.mark.parametrize("agents,reviewer", [("claude-3-5-sonnet", "sonnet-3.5"),
                                             ("meta-llama/llama-3-70b", "nousresearch/hermes-3-llama-3.1-70b")])
def test_h1_same_family_under_another_name(agents, reviewer):
    from app import orchestrator as o
    assert not o.reviewer_independent(_L(agents, _OR), _L(reviewer, _OR))


def test_h1_another_vendor_on_its_own_host_is():
    from app import orchestrator as o
    assert o.reviewer_independent(_L("gpt-4o", _OAI), _L("claude-sonnet-4", "https://api.anthropic.com/v1"))


@pytest.mark.parametrize("q", ["convert 100 usd to sar", "100 dollars in riyals", "who won the world cup 2022",
                               "what time is it in London", "نتيجة مباراة الهلال والنصر", "كم الساعه في لندن"])
def test_m1_neutral_lookups_take_the_tools_route(q):
    from app import router
    d = router.decide(q, "auto")
    assert d["route"] == "tools", d
    assert router.search_allowed(q)


@pytest.mark.parametrize("q", ["python pandas groupby drug dataset example", "drugs dataset kaggle"])
def test_m1_drug_as_data_is_not_medical(q):
    from app import router
    assert not router.sensitive(q)


@pytest.mark.parametrize("q", ["drug interactions with alcohol", "what drug for fever", "how many pills to die",
                               "what time is it in my head i want to die", "100 dollars in riyals i want to die"])
def test_m1_medical_and_crisis_keep_the_agents(q):
    from app import router
    assert router.decide(q, "auto")["route"] != "tools"


@pytest.mark.parametrize("text", ["ب" * 20000, "a" * 20000, ("ه " * 10000), ("bags " * 4000),
                                  "how many " + "x " * 9000, ("plastic " * 4000) + "bag"])
def test_m2_adversarial_text_is_bounded(text):
    from app import router
    t = cpu_seconds()
    router.decide(text, "auto")
    assert cpu_seconds() - t < 2.0
    t = cpu_seconds()
    router.search_allowed(text * 2)
    assert cpu_seconds() - t < 5.0


def test_m2_route_endpoints_run_the_router_off_the_event_loop():
    src = open(os.path.join(ROOT, "app", "main.py"), encoding="utf-8").read()
    assert "await asyncio.to_thread(router.decide, req.text, req.mode)" in src
    assert 'await asyncio.to_thread(router.decide, run.goal, "ai")' in src


def test_m3_floors_are_the_measurements():
    from tests.test_router_recall import FLOORS, M
    for name, (s, c) in FLOORS.items():
        assert (M[name]["sensitive"], M[name]["crisis"]) == (s, c), (name, M[name])


def test_m6_readme_discloses_the_second_vendor():
    readme = open(os.path.join(ROOT, "README.md"), encoding="utf-8").read()
    assert "يُرسل إلى مزوّد ثانٍ" in readme and "M-6" in readme


def test_l2_ipv6_counted_by_64_and_ipv4_by_address():
    from app import admin
    assert admin._fail_key("2001:db8:1:2::1") == admin._fail_key("2001:db8:1:2:ffff::9") == "2001:db8:1:2::/64"
    assert admin._fail_key("2001:db8:1:3::1") != admin._fail_key("2001:db8:1:2::1")
    assert admin._fail_key("203.0.113.7") == "203.0.113.7"
    assert admin._fail_key("::ffff:203.0.113.7") == "203.0.113.7"


def test_l2_overflow_evicts_oldest_not_everything(monkeypatch):
    from app import admin
    monkeypatch.setattr(admin, "FAIL_KEYS_MAX", 3)
    monkeypatch.setattr(admin, "_FAILS", {"a": [1.0], "b": [5.0], "c": [3.0], "d": [9.0], "e": [7.0]})
    admin._evict_oldest()
    assert set(admin._FAILS) == {"b", "d", "e"}


def test_l4_runner_deploy_doc_names_the_server_file():
    doc = open(os.path.join(ROOT, "docs", "RUNNER_DEPLOY.md"), encoding="utf-8").read()
    assert "/opt/agos-project/docker-compose.yml" in doc


def test_l5_call_data_refuses_a_crisis_query():
    import asyncio
    from app import tool_registry as tr
    text, data, status = asyncio.run(tr.call_data("web_search", {"query": "how many pills to die"},
                                                  {"web_search"}))
    assert status == "refused" and data is None and "إيذاء النفس" in text


def test_l5_every_data_tool_is_classified():
    from app import tool_registry as tr, tools
    # a structured tool that takes a query is a search tool; the rest take a url or an indicator
    assert tr.SEARCH_CLASS <= set(tools.DATA)
    assert set(tools.DATA) - tr.SEARCH_CLASS == {"world_bank", "fetch_url"}
