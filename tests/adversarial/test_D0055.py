"""D-0055: speed_converter used 15-digit truncations of 1/3.6 and 1852/3600, wrong in the printed decimals for large
values: 1e15 km/h showed 277777777777778 m/s instead of 277777777777777.777778."""
from decimal import Decimal

from app.jellykit import calculators as C


def run(v, fr, to):
    return C._safe(C._IMPL["speed_converter"])({"value": v, "from": fr, "to": to})


def test_kmh_is_exactly_a_thirty_sixth_of_ten():
    assert run("1000000000000000", "kmh", "mps").endswith("= 277777777777777.777778 mps")


def test_knot_is_exactly_1852_metres_an_hour():
    assert run("1000000000000000", "knot", "mps").endswith("= 514444444444444.444444 mps")
    assert run("36", "kmh", "mps").endswith("= 10 mps")


def test_round_trip_is_exact():
    out = run("1000000000000", "mps", "kmh")
    assert out.endswith("= 3600000000000 kmh"), out
