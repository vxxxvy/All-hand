"""Accuracy and confusion matrix of the router (app/router.py) on a labelled set (tests/router_sets/*.json).

    python scripts/router_eval.py tests/router_sets/router_dev.json [--errors]

End to end: router.decide(text) in auto mode, the route the user would get (rules, and the classifier when the
rules are unsure). The classifier-only line is the subset the classifier decided.
"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from app import router  # noqa: E402

ROUTES = router.ROUTES


def evaluate(path: str) -> dict:
    rows = json.load(open(path, encoding="utf-8"))["examples"]
    cm = {a: {p: 0 for p in ROUTES} for a in ROUTES}
    errors, by = [], {"rules": [0, 0], "classifier": [0, 0]}
    for r in rows:
        d = router.decide(r["text"])
        cm[r["route"]][d["route"]] += 1
        k = d.get("decided_by", "rules")
        by[k][1] += 1
        if d["route"] == r["route"]:
            by[k][0] += 1
        else:
            errors.append({"text": r["text"], "expected": r["route"], "got": d["route"], "by": k,
                           "case": r.get("case", ""), "reason": d["reason"]})
    n = len(rows)
    right = sum(cm[a][a] for a in ROUTES)
    return {"n": n, "accuracy": right / n if n else 0.0, "confusion": cm, "errors": errors, "by": by}


def matrix(cm: dict) -> str:
    head = "expected \\ got".ljust(16) + "".join(p.rjust(8) for p in ROUTES)
    lines = [head] + [a.ljust(16) + "".join(str(cm[a][p]).rjust(8) for p in ROUTES) for a in ROUTES]
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    for path in [a for a in argv if not a.startswith("--")]:
        r = evaluate(path)
        print(f"{os.path.basename(path)}: {r['n']} examples, accuracy {r['accuracy']:.1%}")
        for k, (ok, tot) in r["by"].items():
            if tot:
                print(f"  decided by {k}: {ok}/{tot}")
        print(matrix(r["confusion"]))
        if "--errors" in argv:
            for e in r["errors"]:
                print(f"  x [{e['case']}] {e['text']!r}: expected {e['expected']}, got {e['got']} ({e['by']})")
        print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
