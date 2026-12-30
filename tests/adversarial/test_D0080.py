"""D-0080 (F-1, handover 2026-12-30): after the history rewrite the secret scan of job `test` failed (28 findings)
and, because it precedes pytest in the same job, pytest never ran in CI on any commit since. Every step after the
scan must run unless the run is cancelled. Ledger: ledger/defects.jsonl. Location: .github/workflows/ci.yml:40@7af4686d."""
import pathlib

import pytest

CI = pathlib.Path(__file__).resolve().parents[2] / ".github" / "workflows" / "ci.yml"


def test_steps_after_the_secret_scan_are_not_skipped_by_its_failure():
    yaml = pytest.importorskip("yaml")
    steps = yaml.safe_load(CI.read_text())["jobs"]["test"]["steps"]
    i = [s.get("name") for s in steps].index("secret scan, current files")
    after = steps[i + 1:]
    assert any(str(s.get("run", "")).startswith("pytest -q") for s in after)
    # review of #640, note 1: a later step runs on success or on a failed scan, not on any failure
    cond = ("${{!cancelled()&&(success()||steps.scan_history.outcome=='failure'"
            "||steps.scan_files.outcome=='failure')}}")
    assert all(str(s.get("if", "")).replace(" ", "") == cond for s in after)
