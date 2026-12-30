#!/usr/bin/env python3
"""Rebuild ledger/sha_map.tsv (old commit id -> new commit id) after the 2026-12-30 history rewrite.

F-3 (handover directive 2026-12-30): the map written from one filter-repo pass pointed 654 of 2043 rows
at commits that do not exist, the main head among them. This script derives the map from the objects
themselves, not from filter-repo output:

  1. exact key: (author line, committer line, full message) unique in the new history;
  2. fallback for commits whose message was itself redacted: (author line, committer line) unique, and
     the new commit's parents must equal the mapped parents of the old commit;
  3. every pair is then checked: the parent graph maps 1:1, and the two trees differ only in the files
     listed in REDACTED (the files the rewrite edited). Any other difference aborts.

Usage (run in a throwaway mirror that is never pushed: the old objects contain the redacted text):
    git clone --mirror https://github.com/vxxxvy/All-hand.git m.git && cd m.git
    git fetch origin <old ids...>     # e.g. the old main head and the old ids of the previous map
    python3 rebuild_sha_map.py --old-tips <file with old tip ids> --out sha_map.tsv
The old pool is everything reachable from --old-tips plus refs/pull/*, minus the current branches/tags.
"""
from __future__ import annotations

import argparse
import collections
import subprocess
import sys

REDACTED = {
    "docs/HANDOVER_2026-11-30.md",
    "docs/HANDOVER_2026-11-30b.md",
    "docs/OWNER_REPORT_2026-11-30.md",
    "docs/ops/DEPLOY_2026-12-01.md",
    "docs/ops/SERVER_ACCESS.md",
    "docs/readiness/BASELINE.md",
    "docs/security/TOKEN_ROTATION.md",
    # three pre-rewrite pushes of the #639 branch named the leaked strings in plain text here; the head version
    # compares them by SHA-256 only
    "tests/adversarial/test_D0075.py",
}


def git(*a: str, inp: bytes | None = None) -> bytes:
    return subprocess.run(["git", *a], input=inp, capture_output=True, check=True).stdout


def meta(shas: list[str]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    p = git("cat-file", "--batch", inp=("\n".join(shas) + "\n").encode())
    i = 0
    while i < len(p):
        nl = p.index(b"\n", i)
        h = p[i:nl].split()
        sha, size = h[0].decode(), int(h[2])
        body = p[nl + 1: nl + 1 + size]
        i = nl + 1 + size + 1
        head, _, msg = body.partition(b"\n\n")
        L = head.split(b"\n")
        out[sha] = dict(
            tree=L[0].split()[1].decode(),
            par=[l.split()[1].decode() for l in L if l.startswith(b"parent ")],
            a=next(l for l in L if l.startswith(b"author ")),
            c=next(l for l in L if l.startswith(b"committer ")),
            msg=msg,
        )
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--old-tips", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    tips = [l.strip() for l in open(args.old_tips) if l.strip()]
    new = set(git("rev-list", "--branches", "--tags").decode().split())
    pulls = git("for-each-ref", "--format=%(objectname)", "refs/pull").decode().split()
    pool = set(git("rev-list", *tips, *pulls).decode().split()) if tips or pulls else set()
    old_only = sorted(pool - new)
    O, N = meta(old_only), meta(sorted(new))

    exact = collections.defaultdict(list)
    loose = collections.defaultdict(list)
    for s, m in N.items():
        exact[(m["a"], m["c"], m["msg"])].append(s)
        loose[(m["a"], m["c"])].append(s)
    P: dict[str, str] = {}
    used: set[str] = set()
    for s, m in O.items():
        c = exact.get((m["a"], m["c"], m["msg"]), [])
        if len(c) == 1 and c[0] not in used:
            P[s] = c[0]
            used.add(c[0])

    def mp(x: str) -> str | None:
        return P.get(x, x if x in new else None)

    for _ in range(10):  # parents first: repeat until stable
        grew = False
        for s, m in O.items():
            if s in P:
                continue
            pm = [mp(p) for p in m["par"]]
            if None in pm:
                continue
            c = [x for x in loose.get((m["a"], m["c"]), []) if x not in used and N[x]["par"] == pm]
            if len(c) == 1:
                P[s] = c[0]
                used.add(c[0])
                grew = True
        if not grew:
            break

    errors = []
    for o, n in P.items():
        if [mp(p) for p in O[o]["par"]] != N[n]["par"]:
            errors.append(f"parent mismatch {o} -> {n}")
        if O[o]["tree"] != N[n]["tree"]:
            changed = set(git("diff-tree", "-r", "--name-only", O[o]["tree"], N[n]["tree"]).decode().split())
            if not changed <= REDACTED:
                errors.append(f"unexpected tree change {o} -> {n}: {sorted(changed - REDACTED)}")
    if errors:
        print("\n".join(errors[:50]), file=sys.stderr)
        return 1
    with open(args.out, "w") as f:
        f.write("old\tnew\n")
        for o in sorted(P):
            f.write(f"{o}\t{P[o]}\n")
    unmapped = [s for s in old_only if s not in P]
    print(f"old pool {len(old_only)}, mapped {len(P)}, unmapped {len(unmapped)} "
          f"(old commits with no counterpart in the current history), tree-identical "
          f"{sum(1 for o, n in P.items() if O[o]['tree'] == N[n]['tree'])}, message changed "
          f"{sum(1 for o, n in P.items() if O[o]['msg'] != N[n]['msg'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
