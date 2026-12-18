"""deploy/restore-verify.sh counts the differing manifest facts correctly (finding LOW restore-verify.sh:83).

The old count grepped "<"/">" lines of a normal-format diff. BusyBox diff (agos-offsite, Alpine) has no normal format:
it prints unified output, so a real difference was reported as "(0 lines)". The script now asks for `diff -u` and
counts the -/+ lines after the two headers. tests/sh/restore_verify_diff_count.sh drives the real script with fake
psql/pg_restore and intentional differences; this file runs it with the host diff (GNU), and
tests/integration/offsite_roundtrip.sh step 10 runs the same harness inside agos-offsite (BusyBox diff).
"""
import re
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERIFY = ROOT / "deploy" / "restore-verify.sh"
HARNESS = ROOT / "tests" / "sh" / "restore_verify_diff_count.sh"

EXPECTED = {
    "identical": "RESULT OK",
    "one hash changed": "RESULT FAILED manifest differs (2 lines)",
    "two facts changed": "RESULT FAILED manifest differs (4 lines)",
    "one fact missing": "RESULT FAILED manifest differs (1 lines)",
    "one fact added": "RESULT FAILED manifest differs (1 lines)",
    "fact starting with a dash": "RESULT FAILED manifest differs (1 lines)",
    "removed fact starting with a dash": "RESULT FAILED manifest differs (1 lines)",
}


def _run(verify: Path):
    return subprocess.run(["sh", str(HARNESS), str(verify)], capture_output=True, text=True, timeout=60)


def test_intentional_differences_are_counted_exactly():
    r = _run(VERIFY)
    assert r.returncode == 0, r.stdout + r.stderr
    for name, line in EXPECTED.items():
        assert f"PASS {name}: {line} (exit " in r.stdout, (name, r.stdout)
    assert "ALL PASS" in r.stdout


def test_uses_unified_diff_and_never_counts_normal_format_markers():
    code = "\n".join(ln for ln in VERIFY.read_text().splitlines() if not ln.lstrip().startswith("#"))
    assert 'diff -u "$DIR/manifest_$WANT.tsv" "$W/after.tsv"' in code
    assert "'^[<>]'" not in code
    assert "sed 1,2d \"$W/diff\" | grep -c '^[-+]'" in code


def test_harness_detects_the_old_normal_format_count(tmp_path):
    # negative control: the harness must FAIL on a script that counts "<"/">" when diff prints unified output
    # (what BusyBox does), so a passing harness is evidence and not a tautology.
    old = VERIFY.read_text().replace("$(sed 1,2d \"$W/diff\" | grep -c '^[-+]')", "$(grep -c '^[<>]' \"$W/diff\")")
    assert old != VERIFY.read_text()
    p = tmp_path / "restore-verify-old.sh"
    p.write_text(old)
    r = _run(p)
    assert r.returncode == 1, r.stdout
    assert "got 'RESULT FAILED manifest differs (0 lines)'" in r.stdout
    assert "PASS identical: RESULT OK" in r.stdout


def test_harness_cannot_lose_failures_in_a_subshell():
    text = HARNESS.read_text()
    assert not re.search(r"\|\s*case_\b", text), "case_ must not be the right side of a pipe (subshell)"
    assert 'case_ identical "RESULT OK" < ' in text


def test_roundtrip_runs_the_harness_with_busybox_diff():
    rt = (ROOT / "tests" / "integration" / "offsite_roundtrip.sh").read_text()
    assert "/t/restore_verify_diff_count.sh /script/restore-verify.sh" in rt and "-v \"$ROOT/tests/sh:/t:ro\"" in rt
    assert "busybox" in rt


def test_busybox_diff_when_available(tmp_path):
    # extra local evidence only; CI's deterministic BusyBox run is roundtrip step 10 (agos-offsite)
    bb = shutil.which("busybox")
    if not bb:
        return
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "diff").symlink_to(bb)
    env = {"PATH": f"{bindir}:/usr/bin:/bin"}
    r = subprocess.run(["sh", str(HARNESS), str(VERIFY)], capture_output=True, text=True, timeout=60, env=env)
    assert r.returncode == 0 and "ALL PASS" in r.stdout, r.stdout + r.stderr
