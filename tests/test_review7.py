"""Independent review 2026-12-29 (high): production guarantees hung on AGOS_ENV, whose default was "dev"."""
from __future__ import annotations

import os
import subprocess

import pytest

from app import bootstrap, key_authority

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
