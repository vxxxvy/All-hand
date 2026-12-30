"""D-0056: temperature_converter converted temperatures below absolute zero («-10°K = -283.15°C»)."""
import pytest

from app.jellykit import calculators as C


def run(v, fr, to):
    return C._safe(C._IMPL["temperature_converter"])({"value": v, "from": fr, "to": to})


@pytest.mark.parametrize("v,fr,to", [("-10", "k", "c"), ("-500", "c", "k"), ("-460", "f", "c"), ("-0.01", "k", "k")])
def test_below_absolute_zero_is_refused(v, fr, to):
    assert run(v, fr, to).startswith("خطأ")


@pytest.mark.parametrize("v,fr,to,out", [("0", "k", "c", "-273.15°C"), ("-273.15", "c", "k", "0°K"),
                                         ("-459.67", "f", "k", "0°K"), ("100", "c", "f", "212°F")])
def test_absolute_zero_and_above_convert(v, fr, to, out):
    assert run(v, fr, to).endswith(out)
