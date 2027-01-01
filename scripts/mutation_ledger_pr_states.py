#!/usr/bin/env python3
"""Mutation check for scripts/ledger_pr_states.py (review 11 §1 F-13, review 12 §2, review 13 §4-3).

Each mutation removes one guarantee the check promises; the tests must fail against each one. The script
copies the tree into a temp dir, applies one mutation at a time, runs the two ledger-state test files and
prints one line per mutation: KILLED (tests failed, as required) or SURVIVED (a gap). Exit 1 if any survives.
Offline: the tests use fakes, no gh, no network.

    python3 scripts/mutation_ledger_pr_states.py [--python /path/to/python]
"""
from __future__ import annotations

import argparse
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
TARGET = "scripts/ledger_pr_states.py"
TESTS = ["tests/test_ledger_pr_states_gh1.py", "tests/test_ledger_pr_states_f13.py", "tests/test_ledger_pr_states.py"]

# (name, guarantee removed, old text, new text)
MUTATIONS = [
    ("own_pr_any_open", "F-13: «مغلق» accepted on any OPEN PR, not only this one",
     'mine = s == "OPEN" and repo == DEFAULT_REPO and n == own_pr', 'mine = s == "OPEN"'),
    ("open_accepted", "«مغلق» accepted on a PR that is not merged",
     'if st == CLOSED and s != "MERGED" and not mine:', 'if st == CLOSED and s == "CLOSED" and not mine:'),
    ("reach_always", "R12 §2-1: merge commit not checked against main",
     'if git(["merge-base", "--is-ancestor", oid, main_ref]) == 0:', "if True:"),
    ("sha_map_ignored", "R12 §2-1/2: rewritten-history commit not looked up in sha_map",
     'if new and git(["merge-base", "--is-ancestor", new, main_ref]) == 0:', "if False:"),
    ("touches_always", "R12 §2-3: a record closed by its number only",
     "    return any(f == p", "    return True or any(f == p"),
    ("pr_flag_trusted", "R12 §2-4: --pr accepted in CI when it differs from the event",
     'if env.get("GITHUB_ACTIONS") == "true" and flag != event:', "if False:"),
    ("unreachable_closed", "R12 §2-1: unreachable commit still listed as closed",
     "                    if not ok:\n", "                    if False:\n"),
    # review 13 §4-3 (audit 24 G-H1 / G-H2)
    ("location_from_branch", "G-H1 case 1: location read from the PR branch, not from main",
     'judged = base[r["id"]] if base is not None else r', "judged = r"),
    ("not_on_main_accepted", "G-H1 case 1: a record absent from main closed in the PR that adds it",
     'if base is not None and r.get("id") not in base:', 'if base is not None and r.get("id") not in base and False:'),
    ("test_field_counts", "G-H1 case 2: touching the registered test file counts as touching the location",
     'ps = location_paths(record.get("location", ""))',
     'ps = location_paths(record.get("location", "")) + location_paths(record.get("test", ""))'),
    ("id_file_counts", "G-H1 case 2: a changed file carrying the record id counts",
     'return any(f == p or (p.endswith("/") and f.startswith(p)) for f in files for p in ps)',
     'return any(f == p or (p.endswith("/") and f.startswith(p)) for f in files for p in ps) or any('
     'str(record.get("id", "")).replace("-", "") in f for f in files)'),
    ("verify_skipped", "G-H1 case 3: the registered test is not run",
     'if verify is not None and (verify_ids is None or r["id"] in verify_ids):', "if False:"),
    ("head_fail_accepted", "G-H1 case 3: a test that still fails (or xfails) on the head accepted",
     "        if rh != 0:\n", "        if False:\n"),
    ("base_pass_accepted", "G-H1 case 3: a test that already passes on the base accepted",
     "        if rb == 0:\n", "        if False:\n"),
    ("runxfail_dropped", "G-H1 case 3: an xfail test counted as passing",
     '"--runxfail", ', ""),
    ("changed_none", "G-H1 case 3: no record counted as changed, so no test is run",
     '    return {r["id"] for r in rows if r.get("id") not in base', '    return set() and {r["id"] for r in rows if r.get("id") not in base'),
    ("fixed_unchecked", "G-H1 case 4: «مُصلح على فرع» not checked against its PR",
     "            if files is not None:\n", "            if files is not None and st != FIXED:\n"),
    ("suffix_match", "G-H1 case 5: a path matched by its last name",
     "f == p or (p.endswith(\"/\") and f.startswith(p))", "f == p or p.endswith(\"/\" + f)"),
    ("unverifiable_passes", "G-H2: unverifiable records do not fail the check",
     "return 1 if bad or unknown else 0", "return 1 if bad else 0"),
]


def run(tree: pathlib.Path, py: str) -> int:
    env = dict(os.environ, HOME=str(tree / ".home"), AGOS_ENV="dev", PYTHONPATH=str(tree))
    env.pop("GH_TOKEN", None)
    return subprocess.run([py, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", *TESTS], cwd=tree, env=env,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=600).returncode


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--python", default=sys.executable)
    a = ap.parse_args(argv)
    with tempfile.TemporaryDirectory() as d:
        tree = pathlib.Path(d) / "t"
        shutil.copytree(ROOT, tree, ignore=shutil.ignore_patterns(".git", "__pycache__", ".venv", "node_modules"))
        (tree / ".home").mkdir()
        src = (tree / TARGET).read_text(encoding="utf-8")
        base = run(tree, a.python)
        print(f"baseline (no mutation): {'PASS' if base == 0 else 'FAIL rc=' + str(base)}")
        if base != 0:
            return 2
        survived = 0
        for name, what, old, new in MUTATIONS:
            if src.count(old) != 1:
                print(f"{name}: NOT APPLIED (text found {src.count(old)} times) - {what}")
                survived += 1
                continue
            (tree / TARGET).write_text(src.replace(old, new), encoding="utf-8")
            rc = run(tree, a.python)
            ok = rc != 0
            survived += not ok
            print(f"{name}: {'KILLED' if ok else 'SURVIVED'} (rc={rc}) - {what}")
        (tree / TARGET).write_text(src, encoding="utf-8")
        print(f"mutations: {len(MUTATIONS)}, killed: {len(MUTATIONS) - survived}, survived: {survived}")
        return 1 if survived else 0


if __name__ == "__main__":
    sys.exit(main())
