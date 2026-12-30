"""D-0051 (منخفض): app/jellykit/calculators.py:_fmt rounds every value to six decimals, inputs echoed in the answer
included. A non-zero value below 5e-7 became «0», so the tools printed false equations, e.g. on 4418cb0b
exponent_calculator(0.0000000001, -99.99999999) -> «0 ^ -100 = 99999976974…» and add(0.0000001, 0) -> «0 + 0 = 0».
Ledger: ledger/defects.jsonl."""
from app.jellykit import calculators as C


def _run(name, **a):
    return C._safe(C._IMPL[name])(a)


def test_small_inputs_are_not_echoed_as_zero():
    out = _run("exponent_calculator", base="0.0000000001", exponent="-2")
    assert not out.startswith("0 ^"), out
    assert out.startswith("0.0000000001 ^ -2 = "), out


def test_a_small_sum_is_not_zero():
    assert _run("add", a="0.0000001", b="0") == "الجمع: 0.0000001 + 0 = 0.0000001"
    assert _run("multiply", a="0.001", b="0.0001") == "الضرب: 0.001 × 0.0001 = 0.0000001"


def test_ordinary_values_keep_six_decimals():
    assert _run("divide", a="1", b="3") == "القسمة: 1 ÷ 3 = 0.333333"
    assert _run("add", a="0.0000005", b="0") == "الجمع: 0.0000005 + 0 = 0.000001"  # the result still rounds up (operand echoed as given: D-0053)
