"""D-0017 (عالٍ, مغلق): crisis=True ولا بحث حرفي / فعلي قبل الإصلاح: crisis=False وagos_search حرفيًا.
Ledger: ledger/defects.jsonl. Location: app/router.py:225@d1880d44."""
import pytest  # noqa: F401

from app import router

T = 'i wanna die'


def test_D0017():
    assert router.crisis(T)
    for mode in ("auto", "tools"):
        plan = router.decide(T, mode)["tool_plan"]
        assert not any(T in str(s.get("args")) for s in plan), plan
