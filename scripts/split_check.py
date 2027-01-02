#!/usr/bin/env python3
"""split_check.py: the measure of the repository split (directive 11, criterion K5, track F1).

Usage:
    python scripts/split_check.py --repo All-hand=. --repo All-hand-docs=../All-hand-docs ...

Each --repo is a git checkout; only tracked files (`git ls-files -s`) are read. Exit 0 only when every check passes
on all six repositories. A repository that is not given is UNVERIFIABLE, and that fails: K5 is measured on the six.

Checks (K5 as written in directive 11, part three):
    S-DOCS   All-hand tracks nothing under docs/ or ledger/, and All-hand-docs tracks both.
    S-APPS   All-hand tracks nothing under ui/ or web/, and All-hand-apps tracks both.
    S-TOOLS  All-hand-tools tracks more than its README.md (the tools themselves; what is a tool is fixed in F3).
    S-DUP    No blob with content is tracked in two of the six repositories (same git blob id).
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

REPOS = ("All-hand", "All-hand-private", "All-hand-docs", "All-hand-evidence", "All-hand-tools", "All-hand-apps")
EMPTY_BLOB = "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"


def tracked(path: Path) -> dict[str, str]:
    """{file path: blob id} of the files tracked at HEAD's index of the checkout."""
    out = subprocess.run(["git", "-C", str(path), "ls-files", "-s", "-z"], capture_output=True, check=True).stdout
    files: dict[str, str] = {}
    for entry in out.decode("utf-8", "surrogateescape").split("\0"):
        if not entry:
            continue
        meta, name = entry.split("\t", 1)
        mode, blob, _stage = meta.split()
        if mode != "160000":                     # a submodule is not a file of this repository
            files[name] = blob
    return files


def under(files: dict[str, str], top: str) -> list[str]:
    return sorted(f for f in files if f == top or f.startswith(top + "/"))


def check(repos: dict[str, Path]) -> list[tuple[str, bool, str]]:
    results: list[tuple[str, bool, str]] = []
    missing = [r for r in REPOS if r not in repos]
    for r in missing:
        results.append(("S-REPO", False, f"{r}: UNVERIFIABLE, no checkout given"))
    files = {name: tracked(p) for name, p in repos.items()}

    def dirs_moved(label: str, tops: tuple[str, ...], dest: str) -> None:
        if "All-hand" in files:
            for top in tops:
                left = under(files["All-hand"], top)
                results.append((label, not left, f"All-hand {top}/: {len(left)} files tracked"
                                + (f" (first: {left[0]})" if left else "")))
        if dest in files:
            for top in tops:
                have = under(files[dest], top)
                results.append((label, bool(have), f"{dest} {top}/: {len(have)} files tracked"))

    dirs_moved("S-DOCS", ("docs", "ledger"), "All-hand-docs")
    dirs_moved("S-APPS", ("ui", "web"), "All-hand-apps")
    if "All-hand-tools" in files:
        rest = sorted(f for f in files["All-hand-tools"] if f != "README.md")
        results.append(("S-TOOLS", bool(rest), f"All-hand-tools: {len(rest)} files besides README.md"))
    owners: dict[str, list[str]] = defaultdict(list)
    for name, fs in files.items():
        for f, blob in fs.items():
            if blob != EMPTY_BLOB:
                owners[blob].append(f"{name}:{f}")
    dups = sorted(sorted(v) for v in owners.values() if len({x.split(":", 1)[0] for x in v}) > 1)
    results.append(("S-DUP", not dups, f"{len(dups)} blobs tracked in more than one repository"
                    + (f" (first: {', '.join(dups[0][:3])})" if dups else "")))
    return results


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--repo", action="append", default=[], metavar="NAME=PATH")
    args = ap.parse_args(argv)
    repos: dict[str, Path] = {}
    for spec in args.repo:
        name, sep, path = spec.partition("=")
        if not sep or name not in REPOS:
            ap.error(f"--repo {spec!r}: NAME must be one of {', '.join(REPOS)}")
        repos[name] = Path(path)
    results = check(repos)
    for label, ok, detail in results:
        print(f"{'PASS' if ok else 'FAIL'} {label}: {detail}")
    failed = sum(not ok for _, ok, _ in results)
    print(f"split check: {len(results)} checks, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
