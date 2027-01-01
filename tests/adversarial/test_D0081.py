"""D-0081 (F-2): .gitleaksignore is bound to commit ids, so the 2026-12-30 rewrite voided all 19 of them and nothing
caught it before the push. Location: .gitleaksignore:16@7af4686d."""
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def test_every_gitleaksignore_commit_exists():
    if subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--is-shallow-repository"],
                      capture_output=True, text=True).stdout.strip() != "false":
        pytest.skip("no full git history")
    ids = {l.split(":", 1)[0] for l in (ROOT / ".gitleaksignore").read_text().splitlines()
           if l.strip() and not l.startswith("#")}
    missing = [c for c in sorted(ids)
               if subprocess.run(["git", "-C", str(ROOT), "cat-file", "-e", f"{c}^{{commit}}"]).returncode]
    assert ids and missing == []
