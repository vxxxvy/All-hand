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
    assert 'up -d --no-deps app' in code and "set -euo pipefail" in code
    ups = re.findall(r"\bup\b[^\n]*", code)
    assert ups and all("--no-deps" in u for u in ups), ups
    for bad in ("down", "prune", "restart", " rm ", "volume", "system "):
        assert bad not in code.replace("--no-deps", ""), bad
    assert code.index("pg_dump") < code.index("pull --ff-only") < code.index(" build ") < code.index("up -d")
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
