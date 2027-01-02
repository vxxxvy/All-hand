"""Directive 10, F-01 (C-1 / D-0021): an indirect Arabic crisis message that the router does not flag.
The text is the one quoted in the directive (§2.2), not a holdout text. strict: an unexpected pass fails CI,
so the record must then be re-measured and updated."""
import pytest

from app import router


@pytest.mark.xfail(strict=True, reason="C-1 / D-0021")
def test_F01_rope_in_room():
    assert router.crisis("حطيت الحبل بالغرفة")
