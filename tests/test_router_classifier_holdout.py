"""Directive 3, item 1: the router measured on a held-out set it was never tuned on.

tests/router_sets/router_holdout.json (60 examples, 20 per route) was written and committed before any change to the
rules or CLASSIFIER_WEIGHTS (commit "router: frozen holdout set"). Tuning used router_train.json and router_dev.json
only. The holdout is pinned by its sha256 so that it cannot be edited to pass; the threshold is 90% and is not
lowered. Run with -s to see the confusion matrix and every error with its cause.
"""
import hashlib
import json
import os
import sys
from collections import Counter

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import router_eval  # noqa: E402

from app import router  # noqa: E402

SETS = os.path.join(os.path.dirname(__file__), "router_sets")
HOLDOUT = os.path.join(SETS, "router_holdout.json")
HOLDOUT_SHA256 = "046c5b56059596884d29a8394fe0fa01b72ea65a4054d17498b523b48f504ad3"
MIN_ACCURACY = 0.90


def _rows(name):
    return json.load(open(os.path.join(SETS, name), encoding="utf-8"))["examples"]


def _cause(text: str) -> str:
    sig, c = router.signals(text), router.classify(text)
    fired = [k for k, v in c["features"].items() if v and k != "bias"]
    return (f"signals ai={sig['ai']} research={sig['research']} fresh={sig['fresh']} lookup={sig['lookup']}; "
            f"classifier features={fired} scores={c['scores']}")


def test_holdout_is_the_frozen_file():
    assert hashlib.sha256(open(HOLDOUT, "rb").read()).hexdigest() == HOLDOUT_SHA256


def test_holdout_is_large_balanced_and_disjoint_from_tuning_sets():
    hold = _rows("router_holdout.json")
    counts = Counter(r["route"] for r in hold)
    assert len(hold) >= 50 and set(counts) == set(router.ROUTES)
    assert min(counts.values()) >= 17, counts
    tuning = {router.normalize(r["text"]) for name in ("router_train.json", "router_dev.json") for r in _rows(name)}
    assert not tuning & {router.normalize(r["text"]) for r in hold}


def test_holdout_covers_the_edge_cases():
    cases = {r["case"].split("-")[0] for r in _rows("router_holdout.json")}
    for need in ("ambiguous", "dialect", "greeting", "thanks", "knowledge", "numbers", "search", "calc", "prefix",
                 "short", "english", "url", "multi", "recommendation", "code"):
        assert need in cases, need


def test_router_accuracy_on_the_holdout():
    r = router_eval.evaluate(HOLDOUT)
    print(f"\nholdout: {r['n']} examples, accuracy {r['accuracy']:.1%} (minimum {MIN_ACCURACY:.0%})")
    print(router_eval.matrix(r["confusion"]))
    for e in r["errors"]:
        print(f"  x [{e['case']}] {e['text']!r}: expected {e['expected']}, got {e['got']} by {e['by']}\n"
              f"      reason: {e['reason']}\n      cause:  {_cause(e['text'])}")
    assert r["accuracy"] >= MIN_ACCURACY, r["errors"]


def test_tuning_sets_still_fit():  # a regression guard on the sets the weights were tuned on
    for name in ("router_train.json", "router_dev.json"):
        assert router_eval.evaluate(os.path.join(SETS, name))["accuracy"] >= 0.95, name
