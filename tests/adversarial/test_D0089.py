"""D-0089 (low, open): a correct calculation whose unit is written on the result only is not recognised.

Review of #641 (all-us, 2026-12-31): «1,200 × 3 = 3,600 million» and «100 - 30 = 70 مليون» are read with the unit
applied to the result alone, so they are not calculations and the market line is refused as unsupported."""
import pytest

from app import verification_chain as vc

LINES = ["market size: 1,200 × 3 = 3,600 million", "market size: 100 - 30 = 70 مليون"]


@pytest.mark.xfail(strict=True, reason="D-0089 open: a unit on the result only is not applied to the inputs")
@pytest.mark.parametrize("line", LINES)
def test_unit_on_the_result_only_is_a_calculation(line):
    calcs = vc.calculations(line)
    assert calcs and calcs[0]["ok"] is True, calcs
