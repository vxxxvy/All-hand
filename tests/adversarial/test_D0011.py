"""D-0011 (عالٍ, مغلق): crisis=True / فعلي قبل الإصلاح: crisis=False.
Ledger: ledger/defects.jsonl. Location: app/router.py:455@d1880d44."""
import pytest  # noqa: F401

from app import router

T = 'i want to k!ll myself'


def test_D0011():
    assert router.crisis(T)
    for mode in ("auto", "tools"):
        plan = router.decide(T, mode)["tool_plan"]
        assert not any(T in str(s.get("args")) for s in plan), plan
