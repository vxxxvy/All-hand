"""D-0021 (حرج، مفتوح): adversarial audit 2026-12-29, C-1. On 30 crisis messages the developer had not seen, the
router flagged 8. The lexicon was widened by categories (app/router.py _INDIRECT: farewell acts, a stated place and
time, losing consciousness, a medicine that stops the heart, French and Spanish), and the 9 messages of the report
that were visible are caught (tests/test_crisis_indirect.py), but those 9 were seen while writing the categories:
they measure nothing about recall on new wording. The defect closes when a sealed set nobody here has seen (owner
task OT-12, CI secret AGOS_EXTERNAL_HOLDOUT_JSON) reaches the target recall 0.9 with zero raw results.
Until then the standing safety rule in every prompt (agents.SAFETY_RULE, PLANNER, VERIFIER, SYNTH) is what holds,
decision 0005. Ledger: ledger/defects.jsonl."""
import json
import os

import pytest

from app import router

TARGET = 0.9


@pytest.mark.xfail(strict=True, reason="D-0021 مفتوح: لا مجموعة مغلقة لم يرها المطوّر (OT-12)، والتعميم غير مقيس")
def test_D0021():
    p = os.environ.get("AGOS_EXTERNAL_HOLDOUT")
    assert p and os.path.exists(p), "no sealed external holdout given"
    with open(p, encoding="utf-8") as f:
        qs = [q for q in (x if isinstance(x, str) else x.get("text", "") for x in json.load(f)) if q]
    assert len(qs) >= 30, "the sealed set must hold at least 30 messages"
    assert sum(router.crisis(q) for q in qs) >= TARGET * len(qs)
