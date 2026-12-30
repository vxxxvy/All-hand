"""F-2 (handover directive 2026-12-30): every commit named in .gitleaksignore must exist.

.gitleaksignore entries are commit-bound (commit:file:rule:line, see tests/test_secret_scan.py).
A history rewrite changes every commit id, so the entries silently stop matching and the
known non-secrets come back as 28 "new" leaks, which is how the CI test job broke on
2026-12-30. tests/test_secret_scan.py::test_every_ignore_entry_still_matches_a_real_finding
also catches this, but it needs the gitleaks binary and runs after the scan step; this check
needs only git, so it runs everywhere (locally, pre-push, CI) and names the missing ids.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
IGNORE = ROOT / ".gitleaksignore"


def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True)


def _ignore_commits(text: str) -> set[str]:
    out = set()
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        out.add(line.split(":", 1)[0])
    return out


def _missing(commits: set[str]) -> list[str]:
    return sorted(c for c in commits if _git("cat-file", "-e", f"{c}^{{commit}}").returncode != 0)


def _history_available() -> bool:
    if _git("rev-parse", "--git-dir").returncode != 0:
        return False
    shallow = _git("rev-parse", "--is-shallow-repository").stdout.strip()
    return shallow == "false"


def _need_history() -> None:
    """One rule for all three tests (review of #640, note 2): without full history they skip locally, and fail
    where AGOS_REQUIRE_GITLEAKS=1 (CI), so a shallow CI checkout can never turn them into silent skips."""
    if _history_available():
        return
    if os.environ.get("AGOS_REQUIRE_GITLEAKS") == "1":
        pytest.fail("full git history is required here (checkout with fetch-depth: 0)")
    pytest.skip("no full git history (shallow clone or no .git)")


def test_every_gitleaksignore_commit_exists_in_this_repository():
    _need_history()
    commits = _ignore_commits(IGNORE.read_text())
    assert commits, ".gitleaksignore has no entries"
    missing = _missing(commits)
    assert missing == [], (
        f"{len(missing)} of {len(commits)} commits named in .gitleaksignore do not exist "
        f"(history rewritten?): {missing}. Re-bind the entries to the current ids."
    )


def test_every_gitleaksignore_commit_is_reachable_from_head():
    """Existing is not enough: a commit kept alive only by refs/pull/* or the object store
    is not scanned by `gitleaks git --log-opts=HEAD`, so its entry would hide nothing and be stale."""
    _need_history()
    for c in sorted(_ignore_commits(IGNORE.read_text())):
        r = _git("merge-base", "--is-ancestor", c, "HEAD")
        assert r.returncode == 0, f"{c} is not an ancestor of HEAD"


def test_the_check_catches_a_rewritten_id(tmp_path):
    """The check itself: a well-formed but non-existent id is reported, a real one is not."""
    _need_history()
    head = _git("rev-parse", "HEAD").stdout.strip()
    fake = "0" * 40
    text = f"# why: x\n{head}:a.py:generic-api-key:1\n# why: y\n{fake}:b.py:jwt:2\n"
    assert _missing(_ignore_commits(text)) == [fake]



@pytest.mark.parametrize("name", ["test_every_gitleaksignore_commit_exists_in_this_repository",
                                  "test_every_gitleaksignore_commit_is_reachable_from_head",
                                  "test_the_check_catches_a_rewritten_id"])
def test_without_history_each_check_fails_under_require_gitleaks(name, monkeypatch, tmp_path):
    """Review of #640, note 2: on a shallow checkout with AGOS_REQUIRE_GITLEAKS=1 (CI) every check here fails;
    without it, it skips. Before, two of the three skipped silently either way."""
    import sys
    mod = sys.modules[__name__]
    monkeypatch.setattr(mod, "_history_available", lambda: False)
    fn = getattr(mod, name)
    args = (tmp_path,) if name == "test_the_check_catches_a_rewritten_id" else ()
    def outcome() -> str:
        try:
            fn(*args)
        except pytest.fail.Exception:
            return "failed"
        except pytest.skip.Exception:
            return "skipped"
        return "ran"
    monkeypatch.setenv("AGOS_REQUIRE_GITLEAKS", "1")
    required = outcome()
    monkeypatch.delenv("AGOS_REQUIRE_GITLEAKS")
    assert (required, outcome()) == ("failed", "skipped")
