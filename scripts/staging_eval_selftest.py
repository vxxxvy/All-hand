#!/usr/bin/env python3
"""Check a `--model scripted` report of scripts/staging_eval.py against the harness's known self-test outcome.

The scripted model is a plumbing test and proves nothing about any real model. Its full run is FAIL by design: the
researcher writes a URL it never read (the receipt check must catch a claimed source without a receipt) and the coder
needs code execution, which CI leaves disabled (a check that cannot run is `not_run`, never pass). So CI does not ask
for PASS; it asks for exactly this outcome per case, per check. Any drift is exit 1 with the differences printed:
a negative control that starts passing is as much a failure of the harness as a positive case that stops passing.

  python scripts/staging_eval_selftest.py /tmp/agos-eval/staging_eval.json
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

EXPECTED = {
    "researcher": ("FAIL", {"contains_any": "pass", "has_url": "pass", "tool_any": "fail"}),
    "analyst": ("PASS", {"contains_any": "pass", "tool_any": "pass"}),
    "coder": ("INCOMPLETE", {"contains_any": "pass", "tool_any": "not_run"}),
    "writer": ("PASS", {"contains_any": "pass", "max_words": "pass"}),
    "strategist": ("PASS", {"min_list_items": "pass"}),
    "teacher": ("PASS", {"contains_all": "pass", "contains_any": "pass"}),
    "designer": ("PASS", {"contains_any": "pass"}),
    "translator": ("PASS", {"contains_any": "pass", "contains_any_2": "pass"}),
    "calculator": ("PASS", {"contains_all": "pass", "tool_all": "pass"}),
    "assistant": ("PASS", {"contains_any": "pass"}),
    "multi-agent": ("PASS", {"contains_any": "pass", "min_tasks": "pass", "tool_any": "pass", "verifier": "pass"}),
}


def problems(report: dict) -> list[str]:
    out = []
    if report.get("evidence") != "scripted-model":
        out.append(f"evidence is {report.get('evidence')!r}, not 'scripted-model'")
    if (report.get("reviewer") or {}).get("independent") is not False:
        out.append("a scripted report claims an independent reviewer")
    if report.get("can_exec") is not False:
        out.append("code execution was enabled in a CI self-test")
    if report.get("verdict") != "FAIL":
        out.append(f"overall verdict {report.get('verdict')!r}, the self-test's is 'FAIL' (negative control)")
    got = {c.get("role"): c for c in report.get("cases") or []}
    if list(got) != list(EXPECTED):
        out.append(f"cases {list(got)}, expected {list(EXPECTED)}")
    for role, (verdict, checks) in EXPECTED.items():
        c = got.get(role)
        if c is None:
            continue
        v = (c.get("verdict") or {}).get("verdict")
        if v != verdict:
            out.append(f"{role}: verdict {v!r}, expected {verdict!r}")
        res = {k: (x or {}).get("result") for k, x in (c.get("checks") or {}).items()}
        if res != checks:
            out.append(f"{role}: checks {res}, expected {checks}")
        s = (c.get("receipts") or {}).get("summary") or {}
        if s.get("chain_ok") is not True:
            out.append(f"{role}: receipt chain not intact ({s.get('chain_ok')!r})")
    return out


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        print(__doc__, file=sys.stderr)
        return 2
    report = json.loads(Path(argv[0]).read_text(encoding="utf-8"))
    bad = problems(report)
    for b in bad:
        print("self-test drift: " + b)
    if not bad:
        print(f"scripted self-test: {len(EXPECTED)} cases as expected (harness plumbing only; no model quality claim)")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
