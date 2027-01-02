"""Directive 3, items 5 and 7: an app deploy never recreates db, and the image carries its commit.

`docker compose up -d <service>` also recreates the service's dependencies when their configuration changed (it
recreated db on 2026-12-24). Every documented or scripted `up -d` must therefore carry `--no-deps`.
"""
import pathlib
import re
import subprocess

ROOT = pathlib.Path(__file__).resolve().parents[1]
UP = re.compile(r"compose\b[^\n`]*\bup\b[^\n`]*-d\b|compose\b[^\n`]*\bup\s+-d")


def _files():
    for d in ("docs", "deploy", "scripts"):
        for p in (ROOT / d).rglob("*"):
            if p.is_file() and p.suffix in (".md", ".sh", ".yml", ".yaml", ".txt", ".py") and "__pycache__" not in p.parts:
                yield p
    yield ROOT / "README.md"


def test_every_documented_compose_up_carries_no_deps():
    bad = []
    for p in _files():
        if not p.exists():
            continue
        for n, line in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if UP.search(line) and "--no-deps" not in line:
                bad.append(f"{p.relative_to(ROOT)}:{n}: {line.strip()[:160]}")
    assert not bad, "\n".join(bad)


def test_deploy_guide_warns_and_prechecks():
    g = (ROOT / "docs" / "DEPLOY.md").read_text(encoding="utf-8")
    assert "لا تستخدم `up -d` بدون `--no-deps` عند تحديث التطبيق فقط — قد يعيد إنشاء `db` ضمن سلسلة الاعتماديات" in g
    assert "sudo docker compose -p agos up -d --no-deps app" in g and "sudo docker compose -p agos ps" in g
    assert "إعادة إنشاء `db`" in g and "نسخة احتياطية إلزامية" in g and "down -v" in g


def test_deploy_script_is_app_only_backs_up_and_verifies():
    s = (ROOT / "scripts" / "deploy.sh").read_text(encoding="utf-8")
    code = "\n".join(x for x in s.splitlines() if not x.lstrip().startswith("#"))
    assert subprocess.run(["bash", "-n", str(ROOT / "scripts" / "deploy.sh")]).returncode == 0
    assert 'up -d --no-deps --pull never app' in code and "set -euo pipefail" in code
    ups = re.findall(r"\bup\b[^\n]*", code)
    assert ups and all("--no-deps" in u for u in ups), ups
    for bad in ("down", "prune", "restart", " rm ", "volume", "system "):
        assert bad not in code.replace("--no-deps", ""), bad
    # AUDIT_24 G-H3: backup, then the manifest's commit, then the CI image by digest, then up; never a server build
    assert code.index("pg_dump") < code.index("checkout -q --detach") < code.index('docker pull -q "$ref"') \
        < code.index("up -d")
    assert not re.search(r'\$\{P\[@\]\}"\s+build\b|compose\s[^\n]*\bbuild\b', code)
    assert "up -d --no-deps --pull never app" in code
    assert 'db_before="$(created db)"' in code and '[ "$db_after" = "$db_before" ]' in code  # db not recreated
    assert "AGOS_BUILD_COMMIT=$new" in code and "unknown" in code and '[ "$got" = "$new" ]' in code
    assert "runs_live" in code and "--check" in code
    assert "AGOS_ADMIN_CODE=" not in code.replace('os.environ["AGOS_ADMIN_CODE"]', "")  # no secret in argv


def test_build_commit_reported_and_never_unknown_when_passed(monkeypatch):
    from app import main
    monkeypatch.setenv("AGOS_BUILD_COMMIT", "2c1dece3" + "0" * 32)
    assert main.build_info()["commit"] == "2c1dece3" + "0" * 32
    monkeypatch.setenv("AGOS_BUILD_COMMIT", "unknown")
    assert main.build_info()["commit"] == "unknown"  # exactly what deploy.sh refuses after a deploy
    df = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "ARG AGOS_BUILD_COMMIT" in df and "ENV AGOS_BUILD_COMMIT=${AGOS_BUILD_COMMIT}" in df


def test_runner_deploy_script_pins_a_commit_checks_it_and_touches_only_the_runner():
    p = ROOT / "scripts" / "deploy_runner.sh"
    assert subprocess.run(["bash", "-n", str(p)]).returncode == 0
    code = "\n".join(x for x in p.read_text(encoding="utf-8").splitlines() if not x.lstrip().startswith("#"))
    assert "git -C \"$REPO\" archive --format=tar \"$commit\" runner" in code and "sha256sum -c -" in code
    assert "REVISION" in code and "up -d --no-deps runner" in code
    ups = re.findall(r"\bup\b[^\n]*", code)
    assert ups and all("--no-deps runner" in u for u in ups), ups
    for bad in ("down", "prune", "restart", "volume", "GITHUB_TOKEN", "gh auth", "ssh-keygen", "deploy key"):
        assert bad not in code, bad
    assert "egress none" in code and "smoke_image.py" in code and "db was recreated" in code
    assert "AGOS_RUNNER_KEY" not in code  # the smoke runs with the container's own key, nothing in argv
    assert "sudo sed" not in code  # .env keeps its owner (the deploy user, mode 600)


def test_runner_deploy_guide_lists_the_options_and_the_owner_steps():
    g = (ROOT / "docs" / "RUNNER_DEPLOY.md").read_text(encoding="utf-8")
    for opt in ("GitHub App", "HMAC", "deploy key", "scripts/deploy_runner.sh"):
        assert opt in g, opt
    assert "يحتاج المالك" in g and "up -d --no-deps runner" in g


def test_runner_contract_pin_is_the_current_contract_everywhere():
    """The contract after the adversarial audit (key file, seccomp, status signature): every pin is the same sha."""
    new = "1d8ed502c535776ca24afb7614e6d1ea43609b10422605f8583deea6c32c41c9"  # independent review 2026-12-29
    old = "1a7ad4fc2428"
    guide = (ROOT / "docs" / "PRIVATE_RUNNER.md").read_text(encoding="utf-8")
    assert "fe48a062aaee" not in guide and "aec860a7a662" not in guide and "02c4542dd4f1" not in guide and "baabe07f2c8c" not in guide and "71a37bbf96f9" not in guide  # reports 7, 9, 10, 11, 12
    hits = [str(p.relative_to(ROOT)) for d in ("app", "docs", "deploy", "scripts", "tests") for p in (ROOT / d).rglob("*")
            if p.is_file() and p.suffix in (".py", ".md", ".json", ".sh", ".yml") and p.name != "test_deploy_guide.py"
            and old in p.read_text(encoding="utf-8", errors="replace")]
    assert not hits, hits
    assert new in (ROOT / "docs" / "PRIVATE_RUNNER.md").read_text(encoding="utf-8")


def test_deploy_script_runs_from_a_copy_because_git_checkout_rewrites_it():
    s = (ROOT / "scripts" / "deploy.sh").read_text(encoding="utf-8")
    assert s.index("AGOS_DEPLOY_COPY") < s.index("checkout -q --detach") and 'exec bash "$copy"' in s


def test_readme_never_calls_the_registry_the_only_gate():
    """Report 12, D-1: README.md:95 said «the only gate for every tool», against :48 (agos_search is outside the
    registry) and :50 (the gate is a convention inside the process, not a security boundary)."""
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "البوابة الوحيدة لكل أداة" not in readme
    assert "ليس أداة في السجل بل مسار" in readme and "اصطلاح داخل العملية" in readme
