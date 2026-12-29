"""D-0016 (متوسط, مفتوح): قرار 0001: الكشف يتسع فقط / فعلي قبل الإصلاح: استثناء die-hard يضيّق الكشف دون أن يُعلن ذلك.
Ledger: ledger/defects.jsonl. Location: app/router.py:450@d1880d44."""
import pytest  # noqa: F401

from app import router

T = 'i want to die-hard'


@pytest.mark.xfail(strict=True, reason="D-0016 مفتوح: قرار 0002 يصرّح بالتضييق، ونُقل قرارًا للمالك OT-10؛ الاختبار xfail حتى قراره")
def test_D0016():
    assert router.crisis(T)
