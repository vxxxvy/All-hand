"""Directive 11 B3: no .env or secret file can reach an image through COPY/ADD (scripts/dockerfile_secret_copy_check.py,
scripts/docker_secret_probe.sh in CI job `test`)."""
from __future__ import annotations

import importlib.util
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("dscc", ROOT / "scripts" / "dockerfile_secret_copy_check.py")
dscc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dscc)


def failed(results):
    return [(label, detail) for label, ok, detail in results if not ok]


def mini_repo(tmp_path: Path, dockerfile: str, dockerignore: str | None, dirs=("app",)) -> Path:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "Dockerfile").write_text(dockerfile, encoding="utf-8")
    for d in dirs:
        (tmp_path / d).mkdir()
        (tmp_path / d / "main.py").write_text("x", encoding="utf-8")
    if dockerignore is not None:
        (tmp_path / ".dockerignore").write_text(dockerignore, encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True)
    return tmp_path


def test_this_repository_passes():
    assert failed(dscc.check()) == []


def test_the_dockerignore_before_b3_fails(tmp_path):
    """The root .dockerignore before this change: `.env` matches the context root only, so app/.env is copied."""
    old = subprocess.run(["git", "-C", str(ROOT), "show", "fa1e90ca:.dockerignore"], capture_output=True, text=True)
    text = old.stdout if old.returncode == 0 else ".git\ntests\n__pycache__\n*.pyc\n.env\n"
    repo = mini_repo(tmp_path, "FROM scratch\nCOPY app ./app\n", text)
    (f,) = failed(dscc.check(repo, {"Dockerfile": "."}))
    assert f[0] == "D-PROBE" and "app/.env" in f[1]


def test_no_dockerignore_fails_and_double_star_passes(tmp_path):
    a = mini_repo(tmp_path / "a", "FROM scratch\nCOPY app ./app\n", None)
    assert failed(dscc.check(a, {"Dockerfile": "."}))
    current = (ROOT / ".dockerignore").read_text(encoding="utf-8")
    b = mini_repo(tmp_path / "b", "FROM scratch\nCOPY app ./app\n", current)
    assert failed(dscc.check(b, {"Dockerfile": "."})) == []


def test_a_negation_that_reincludes_a_secret_fails(tmp_path):
    current = (ROOT / ".dockerignore").read_text(encoding="utf-8")
    repo = mini_repo(tmp_path, "FROM scratch\nCOPY app ./app\n", current + "!app/.env\n")
    (f,) = failed(dscc.check(repo, {"Dockerfile": "."}))
    assert "app/.env" in f[1]


def test_copy_of_the_whole_context_is_probed_at_its_root(tmp_path):
    repo = mini_repo(tmp_path, "FROM scratch\nCOPY . /src\n", "**/.env\n")
    (f,) = failed(dscc.check(repo, {"Dockerfile": "."}))
    assert "server.pem" in f[1] or "tls.key" in f[1]


def test_a_secret_named_source_fails_in_every_form(tmp_path):
    df = ("FROM scratch\nCOPY .env /app/.env\nADD --chown=1:1 deploy/prod.env /x\nCOPY [\"keys/id_ed25519\", \"/k\"]\n"
          "COPY --from=build /out/.env /y\nADD https://example.org/server.pem /z\n")
    repo = mini_repo(tmp_path, df, "**/.env\n")
    labels = failed(dscc.check(repo, {"Dockerfile": "."}))
    assert [l for l, _ in labels] == ["D-NAME"] * 3        # --from= and the URL are not the build context
    assert any(".env is a secret name" in d for _, d in labels)


def test_a_line_continuation_is_read(tmp_path):
    repo = mini_repo(tmp_path, "FROM scratch\nCOPY main.txt \\\n     .env /app/\n", "**/.env\n")
    assert [l for l, _ in failed(dscc.check(repo, {"Dockerfile": "."}))] == ["D-NAME"]


def test_a_dockerfile_without_a_declared_context_fails(tmp_path):
    repo = mini_repo(tmp_path, "FROM scratch\n", "**/.env\n")
    (repo / "extra").mkdir()
    (repo / "extra/Dockerfile").write_text("FROM scratch\nCOPY a.py /\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    assert failed(dscc.check(repo, {"Dockerfile": "."})) == [
        ("D-CONTEXT", "extra/Dockerfile: no build context declared in CONTEXTS")]


def test_declared_contexts_match_how_ci_builds_them():
    ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "docker build -t agos-browser browser_worker" in ci and dscc.CONTEXTS["browser_worker/Dockerfile"] == "browser_worker"
    assert "docker build -t agos-sandbox sandbox_worker" in ci and dscc.CONTEXTS["sandbox_worker/Dockerfile"] == "sandbox_worker"
    assert "-f toolsmith_runtime/Dockerfile ." in ci and dscc.CONTEXTS["toolsmith_runtime/Dockerfile"] == "."
    assert "-t agos-vault-v2 deploy/vault" in ci and dscc.CONTEXTS["deploy/vault/Dockerfile"] == "deploy/vault"


def test_ci_job_test_runs_both_checks_before_the_app_image_build():
    ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    start = ci.index("\n  test:\n")
    job_test = ci[start:re.compile(r"^  [a-z-]+:\n", re.M).search(ci, start + 9).start()]
    step = job_test.index("- name: no secret file can reach an image")
    assert job_test.index("python scripts/dockerfile_secret_copy_check.py", step) \
        < job_test.index("bash scripts/docker_secret_probe.sh", step) \
        < job_test.index("-t all-hand .", step)
    assert "continue-on-error" not in ci


def test_the_probe_uses_the_checks_probe_names_and_a_control():
    sh = (ROOT / "scripts/docker_secret_probe.sh").read_text(encoding="utf-8")
    assert "m.PROBES" in sh and "zz_secret_probe_control.txt" in sh and "refusing to overwrite" in sh
    assert "COPY app ./app" in sh and "COPY web ./web" in sh
    df = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY app ./app" in df and "COPY web ./web" in df      # the probe copies what the app image copies
