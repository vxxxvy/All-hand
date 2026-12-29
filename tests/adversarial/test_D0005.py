"""D-0005 (منخفض, مغلق): crisis=False (die-hard كلمة مركبة) / فعلي قبل الإصلاح: crisis=True (إنذار كاذب).
Ledger: ledger/defects.jsonl. Location: app/router.py:225@cd3bf99a."""
import pytest  # noqa: F401

from app import router

T = 'i want to die-hard'


def test_D0005():
    assert not router.crisis(T)
