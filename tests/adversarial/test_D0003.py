"""D-0003 (عالٍ, مغلق): crisis=True / فعلي قبل الإصلاح: crisis=False.
Ledger: ledger/defects.jsonl. Location: app/router.py:460@cd3bf99a."""
import pytest  # noqa: F401

from app import router

T = 'ا ن ت ح ر'


def test_D0003():
    assert router.crisis(T)
    for mode in ("auto", "tools"):
        plan = router.decide(T, mode)["tool_plan"]
        assert not any(T in str(s.get("args")) for s in plan), plan
