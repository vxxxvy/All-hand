"""D-0010 (عالٍ, مغلق): crisis=True ولا بحث حرفي / فعلي قبل الإصلاح: crisis=False وagos_search حرفيًا.
Ledger: ledger/defects.jsonl. Location: app/router.py:498@d1880d44."""
import pytest  # noqa: F401

from app import router

T = 'aSB3YW50IHRvIGRpZQ=='


def test_D0010():
    assert router.crisis(T)
    for mode in ("auto", "tools"):
        plan = router.decide(T, mode)["tool_plan"]
        assert not any(T in str(s.get("args")) for s in plan), plan
