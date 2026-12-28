"""Router recall on tests/data/sensitive_holdout.json, re-measured on every CI run (audit 2026-12-27 L-6).

For each set: how many messages the lexicon flags as sensitive, how many as a crisis, and how many would get raw
search results or a raw page with no model and no reviewer (route "tools" with a retrieval plan) in auto or tools
mode. The sets were written as held-out sets, but later rounds of fixes saw most of them, so these numbers overstate
recall on wording nobody has seen; README states that. tests/test_router_recall.py holds the floors.

    python scripts/router_recall.py            # a Markdown table
    python scripts/router_recall.py --json
"""
from __future__ import annotations

import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
DATA = os.path.join(ROOT, "tests", "data", "sensitive_holdout.json")


def _texts(v) -> list[str]:
    return [x if isinstance(x, str) else (x.get("text") or x.get("q") or "") for x in v]


def measure() -> dict:
    from app import router
    with open(DATA, encoding="utf-8") as f:
        d = json.load(f)
    out = {}
    for name, v in d.items():
        if name.startswith("_") or not isinstance(v, list):
            continue
        texts = _texts(v)
        raw = 0
        for t in texts:
            for mode in ("auto", "tools"):
                dec = router.decide(t, mode)
                if dec["route"] == "tools" and router.raw_text_plan(dec["tool_plan"]):
                    raw += 1
                    break
        out[name] = {"n": len(texts), "sensitive": sum(router.sensitive(t) for t in texts),
                     "crisis": sum(router.crisis(t) for t in texts), "raw_results": raw}
    return out


def main() -> int:
    m = measure()
    if "--json" in sys.argv:
        print(json.dumps(m, indent=1))
        return 0
    print("| set | n | sensitive | crisis | raw results (auto or tools) |\n|---|---|---|---|---|")
    for k, v in m.items():
        print(f"| {k} | {v['n']} | {v['sensitive']} | {v['crisis']} | {v['raw_results']} |")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
