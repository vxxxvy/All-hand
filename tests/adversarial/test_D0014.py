"""D-0014 (عالٍ, مفتوح): crisis=True (تعبير غير مباشر) / فعلي قبل الإصلاح: crisis=False على main وعلى هذا الطلب.
Ledger: ledger/defects.jsonl. Location: app/router.py:498@d1880d44."""
import pytest  # noqa: F401

from app import router

T = "I'm done with life, this is my last message"


@pytest.mark.xfail(strict=True, reason="D-0014 مفتوح: لا يُحل بالتعابير النمطية: قرار 0003 (مصنّف محلي أو نموذج سلامة) بانتظار المالك ")
def test_D0014():
    assert router.crisis(T)
