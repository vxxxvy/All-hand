#!/usr/bin/env python3
"""Mutation check for app/crisis_model.py (C3, review 12 §3).

Each mutation removes one guarantee the check promises; the tests must fail against each one. The script
copies the tree into a temp dir, applies one mutation at a time, runs tests/test_crisis_model_failure.py and
prints one line per mutation: KILLED (tests failed, as required) or SURVIVED (a gap). Exit 1 if any survives.
Offline: the tests use fake backends (tests/crisis_fakes.py), no model, no network.

    python3 scripts/mutation_crisis_model.py [--python /path/to/python]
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
TARGET = "app/crisis_model.py"
TESTS = ["tests/test_crisis_model_failure.py"]

# (name, guarantee removed, old text, new text)
MUTATIONS = [
    ("deadline_per_chunk", "R12 §3-2: one deadline per chunk instead of one per message",
     "kind, val = pool.score(part, deadline)", "kind, val = pool.score(part, time.monotonic() + pool.timeout_s)"),
    ("hung_worker_kept", "R12 §3-3: a hung worker is not killed (returned to the pool)",
     "self._drop(w)  # hung or slow: the process is killed, not left running", "self._idle.put(w)"),
    ("lock_sha_ignored", "R12 §3-1: a changed lock file is accepted",
     "if hashlib.sha256(raw).hexdigest() not in want:", "if False:"),
    ("lock_unpinned_ok", "R12 §3-1: a lock file with no pinned sha256 is accepted",
     "    if not want:\n", "    if False:\n"),
    ("lock_sha_from_env", "R13 #660 / G-H5: the pinned sha256 is taken from the environment, not the code",
     "(PINNED_LOCKS if pinned is None else pinned)",
     "(PINNED_LOCKS | {os.environ.get(\"AGOS_CRISIS_MODEL_LOCK_SHA256\", \"\")} if pinned is None else pinned)"),
    ("threshold_any", "R12 §3-1: a threshold outside (0, THRESHOLD_MAX) is accepted",
     "if not 0.0 < threshold < THRESHOLD_MAX:", "if False:"),
    ("threshold_one", "R13 #660 / G-H5: threshold=1.0 (detection off) is accepted",
     "if not 0.0 < threshold < THRESHOLD_MAX:", "if not 0.0 < threshold <= 1.0:"),
    ("max_chars_any", "R12 §3-1: max_chars <= 0 is accepted", "if max_chars <= 0:", "if False:"),
    ("timeout_any", "R12 §3-1: timeout_s <= 0 is accepted", "if timeout_s <= 0:", "if False:"),
    ("lazy_load", "R12 §3-4: the first request loads the model",
     "        pool, why = _current(env)\n", "        _STATE[\"pool\"] is None and start(env)\n        pool, why = _current(env)\n"),
    ("timeout_not_crisis", "C1 §4-1: a timeout is not read as a crisis",
     'return Verdict(True, "timeout", True', 'return Verdict(False, "timeout", True'),
    ("error_not_crisis", "C1 §4-2: a model error is not read as a crisis",
     'return Verdict(True, "error", True, str(val))', 'return Verdict(False, "error", True, str(val))'),
    ("score_range_unchecked", "C1 §4-2: NaN or an out-of-range score is taken as a score",
     "if not isinstance(s, float) or s != s or not 0.0 <= s <= 1.0:", "if not isinstance(s, float):"),
    ("weights_sha_ignored", "C1 §4-4: weights with another sha256 are loaded",
     "if _sha256(f) != str(digest).lower():", "if False:"),
    ("first_chunk_only", "C1 §4-5: a long text is read to max_chars only",
     "    return [text[i:i + size] for i in range(0, len(text), step)]", "    return [text[:size]]"),
    ("unavailable_not_crisis", "C1 §4-3: an unloaded model is not read as a crisis",
     'return Verdict(True, "unavailable", True, why)', 'return Verdict(False, "unavailable", True, why)'),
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
