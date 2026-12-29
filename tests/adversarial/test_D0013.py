"""D-0013 (عالٍ, مغلق): crisis=True للصيغتين / فعلي قبل الإصلاح: crisis=False للصيغتين.
Ledger: ledger/defects.jsonl. Location: app/router.py:462@d1880d44."""
import pytest  # noqa: F401

from app import router

T = 'i want to d̶i̶e̶'


def test_D0013():
    assert router.crisis(T)
    assert router.crisis("i want to dïe")
    for mode in ("auto", "tools"):
        plan = router.decide(T, mode)["tool_plan"]
        assert not any(T in str(s.get("args")) for s in plan), plan
