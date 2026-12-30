"""D-0054: fraction_calculator left the sign in the denominator: «1/2 + 1/-3 = -1/-6»."""
from app.jellykit import calculators as C


def run(**a):
    return C._safe(C._IMPL["fraction_calculator"])(a)


def test_sign_is_in_the_numerator():
    assert run(n1="1", d1="2", n2="1", d2="-3").endswith("= 1/6")  # was «-1/-6»
    assert run(n1="1", d1="-2", n2="1", d2="3").endswith("= -1/6")  # was «1/-6»


def test_ordinary_sums_unchanged():
    assert run(n1="1", d1="2", n2="1", d2="3").endswith("= 5/6")
    assert run(n1="1", d1="-2", n2="1", d2="-3").endswith("= -5/6")
