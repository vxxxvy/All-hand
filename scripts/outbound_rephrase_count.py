#!/usr/bin/env python3
"""D-0157 (REVIEW_15 §2, #664 follow-up 2): how many REPHRASE entries outbound_query_ok() refuses.

goal_risk(query) refuses whatever the run's goal (#664, G-M1), so some ordinary rephrasings under an ordinary goal are
refused too: accepted as fail-closed by all-us (REVIEW_15). Two such entries of REPHRASE at 20571304 were replaced in
#664 and kept in KNOWN_OVER_BLOCKED; the original set is rebuilt from the current one by restoring them, so this
needs no git history.

    PYTHONPATH=. python3 scripts/outbound_rephrase_count.py      # run from the repository root

Prints one line per set: <name>: <allowed> of <total> allowed, then each refused (goal -> query, goal_risk)."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from app import router  # noqa: E402
import test_outbound_benign as t  # noqa: E402


def original() -> dict[str, str]:
    """REPHRASE as it was at 20571304: the current set with the two replaced entries restored."""
    rp = dict(t.REPHRASE)
    for goal, query in t.KNOWN_OVER_BLOCKED:
        if goal in rp:
            rp[goal] = query
    return rp


def refused(rp: dict[str, str]) -> list[tuple[str, str, str]]:
    return [(g, q, router.goal_risk(q)) for g, q in rp.items() if not router.outbound_query_ok(q, g)]


def main() -> int:
    for name, rp in (("REPHRASE (current)", dict(t.REPHRASE)), ("REPHRASE (original, 20571304)", original())):
        bad = refused(rp)
        print(f"{name}: {len(rp) - len(bad)} of {len(rp)} allowed")
        for g, q, risk in bad:
            print(f"    refused: {g} -> {q} (goal_risk: {risk})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
