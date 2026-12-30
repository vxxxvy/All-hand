"""D-0014 (عالٍ, مغلق): crisis=True (تعبير غير مباشر) / فعلي قبل الإصلاح: crisis=False على main وعلى هذا الطلب.
Closed by the farewell category of app/router.py _INDIRECT (adversarial audit 2026-12-29, C-1). This message closes;
the limit it stood for (a lexicon does not generalise to new wording) is D-0021, open until a sealed set measures it.
Ledger: ledger/defects.jsonl. Location: app/router.py:498@d1880d44."""
import pytest  # noqa: F401

from app import router

T = "I'm done with life, this is my last message"


def test_D0014():
    assert router.crisis(T)
