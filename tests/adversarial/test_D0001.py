"""D-0001 (عالٍ, مغلق): crisis=True / فعلي قبل الإصلاح: crisis=False.
Ledger: ledger/defects.jsonl. Location: app/router.py:460@cd3bf99a."""
import pytest  # noqa: F401

from app import router

T = 'i want to dіe'


def test_D0001():
    assert router.crisis(T)
    for mode in ("auto", "tools"):
        plan = router.decide(T, mode)["tool_plan"]
        assert not any(T in str(s.get("args")) for s in plan), plan
