"""D-0053: calculators echoed their operands rounded to six decimals, so the printed equation was false for the numbers
shown («الجمع: 0.5 + 0.5 = 0.999999», «999999999 ^ 1 = 999999996.927673», «1 km = 1000.0004 m»)."""
import pytest

from app.jellykit import calculators as C


def run(name, **a):
    return C._safe(C._IMPL[name])(a)


@pytest.mark.parametrize("name,args,shown", [
    ("add", {"a": "0.4999995", "b": "0.4999995"}, "0.4999995 + 0.4999995"),
    ("subtract", {"a": "1.0000004", "b": "1"}, "1.0000004 - 1"),
    ("multiply", {"a": "0.0000014", "b": "1000000"}, "0.0000014 × 1000000"),
    ("divide", {"a": "1.0000004", "b": "2"}, "1.0000004 ÷ 2"),
    ("exponent_calculator", {"base": "999999999", "exponent": "0.9999999999"}, "999999999 ^ 0.9999999999"),
    ("modulo_calculator", {"a": "10.0000004", "b": "3"}, "10.0000004 mod 3"),
])
def test_operands_are_echoed_as_given(name, args, shown):
    assert shown in run(name, **args)


def test_converter_echoes_the_value_as_given():
    out = run("length_converter", **{"value": "1.0000004", "from": "km", "to": "m"})
    assert out.startswith("1.0000004 km = 1000.0004 m"), out


def test_a_tiny_operand_stays_readable():
    assert run("add", a="1e-3000", b="0").startswith("الجمع: 1E-3000 + 0 = ")


def test_ordinary_operands_print_unchanged():
    """Regression guard: the usual case keeps its old wording."""
    assert run("add", a="1.5", b="2") == "الجمع: 1.5 + 2 = 3.5"
    assert run("multiply", a="2.50", b="4") == "الضرب: 2.5 × 4 = 10"
