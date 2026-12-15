"""Run the gawk corpus (cases.py) against one gawk binary.

    python run.py check  GAWK LABEL   compare with expected.json[LABEL]; exit 1 on any difference
    python run.py record GAWK LABEL   (maintainers) write expected.json[LABEL] from GAWK

LABEL is ``5.2.1`` (Debian gawk 1:5.2.1, what agos-sandbox shipped), ``5.4.2`` (default MinRX matcher) or
``5.4.2-gnu`` (same binary with GAWK_GNU_MATCHERS=1, the 5.2-era regex/dfa engines). ``check`` also fails when
5.4.2 differs from 5.2.1 on a case that is not in REVIEWED, so every behaviour change is named and explained.
Standard library only: it runs in the image build stage that compiled gawk.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from cases import CASES  # noqa: E402

EXPECTED = HERE / "expected.json"
LABELS = ("5.2.1", "5.4.2", "5.4.2-gnu")
# case id -> why 5.4.2 (MinRX) legitimately differs from 5.2.1. Anything else that differs is a failure.
REVIEWED: dict[str, str] = {
    "csv-mode": "--csv was added in gawk 5.3.0; Debian's 5.2.1 rejects the option (exit 1). A capability gained, none lost.",
    "intdiv0-parse-time": "gawk 5.4.1 NEWS item 8: division by zero in dead code is a lint warning at parse time, no longer "
                          "fatal; division by zero at run time stays fatal (case division-by-zero-runtime, exit 2).",
}


def run_case(gawk: str, label: str, args: list[str], stdin: str, files: dict[str, str]) -> dict:
    env = {"PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8", "TZ": "UTC", "HOME": "/nonexistent"}
    # AWKPATH/AWKLIBPATH only when the caller sets them (a binary run outside its install prefix); the image uses the
    # compiled-in defaults
    env.update({k: os.environ[k] for k in ("AWKPATH", "AWKLIBPATH") if k in os.environ})
    if label == "5.4.2-gnu":
        env["GAWK_GNU_MATCHERS"] = "1"
    with tempfile.TemporaryDirectory() as d:
        for name, text in files.items():
            Path(d, name).write_text(text, encoding="utf-8")
        p = subprocess.run([gawk, *args], input=stdin.encode(), cwd=d, env=env, capture_output=True, timeout=20)
    return {"stdout": p.stdout.decode("utf-8", "replace"), "exit": p.returncode}


def main(argv: list[str]) -> int:
    if len(argv) != 3 or argv[0] not in ("check", "record") or argv[2] not in LABELS:
        print(__doc__, file=sys.stderr)
        return 2
    mode, gawk, label = argv
    ids = [c[0] for c in CASES]
    if len(set(ids)) != len(ids):
        print("duplicate case id", file=sys.stderr)
        return 2
    got = {cid: run_case(gawk, label, args, stdin, files) for cid, args, stdin, files in CASES}
    expected = json.loads(EXPECTED.read_text(encoding="utf-8")) if EXPECTED.exists() else {}
    if mode == "record":
        expected[label] = got
        EXPECTED.write_text(json.dumps(expected, indent=1, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"recorded {len(got)} cases for {label}")
        return 0
    want = expected.get(label)
    if want is None or set(want) != set(got):
        print(f"expected.json has no complete entry for {label} ({len(want or {})} of {len(got)} cases)",
              file=sys.stderr)
        return 1
    bad = [cid for cid in ids if got[cid] != want[cid]]
    for cid in bad:
        print(f"FAIL {cid}: expected {want[cid]!r}, got {got[cid]!r}", file=sys.stderr)
    base = expected.get("5.2.1", {})
    unreviewed = [cid for cid in ids if label != "5.2.1" and cid in base and base[cid] != want[cid]
                  and cid not in REVIEWED]
    for cid in unreviewed:
        print(f"FAIL {cid}: {label} differs from 5.2.1 and is not in REVIEWED", file=sys.stderr)
    stale = sorted(set(REVIEWED) - {cid for cid in ids if base.get(cid) != expected.get("5.4.2", {}).get(cid)})
    for cid in stale:
        print(f"FAIL {cid}: in REVIEWED but 5.4.2 no longer differs from 5.2.1", file=sys.stderr)
    if bad or unreviewed or stale:
        return 1
    print(f"gawk compat {label}: {len(ids)} cases match ({os.path.basename(gawk)})")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
