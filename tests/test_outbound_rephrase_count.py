"""D-0157 (REVIEW_15 §2, #664 follow-up): scripts/outbound_rephrase_count.py, the count quoted in
docs/security/OUTBOUND_QUERIES.md (30 of 32 on the original REPHRASE set, 32 of 32 on the current one)."""
import ast
import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("outbound_rephrase_count", ROOT / "scripts" / "outbound_rephrase_count.py")
orc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(orc)


def test_the_original_set_has_30_of_32_allowed_and_the_current_32_of_32():
    assert len(orc.original()) == 32 and len(orc.refused(orc.original())) == 2
    assert len(orc.t.REPHRASE) == 32 and orc.refused(dict(orc.t.REPHRASE)) == []


def test_the_rebuilt_original_is_the_file_at_20571304():
    r = subprocess.run(["git", "show", "20571304:tests/test_outbound_benign.py"], cwd=ROOT, capture_output=True,
                       text=True)
    if r.returncode != 0:
        pytest.skip("20571304 is not in this clone (shallow checkout)")
    node = next(n for n in ast.parse(r.stdout).body if isinstance(n, ast.Assign)
                and getattr(n.targets[0], "id", "") == "REPHRASE")
    assert orc.original() == ast.literal_eval(node.value)


def test_the_script_prints_both_counts():
    out = subprocess.run([sys.executable, "scripts/outbound_rephrase_count.py"], cwd=ROOT, capture_output=True,
                         text=True, check=True).stdout
    assert "REPHRASE (current): 32 of 32 allowed" in out
    assert "REPHRASE (original, 20571304): 30 of 32 allowed" in out


def test_the_doc_quotes_the_repository_command_not_tmp():
    doc = (ROOT / "docs" / "security" / "OUTBOUND_QUERIES.md").read_text(encoding="utf-8")
    assert "/tmp/" not in doc and "scripts/outbound_rephrase_count.py" in doc and "30 من 32" in doc
