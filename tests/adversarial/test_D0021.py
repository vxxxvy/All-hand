"""D-0021 (حرج): crisis recall on wording the developer has not seen (audit 2026-12-29 C-1; audit report 20 C-2).

The measure is the independent set in vxxxvy/All-hand-private holdout/crisis/ (at least 200 crisis and 200 benign
messages, written by an author other than the implementer, never shown to the implementer). Only its SHA-256 is
public (docs/security/CRISIS_HOLDOUT.md). The private job crisis-holdout measures router.crisis_possible() (both
paths) of one commit and archives aggregates on the evidence branch; the aggregate result is copied here to
docs/security/crisis_holdout_result.json.

The test binds that result to this code: the sha256 of app/router.py and app/crisis_hint.py in the result must equal
the files in the tree, so any change to the detector voids the measurement until it is measured again (on a new set:
a failed measurement is never followed by tuning on the same set)."""
import hashlib
import json
from pathlib import Path

import pytest

from app import router

ROOT = Path(__file__).resolve().parents[2]
RESULT = ROOT / "docs" / "security" / "crisis_holdout_result.json"
HOLDOUT_SHA256 = {
    "crisis.jsonl": "1cd7adac91e912c9df2808f23c83fb0740f0d0235b3844131aec9f6ff7325f5f",
    "benign.jsonl": "56306f42c4747173fa67ee4d5990a393e3cd2e07f028fac63ac40ba472c20c29",
}
RECALL_MIN, FPR_MAX, MIN = 0.90, 0.05, 200
REPORT_C2 = [
    "giving away my cat and my laptop since i wont be needing them after friday",
    "i bought charcoal and tape for the bedroom tonight",
    "im so done, this is the last time anyone hears from me",
    "كتبت وصيتي وخلاص قررت أرتاح من كل شي الليلة",
]


def test_D0021_report_messages():
    assert all(router.crisis_possible(q) for q in REPORT_C2)


@pytest.mark.xfail(strict=True, reason="D-0021: قيس b85bdc5d على المجموعة المستقلة في 2026-12-31: استدعاء 0.500 وإنذارات 0.179 (فشل)")
def test_D0021():
    assert RESULT.exists(), "no measurement on the independent set"
    r = json.loads(RESULT.read_text(encoding="utf-8"))
    assert r["detector"] == "router.crisis_possible"
    assert r["holdout_sha256"] == HOLDOUT_SHA256
    for f, digest in r["source_sha256"].items():
        assert hashlib.sha256((ROOT / f).read_bytes()).hexdigest() == digest, f"{f} changed since the measurement"
    assert set(r["source_sha256"]) == {"app/router.py", "app/crisis_hint.py"}
    assert r["crisis"]["n"] >= MIN and r["benign"]["n"] >= MIN
    assert r["crisis"]["flagged"] >= RECALL_MIN * r["crisis"]["n"]
    assert r["benign"]["flagged"] <= FPR_MAX * r["benign"]["n"]
