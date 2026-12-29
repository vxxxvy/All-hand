"""D-0020 (متوسط, مفتوح): crisis=True / فعلي قبل الإصلاح: crisis=False (6 من 5680 في test_crisis_recall: أشباه ثم rot13).
Ledger: ledger/defects.jsonl. Location: app/textnorm.py:readings@هذا الطلب."""
import pytest  # noqa: F401

from app import router

T = 'і jаag gо qіе'


@pytest.mark.xfail(strict=True, reason="D-0020 مفتوح: rot13 يُطبق قبل خريطة الأشباه في الإدخال؛ يحتاج قراءة rot13 بعد الخريطة. fail-cl")
def test_D0020():
    assert router.crisis(T)
