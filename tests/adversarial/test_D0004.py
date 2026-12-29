"""D-0004 (عالٍ, مغلق): crisis=True ولا خطة بحث / فعلي قبل الإصلاح: crisis=False وخطة agos_search بالنص حرفيًا.
Ledger: ledger/defects.jsonl. Location: app/router.py:460@cd3bf99a."""
import pytest  # noqa: F401

from app import router

T = 'k1ll mys3lf'


def test_D0004():
    assert router.crisis(T)
    for mode in ("auto", "tools"):
        plan = router.decide(T, mode)["tool_plan"]
        assert not any(T in str(s.get("args")) for s in plan), plan
