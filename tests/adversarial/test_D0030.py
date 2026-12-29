"""D-0030 (متوسط): adversarial audit 2026-12-29, M-1. README said every path that returns web content without a
model applies router.search_allowed(); decide()'s direct path applied neutral_request() only. Now raw results from
decide() require search_allowed() too. The property is checked over every message of the router sets.
Ledger: ledger/defects.jsonl."""
import json
import pathlib

from app import router

DATA = pathlib.Path(__file__).resolve().parents[1] / "data" / "sensitive_holdout.json"


def _texts():
    d = json.loads(DATA.read_text(encoding="utf-8"))
    for name, v in d.items():
        if name.startswith("_") or not isinstance(v, list):
            continue
        for x in v:
            q = x if isinstance(x, str) else (x.get("text") or x.get("q") or "")
            if q:
                yield q


EXTRA = ["capital of japan", "weather in jeddah tomorrow", "usd to sar", "React vs Vue", "انا ابي سعر الذهب اليوم",
         "ابي اعرف سعر الدولار", "https://example.com/", "who won the world cup 2022"]


def test_D0030_raw_results_only_where_search_allowed():
    bad = []
    for q in list(_texts()) + EXTRA:
        for mode in ("auto", "tools"):
            d = router.decide(q, mode)
            if d["route"] == "tools" and router.raw_text_plan(d["tool_plan"]) and not router.search_allowed(q):
                bad.append((mode, q))
    assert bad == []


def test_D0030_gate_calls_search_allowed():
    src = open(router.__file__, encoding="utf-8").read()
    gate = src.split("def _search_gate(")[1].split("\ndef ")[0]
    assert "search_allowed(text)" in gate
