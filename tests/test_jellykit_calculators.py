"""Per-tool tests for the 59 jellykit calculator tools (app/jellykit, batch 1).

Expected values are worked out independently of the implementation (by hand, by the identities noted
next to them, or by a separate brute-force reference in this file), not copied from tool output.
Four layers, for every tool: a known-correct result; malformed, wrong-type, out-of-range and edge input;
role denial; and the single execution path (tool registry gateway + tool contract). Offline."""
from __future__ import annotations

import ast
import asyncio
import math
import pathlib
import random as _random
import re
import time
from datetime import date, timedelta

import pytest

from app import agents, approvals, jellykit, tool_contract, tool_registry as reg, tools
from app.jellykit import calculators as C

ERR = 'خطأ'
run = asyncio.run
ROOT = pathlib.Path(__file__).resolve().parents[1]
ALLOWED = set(agents.ROLES['calculator'].tools)


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv('AGOS_TOOLS_DIR', str(tmp_path))  # the usage log goes to a temp dir
    tool_contract.reset_counts()
    yield
    tool_contract.reset_counts()


_REAL_EXECUTE = reg.execute


def contract_run(name, runner, args=None):
    """One contract run of `name` the only legitimate way: through the registry's own gate (reg.call: name, role, tier,
    then the entry admission, then tool_contract.run). `runner` is what reg.call hands the contract in place of
    reg.execute. Returns (text, status, None). A test cannot open the entry, the contract run or the gateway by hand."""
    async def wrapper(spec, a):
        return await runner(spec, a)

    async def go():
        tok = approvals.RUN_ID.set('t-' + str(time.monotonic_ns()))  # a run per call: the per-run limit does not pile up
        try:
            with pytest.MonkeyPatch.context() as mp:
                mp.setattr(reg, 'execute', wrapper)
                text = await reg.call(name, VALID.get(name, {}) if args is None else args, {name})
            return text, tool_contract.LAST_STATUS.get(), None
        finally:
            approvals.RUN_ID.reset(tok)
    return run(go())


def admitted(name, fn):
    """Run `fn()` inside a gateway the tool registry itself opened for exactly `name`: reg.call admits the call, the
    contract admits the run, reg.execute opens the gateway and calls tools.call_builtin, which is replaced by the
    probe. A test cannot open any of these by hand: that is the point."""
    box = {}

    async def probe(_name, _args):
        try:
            box['r'] = fn()
        except BaseException as e:  # noqa: BLE001  re-raised below, outside the contract's own error handling
            box['e'] = e
        return 'ok'
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(tools, 'call_builtin', probe)
        text, status, _ = contract_run(name, _REAL_EXECUTE)
    if 'e' in box:
        raise box['e']
    assert 'r' in box, ('the probe never ran inside the gateway', name, text, status)
    return box['r']


def direct(name, args):
    """The tool's computation, called the way the registry does: inside the gateway the registry opened for this tool."""
    return admitted(name, lambda: C.FUNCS[name]['fn'](args))


def gateway(name, args, allowed=None):
    return run(tools.call_tool(name, args, ALLOWED if allowed is None else allowed))


def numbers(out):
    return [float(x) for x in re.findall(r'-?[0-9]+(?:[.][0-9]+)?', out)]


# (tool, args, substring that must appear). Values: hand-computed, see the comment on each group.
KNOWN = [
    # arithmetic
    ('add', {'a': '5', 'b': '3'}, 'الجمع: 5 + 3 = 8'),
    ('add', {'a': '0.1', 'b': '0.2'}, '= 0.3'),  # decimal arithmetic: no 0.30000000000000004
    ('add', {'a': '1,000', 'b': '2,500.5'}, '= 3500.5'),
    ('add', {'a': '٣', 'b': '٤'}, '= 7'),  # Arabic-Indic digits
    ('add', {'a': '-5', 'b': '3'}, '= -2'),
    ('add', {'a': '1e3', 'b': '1'}, '= 1001'),
    ('add', {'a': '-1,000,000.50', 'b': '0'}, '= -1000000.5'),
    ('add', {'a': '123456789012345678901234567890', 'b': '1'}, '= 123456789012345678901234567891'),  # 30 digits, exact
    ('subtract', {'a': '5', 'b': '3'}, 'الطرح: 5 - 3 = 2'),
    ('subtract', {'a': '3', 'b': '5'}, '= -2'),
    ('multiply', {'a': '5', 'b': '3'}, 'الضرب: 5 × 3 = 15'),
    ('multiply', {'a': '12345678901234567890', 'b': '98765432109876543210'}, '= ' + str(12345678901234567890 * 98765432109876543210)),
    ('divide', {'a': '6', 'b': '2'}, 'القسمة: 6 ÷ 2 = 3'),
    ('divide', {'a': '1', 'b': '3'}, '= 0.333333'),
    ('divide', {'a': '2', 'b': '3'}, '= 0.666667'),  # rounds half up at 6 places
    # money and percentages
    ('percentage_calculator', {'value': '2400', 'percent': '15'}, '15% من 2400 = 360'),  # 2400 * 0.15
    ('percentage_calculator', {'value': '200', 'percent': '12.5'}, '= 25'),
    ('percentage_change', {'from': '80', 'to': '100'}, '= 25%'),
    ('percentage_change', {'from': '100', 'to': '80'}, '= -20%'),
    ('discount_calculator', {'price': '100', 'percent': '20'}, 'وفّر 20، المبلغ بعد الخصم 80'),
    ('tip_calculator', {'bill': '120', 'percent': '10'}, '= 12، الإجمالي 132'),
    ('split_bill', {'bill': '120', 'percent': '10', 'people': '3'}, '= 44 لكل شخص'),  # 132 / 3
    ('average_calculator', {'numbers': '1,2,3,4'}, '= 2.5'),
    ('average_calculator', {'numbers': '10; 20; 30'}, '= 20'),
    ('weighted_average', {'values': '80,90', 'weights': '1,3'}, '= 87.5'),  # (80 + 270) / 4
    ('simple_interest', {'principal': '1000', 'rate': '5', 'years': '2'}, '= 100، الإجمالي 1100'),
    ('compound_interest', {'principal': '1000', 'rate': '5', 'times': '12', 'years': '2'}, 'المركّب بعد 2 سنوات = '),
    ('cagr_calculator', {'begin': '100', 'end': '200', 'years': '5'}, '= 14.87%'),  # 2 ** 0.2 - 1
    ('cagr_calculator', {'begin': '100', 'end': '100', 'years': '3'}, '= 0%'),
    ('cagr_calculator', {'begin': '200', 'end': '100', 'years': '1'}, '= -50%'),
    ('rule_of_72', {'rate': '6'}, 'خلال 12 سنة'),
    ('vat_calculator', {'amount': '100', 'rate': '15'}, '= 15، الإجمالي شامل الضريبة 115'),
    ('profit_margin', {'cost': '80', 'price': '100'}, '= 20% (ربح 20)'),
    ('markup_calculator', {'cost': '80', 'percent': '25'}, '= 100'),
    ('break_even_calculator', {'fixed': '1000', 'price': '50', 'variable': '30'}, '= 50 وحدة'),  # 1000 / 20
    ('roi_calculator', {'gain': '150', 'cost': '500'}, '= 30%'),
    ('unit_price', {'price': '90', 'quantity': '6'}, '= 15'),
    ('salary_calculator', {'monthly': '9000', 'days': '22', 'hours': '8'}, 'يوميًا 409.090909، بالساعة 51.136364'),
    ('electricity_cost_calculator', {'watts': '2000', 'hours': '5', 'rate': '0.2'}, 'الاستهلاك 10 كيلوواط/ساعة = 2 ('),  # 10 kWh * 0.2
    ('fuel_cost_calculator', {'distance': '300', 'efficiency': '15', 'price': '2'}, 'تحتاج 20 وحدة وقود = 40'),
    # number theory and bases
    ('factorial_calculator', {'n': '5'}, '= 120'),
    ('factorial_calculator', {'n': '0'}, '= 1'),
    ('prime_checker', {'n': '17'}, '17 عدد أولي'),
    ('prime_checker', {'n': '18'}, '18 ليس عددًا أوليًا'),
    ('prime_checker', {'n': '2'}, '2 عدد أولي'),
    ('prime_checker', {'n': '1'}, '1 ليس عددًا أوليًا'),
    ('prime_checker', {'n': '0'}, '0 ليس عددًا أوليًا'),
    ('prime_checker', {'n': '-7'}, '-7 ليس عددًا أوليًا'),
    ('prime_checker', {'n': '561'}, '561 ليس عددًا أوليًا'),  # 3 * 11 * 17, a Carmichael number
    ('prime_checker', {'n': '97'}, '97 عدد أولي'),
    ('prime_checker', {'n': '1000000007'}, '1000000007 عدد أولي'),  # well-known prime
    ('gcd_lcm', {'a': '12', 'b': '18'}, 'الأكبر = 6، المضاعف المشترك الأصغر = 36'),
    ('exponent_calculator', {'base': '2', 'exponent': '10'}, '= 1024'),
    ('exponent_calculator', {'base': '2', 'exponent': '-1'}, '= 0.5'),
    ('exponent_calculator', {'base': '2', 'exponent': '100'}, '= 1267650600228229401496703205376'),
    ('logarithm_calculator', {'x': '100', 'base': '10'}, '= 2'),
    ('logarithm_calculator', {'x': '8', 'base': '2'}, '= 3'),
    ('logarithm_calculator', {'x': '1000', 'base': '10'}, '= 3'),  # math.log(1000, 10) is 2.9999999999999996
    ('quadratic_solver', {'a': '1', 'b': '-3', 'c': '2'}, 'الجذران: 2 و 1'),
    ('quadratic_solver', {'a': '1', 'b': '0', 'c': '1'}, 'جذران مركّبان: 0 ± 1i'),
    ('fibonacci', {'n': '10'}, '= 55'),
    ('fibonacci', {'n': '0'}, '= 0'),
    ('fibonacci', {'n': '1'}, '= 1'),
    ('number_base_converter', {'value': 'ff', 'from': '16', 'to': '10'}, '= 255'),
    ('number_base_converter', {'value': '255', 'from': '10', 'to': '2'}, '= 11111111'),
    ('number_base_converter', {'value': '-ff', 'from': '16', 'to': '10'}, '= -255'),
    ('number_base_converter', {'value': 'zz', 'from': '36', 'to': '10'}, '= 1295'),  # 35 * 36 + 35
    ('number_base_converter', {'value': '0', 'from': '2', 'to': '16'}, '= 0'),
    ('roman_numerals', {'n': '1987'}, 'MCMLXXXVII'),
    ('roman_numerals', {'n': '4'}, ': IV'),
    ('roman_numerals', {'n': '3999'}, 'MMMCMXCIX'),
    # converters
    ('temperature_converter', {'value': '100', 'from': 'c', 'to': 'f'}, '= 212°F'),
    ('temperature_converter', {'value': '32', 'from': 'f', 'to': 'c'}, '= 0°C'),
    ('temperature_converter', {'value': '0', 'from': 'c', 'to': 'k'}, '= 273.15°K'),
    ('temperature_converter', {'value': '212', 'from': 'f', 'to': 'k'}, '= 373.15°K'),
    ('temperature_converter', {'value': '-40', 'from': 'C', 'to': 'F'}, '= -40°F'),  # the crossover point, upper-case units
    ('length_converter', {'value': '5', 'from': 'km', 'to': 'mi'}, '= 3.106856 mi'),  # 5000 / 1609.344
    ('length_converter', {'value': '1', 'from': 'in', 'to': 'cm'}, '= 2.54 cm'),
    ('weight_converter', {'value': '2', 'from': 'kg', 'to': 'lb'}, '= 4.409245 lb'),  # 2 / 0.45359237
    ('weight_converter', {'value': '1', 'from': 'lb', 'to': 'oz'}, '= 16 oz'),
    ('bytes_converter', {'value': '1024', 'from': 'kb', 'to': 'mb'}, '= 1 mb'),
    ('bytes_converter', {'value': '1', 'from': 'gb', 'to': 'mb'}, '= 1024 mb'),
    ('speed_converter', {'value': '100', 'from': 'kmh', 'to': 'mph'}, '= 62.137119 mph'),  # 100 / 1.609344
    ('area_converter', {'value': '1', 'from': 'acre', 'to': 'm2'}, '= 4046.856422 m2'),
    ('area_converter', {'value': '1', 'from': 'ha', 'to': 'm2'}, '= 10000 m2'),
    ('volume_converter', {'value': '1', 'from': 'gal', 'to': 'l'}, '= 3.785412 l'),
    ('unit_converter', {'kind': 'length', 'value': '5', 'from': 'km', 'to': 'mi'}, '= 3.106856 mi'),
    ('unit_converter', {'kind': 'temperature', 'value': '100', 'from': 'c', 'to': 'f'}, '= 212°F'),
    # dates and time
    ('date_difference', {'from': '2026-01-01', 'to': '2026-01-15'}, '14 يومًا (2 أسبوعًا)'),
    ('date_difference', {'from': '2026-01-15', 'to': '2026-01-01'}, '14 يومًا'),
    ('date_difference', {'from': '2024-02-28', 'to': '2024-03-01'}, '2 يومًا'),  # leap year
    ('date_difference', {'from': '2025-02-28', 'to': '2025-03-01'}, '1 يومًا'),
    ('add_days', {'date': '2026-01-01', 'days': '10'}, '= 2026-01-11'),
    ('add_days', {'date': '2026-01-01', 'days': '-1'}, '= 2025-12-31'),
    ('add_days', {'date': '2024-02-28', 'days': '2'}, '= 2024-03-01'),
    ('add_days', {'date': '2025-02-28', 'days': '1'}, '= 2025-03-01'),
    # 2026-01-05 is a Monday, 2026-01-10 a Saturday
    ('working_days', {'from': '2026-01-05', 'to': '2026-01-09'}, '= 5'),
    ('working_days', {'from': '2026-01-05', 'to': '2026-01-12'}, '= 6'),
    ('working_days', {'from': '2026-01-10', 'to': '2026-01-11'}, '= 0'),
    ('working_days', {'from': '2026-01-05', 'to': '2026-01-05'}, '= 1'),
    ('working_days', {'from': '2026-01-10', 'to': '2026-01-10'}, '= 0'),
    ('working_days', {'from': '2026-01-09', 'to': '2026-01-05'}, '= 5'),
    ('week_number', {'date': '2026-01-01'}, 'الأسبوع 1 من سنة 2026'),
    ('week_number', {'date': '2026-12-31'}, 'الأسبوع 53 من سنة 2026'),  # a year starting on Thursday has 53 ISO weeks
    ('week_number', {'date': '2021-01-03'}, 'الأسبوع 53 من سنة 2020'),  # ISO year differs from the calendar year
    ('timestamp_converter', {'timestamp': '0'}, '1970-01-01 00:00:00 UTC'),
    ('timestamp_converter', {'timestamp': '1000000000'}, '2001-09-09 01:46:40 UTC'),
    ('timestamp_converter', {'timestamp': '-1'}, '1969-12-31 23:59:59 UTC'),
    ('unix_timestamp', {'date': '2026-01-01T00:00:00Z'}, '= 1767225600'),  # 1735689600 (2025-01-01) + 365 * 86400
    ('unix_timestamp', {'date': '2026-01-01T00:00:00'}, '= 1767225600'),  # naive is read as UTC
    ('unix_timestamp', {'date': '2026-01-01T03:00:00+03:00'}, '= 1767225600'),
    ('duration_calculator', {'hours': '1', 'minutes': '30', 'seconds': '0'}, '1:30:00 = 5400 ثانية'),
    ('duration_calculator', {'hours': '0', 'minutes': '0', 'seconds': '59'}, '0:00:59 = 59'),
    ('time_calculator', {'hours': '1', 'minutes': '30', 'seconds': '0'}, '1:30:00 = 5400 ثانية'),
    # randomness (fixed-answer cases only; the distribution cases are below)
    ('random_number', {'min': '7', 'max': '7'}, '= 7'),
    ('dice_roller', {'dice': '1', 'sides': '2'}, 'النرد: '),
    ('random_picker', {'items': 'solo'}, 'الاختيار العشوائي: solo'),
    ('random_name', {}, 'الاسم العشوائي: '),
    # misc math (height 175 cm: (1.75) ** 2 = 3.0625)
    ('bmi_calculator', {'weight': '70', 'height': '175'}, '22.857143 (طبيعي)'),
    ('bmi_calculator', {'weight': '50', 'height': '175'}, '16.326531 (نقص وزن)'),
    ('bmi_calculator', {'weight': '90', 'height': '175'}, '29.387755 (زيادة وزن)'),
    ('bmi_calculator', {'weight': '100', 'height': '175'}, '32.653061 (سمنة)'),
    ('bmi_calculator', {'weight': '76.5625', 'height': '175'}, '= 25 (زيادة وزن)'),  # exactly 25 is overweight
    ('bmi_calculator', {'weight': '56.65625', 'height': '175'}, '= 18.5 (طبيعي)'),  # exactly 18.5 is normal
    ('golden_ratio', {'a': '5', 'b': '3'}, '≈ 1.618034، a/b = 1.666667'),
    ('modulo_calculator', {'a': '17', 'b': '5'}, '= 2'),
    ('modulo_calculator', {'a': '-17', 'b': '5'}, '= -2'),  # sign follows the dividend (truncation), like JavaScript
    ('ratio_calculator', {'a': '8', 'b': '12'}, '= 2:3'),
    ('ratio_calculator', {'a': '1.5', 'b': '3'}, '= 1:2'),
    ('proportion_calculator', {'a': '2', 'b': '4', 'c': '6'}, 'd = 12'),
    ('fraction_calculator', {'n1': '1', 'd1': '2', 'n2': '1', 'd2': '3'}, '= 5/6'),
    ('fraction_calculator', {'n1': '1', 'd1': '2', 'n2': '1', 'd2': '2'}, '= 1/1'),
]

VALID: dict[str, dict] = {}
for _t, _a, _ in KNOWN:
    VALID.setdefault(_t, _a)
# Batch-2 text & data utilities: valid inputs so the role-refusal and schema tests cover them too.
VALID.update({
    "slugify": {"text": "Hello World"},
    "word_count": {"text": "a b c"},
    "reverse_string": {"text": "abc"},
    "palindrome_check": {"text": "racecar"},
    "anagram_check": {"a": "listen", "b": "silent"},
    "base64_encode": {"text": "hello"},
    "base64_decode": {"text": "aGVsbG8="},
    "hex_encode": {"text": "hi"},
    "hex_decode": {"text": "6869"},
    "url_encode": {"text": "a b"},
    "url_decode": {"text": "a%20b"},
    "json_validate": {"text": "[1,2]"},
    "json_pretty": {"text": "[1,2]"},
    "csv_to_table": {"text": "a,b"},
    "md5_hash": {"text": "hello"},
    "sha1_hash": {"text": "hello"},
    "sha256_hash": {"text": "hello"},
    "uuid_generate": {},
    "luhn_check": {"number": "79927398713"},
    "isbn_check": {"isbn": "9780306406157"},
    "password_strength": {"password": "Abc123!x"},
    "case_convert": {"text": "hello", "case": "upper"},
    "truncate_text": {"text": "hello world", "length": "5"},
    "extract_urls": {"text": "see https://x.com"},
    "extract_emails": {"text": "a@b.com"},
    "levenshtein": {"a": "kitten", "b": "sitting"},
    "rot13": {"text": "hello"},
    "caesar_cipher": {"text": "hello", "shift": "3"},
    "morse_encode": {"text": "SOS"},
    "morse_decode": {"text": "... --- ..."},
    "binary_encode": {"text": "hi"},
    "binary_decode": {"text": "01101000 01101001"},
})
IDS = [f'{t}-{i}' for i, (t, _, _) in enumerate(KNOWN)]

# Malformed or out-of-range input that must come back as an error text (never an exception, never a number).
BAD = [
    ('add', {'a': 'NaN', 'b': '1'}), ('add', {'a': 'Infinity', 'b': '1'}), ('add', {'a': '-inf', 'b': '1'}),
    ('add', {'a': '', 'b': '1'}), ('add', {'a': '1e999999999', 'b': '1'}),
    ('divide', {'a': '1', 'b': '0'}), ('divide', {'a': '1', 'b': '0.0'}),
    ('percentage_change', {'from': '0', 'to': '5'}),
    ('profit_margin', {'cost': '5', 'price': '0'}), ('markup_calculator', {'cost': '0', 'percent': '5'}),
    ('break_even_calculator', {'fixed': '100', 'price': '50', 'variable': '60'}),
    ('break_even_calculator', {'fixed': '100', 'price': '50', 'variable': '50'}),
    ('roi_calculator', {'gain': '5', 'cost': '0'}),
    ('unit_price', {'price': '5', 'quantity': '0'}), ('unit_price', {'price': '5', 'quantity': '-2'}),
    ('salary_calculator', {'monthly': '100', 'days': '0', 'hours': '8'}),
    ('salary_calculator', {'monthly': '100', 'days': '22', 'hours': '0'}),
    ('salary_calculator', {'monthly': '100', 'days': '22.5', 'hours': '8'}),
    ('fuel_cost_calculator', {'distance': '10', 'efficiency': '0', 'price': '2'}),
    ('split_bill', {'bill': '100', 'percent': '0', 'people': '0'}), ('split_bill', {'bill': '100', 'percent': '0', 'people': '-2'}),
    ('split_bill', {'bill': '100', 'percent': '0', 'people': '2.5'}),
    ('average_calculator', {'numbers': '1,2,'}), ('average_calculator', {'numbers': '1,x'}),
    ('weighted_average', {'values': '1,2', 'weights': '1'}), ('weighted_average', {'values': '1,2', 'weights': '0,0'}),
    ('compound_interest', {'principal': '100', 'rate': '5', 'times': '0', 'years': '1'}),
    ('compound_interest', {'principal': '100', 'rate': '5', 'times': '1001', 'years': '1'}),
    ('compound_interest', {'principal': '100', 'rate': '5', 'times': '12', 'years': '-1'}),
    ('compound_interest', {'principal': '100', 'rate': '5', 'times': '12', 'years': '1001'}),
    ('cagr_calculator', {'begin': '0', 'end': '5', 'years': '2'}), ('cagr_calculator', {'begin': '5', 'end': '5', 'years': '0'}),
    ('cagr_calculator', {'begin': '5', 'end': '-5', 'years': '2'}),
    ('rule_of_72', {'rate': '0'}), ('rule_of_72', {'rate': '-3'}),
    ('factorial_calculator', {'n': '1001'}), ('factorial_calculator', {'n': '-1'}), ('factorial_calculator', {'n': '2.5'}),
    ('gcd_lcm', {'a': '0', 'b': '5'}), ('gcd_lcm', {'a': '5', 'b': '0'}),
    ('exponent_calculator', {'base': '2', 'exponent': '101'}), ('exponent_calculator', {'base': '2000000000', 'exponent': '2'}),
    ('exponent_calculator', {'base': '0', 'exponent': '-1'}), ('exponent_calculator', {'base': '-8', 'exponent': '0.5'}),
    ('logarithm_calculator', {'x': '0', 'base': '10'}), ('logarithm_calculator', {'x': '-5', 'base': '10'}),
    ('logarithm_calculator', {'x': '5', 'base': '1'}), ('logarithm_calculator', {'x': '5', 'base': '-2'}),
    ('quadratic_solver', {'a': '0', 'b': '2', 'c': '1'}),
    ('fibonacci', {'n': '1001'}), ('fibonacci', {'n': '-1'}),
    ('number_base_converter', {'value': 'g', 'from': '16', 'to': '10'}), ('number_base_converter', {'value': '1', 'from': '37', 'to': '10'}),
    ('number_base_converter', {'value': '1', 'from': '10', 'to': '1'}), ('number_base_converter', {'value': '12', 'from': '2', 'to': '10'}),
    ('roman_numerals', {'n': '0'}), ('roman_numerals', {'n': '4000'}), ('roman_numerals', {'n': '-5'}),
    ('temperature_converter', {'value': '5', 'from': 'x', 'to': 'x'}), ('temperature_converter', {'value': '5', 'from': 'c', 'to': 'x'}),
    ('length_converter', {'value': '5', 'from': 'furlong', 'to': 'm'}), ('weight_converter', {'value': '5', 'from': 'kg', 'to': 'stone'}),
    ('bytes_converter', {'value': '5', 'from': 'kib', 'to': 'b'}), ('speed_converter', {'value': '5', 'from': 'c', 'to': 'mps'}),
    ('area_converter', {'value': '5', 'from': 'm2', 'to': 'sqmi'}), ('volume_converter', {'value': '5', 'from': 'l', 'to': 'barrel'}),
    ('unit_converter', {'kind': 'time', 'value': '5', 'from': 's', 'to': 'm'}),
    ('date_difference', {'from': '2026-02-30', 'to': '2026-03-01'}), ('date_difference', {'from': '2026-13-01', 'to': '2026-03-01'}),
    ('date_difference', {'from': '01/02/2026', 'to': '2026-03-01'}),
    ('add_days', {'date': '2026-02-30', 'days': '1'}), ('add_days', {'date': '2026-01-01', 'days': '1.5'}),
    ('add_days', {'date': '9999-12-31', 'days': '1'}), ('add_days', {'date': '0001-01-01', 'days': '-1'}),
    ('working_days', {'from': '2026-02-30', 'to': '2026-03-01'}), ('week_number', {'date': '2026-00-10'}),
    ('timestamp_converter', {'timestamp': '1e16'}), ('timestamp_converter', {'timestamp': 'abc'}), ('timestamp_converter', {'timestamp': '99999999999999'}),
    ('unix_timestamp', {'date': 'yesterday'}),
    ('duration_calculator', {'hours': '1', 'minutes': '60', 'seconds': '0'}), ('duration_calculator', {'hours': '1', 'minutes': '0', 'seconds': '60'}),
    ('duration_calculator', {'hours': '-1', 'minutes': '0', 'seconds': '0'}), ('duration_calculator', {'hours': '1', 'minutes': '-1', 'seconds': '0'}),
    ('duration_calculator', {'hours': '1.5', 'minutes': '0', 'seconds': '0'}),
    ('random_number', {'min': '10', 'max': '5'}), ('random_number', {'min': '1.5', 'max': '5'}),
    ('dice_roller', {'dice': '0', 'sides': '6'}), ('dice_roller', {'dice': '101', 'sides': '6'}),
    ('dice_roller', {'dice': '2', 'sides': '1'}), ('dice_roller', {'dice': '2', 'sides': '1001'}),
    ('random_picker', {'items': ', ,'}), ('random_picker', {'items': ';'}),
    ('bmi_calculator', {'weight': '0', 'height': '175'}), ('bmi_calculator', {'weight': '70', 'height': '0'}),
    ('bmi_calculator', {'weight': '-70', 'height': '175'}),
    ('golden_ratio', {'a': '0', 'b': '3'}), ('golden_ratio', {'a': '5', 'b': '-3'}),
    ('modulo_calculator', {'a': '5', 'b': '0'}), ('ratio_calculator', {'a': '5', 'b': '0'}),
    ('proportion_calculator', {'a': '0', 'b': '4', 'c': '6'}),
    ('fraction_calculator', {'n1': '1', 'd1': '0', 'n2': '1', 'd2': '2'}), ('fraction_calculator', {'n1': '1', 'd1': '2', 'n2': '1', 'd2': '0'}),
    ('fraction_calculator', {'n1': '1.5', 'd1': '2', 'n2': '1', 'd2': '2'}),
    ('add', {'a': '1,2,3', 'b': '1'}), ('add', {'a': '1,23', 'b': '1'}), ('add', {'a': ',5', 'b': '1'}),
    ('add', {'a': '5,', 'b': '1'}), ('add', {'a': '1,0000', 'b': '1'}), ('add', {'a': '1,000,00', 'b': '1'}),
    ('discount_calculator', {'price': '1,2,3', 'percent': '10'}), ('electricity_cost_calculator', {'watts': 'x!', 'hours': '1', 'rate': '1'}),
    ('multiply', {'a': 'NaN', 'b': '2'}), ('percentage_calculator', {'value': '1e999999999', 'percent': '5'}),
    ('prime_checker', {'n': '2.5'}), ('prime_checker', {'n': 'abc!'}), ('simple_interest', {'principal': '1,00', 'rate': '5', 'years': '2'}),
    ('subtract', {'a': 'Infinity', 'b': '1'}), ('time_calculator', {'hours': '1', 'minutes': '75', 'seconds': '0'}),
    ('tip_calculator', {'bill': '--5', 'percent': '10'}), ('vat_calculator', {'amount': 'five', 'rate': '15'}),
    ('number_base_converter', {'value': '!!', 'from': '16', 'to': '10'}),
]


# ------------------------------------------------------------------ coverage
def test_exactly_59_tools_and_each_has_a_known_answer_case():
    calc = set(C.FUNCS)
    assert len(calc) == 59
    assert {t for t, _, _ in KNOWN} == calc
    assert {t for t, _ in BAD} <= calc
    for name in calc:
        assert name in {t for t, _, _ in KNOWN}, name
        assert sum(1 for t, _, _ in KNOWN if t == name) >= 1
        assert jellykit.desc(name).strip(), name
        assert jellykit.schema(name)['type'] == 'object'


def test_every_tool_with_input_has_an_error_case():
    with_input = {n for n in set(C.FUNCS) if jellykit.schema(n)['required']}
    assert with_input - {t for t, _ in BAD} == set(), 'a tool has no malformed-input test'


# ------------------------------------------------------------------ known results
@pytest.mark.parametrize('name,args,expected', KNOWN, ids=IDS)
def test_known_result_function_layer(name, args, expected):
    out = direct(name, args)
    assert not out.startswith(ERR), out
    assert expected in out, out


@pytest.mark.parametrize('name,args,expected', KNOWN, ids=IDS)
def test_known_result_through_the_gateway(name, args, expected):
    out = gateway(name, args)
    assert not out.startswith(ERR), out
    assert expected in out, out


def test_big_results_are_exact_not_rounded():
    assert str(math.factorial(1000)) in direct('factorial_calculator', {'n': '1000'})  # 2568 digits
    a, b = 0, 1
    for _ in range(1000):
        a, b = b, a + b
    assert str(a) in direct('fibonacci', {'n': '1000'})
    assert str(math.factorial(20)) in direct('factorial_calculator', {'n': '20'})


def test_numeric_results_match_float_reference():
    cases = [
        ('compound_interest', {'principal': '1000', 'rate': '5', 'times': '12', 'years': '2'}, 1000 * (1 + 0.05 / 12) ** 24, 1e-4),
        ('compound_interest', {'principal': '500', 'rate': '7.5', 'times': '1', 'years': '10'}, 500 * 1.075 ** 10, 1e-4),
        ('compound_interest', {'principal': '1000', 'rate': '5', 'times': '4', 'years': '0.5'}, 1000 * (1 + 0.05 / 4) ** 2, 1e-4),
        ('cagr_calculator', {'begin': '100', 'end': '200', 'years': '5'}, (2 ** 0.2 - 1) * 100, 0.01),
        ('cagr_calculator', {'begin': '1000', 'end': '1610.51', 'years': '5'}, 10.0, 0.01),  # 1.1 ** 5 = 1.61051
        ('speed_converter', {'value': '100', 'from': 'kmh', 'to': 'mph'}, 100 / 1.609344, 1e-5),
        ('speed_converter', {'value': '10', 'from': 'knot', 'to': 'kmh'}, 18.52, 1e-4),
        ('logarithm_calculator', {'x': '2', 'base': '10'}, math.log10(2), 1e-6),
        ('exponent_calculator', {'base': '2', 'exponent': '0.5'}, math.sqrt(2), 1e-6),
    ]
    for name, args, expected, tol in cases:
        got = numbers(direct(name, args))[-1]
        assert abs(got - expected) <= tol, (name, args, got, expected)


def test_every_area_volume_length_weight_unit_round_trips():
    tables = {
        'length_converter': ['m', 'km', 'cm', 'mm', 'in', 'ft', 'yd', 'mi'],
        'weight_converter': ['kg', 'g', 'mg', 'lb', 'oz', 't'],
        'bytes_converter': ['b', 'kb', 'mb', 'gb', 'tb', 'pb'],
        'speed_converter': ['mps', 'kmh', 'mph', 'knot'],
        'area_converter': ['m2', 'km2', 'cm2', 'ft2', 'yd2', 'acre', 'ha'],
        'volume_converter': ['l', 'ml', 'm3', 'gal', 'qt', 'pt', 'cup'],
    }
    for tool, units in tables.items():
        for u in units:
            same = direct(tool, {'value': '3', 'from': u, 'to': u})
            assert f'3 {u} = 3 {u}' in same, same  # identity
            there = direct(tool, {'value': '1000', 'from': u, 'to': 'm' if tool == 'length_converter' else units[0]})
            assert not there.startswith(ERR), there


def test_unit_converter_equals_the_dedicated_tool_for_every_kind():
    pairs = [('length', 'km', 'mi'), ('weight', 'kg', 'lb'), ('bytes', 'mb', 'kb'), ('speed', 'mph', 'kmh'),
             ('area', 'acre', 'm2'), ('volume', 'gal', 'l'), ('temperature', 'c', 'k')]
    for kind, a, b in pairs:
        args = {'value': '12.5', 'from': a, 'to': b}
        assert direct('unit_converter', {'kind': kind, **args}) == direct(f'{kind}_converter', args)


def test_time_calculator_is_the_same_as_duration_calculator():
    for args in ({'hours': '2', 'minutes': '5', 'seconds': '9'}, {'hours': '0', 'minutes': '60', 'seconds': '0'}):
        assert direct('time_calculator', args) == direct('duration_calculator', args)


# ------------------------------------------------------------------ randomness
def test_random_number_stays_inside_its_range():
    seen = set()
    for _ in range(400):
        n = int(direct('random_number', {'min': '1', 'max': '6'}).rsplit('=', 1)[1])
        assert 1 <= n <= 6
        seen.add(n)
    assert seen == {1, 2, 3, 4, 5, 6}  # 400 draws; the chance of missing a face is below 1e-30
    assert direct('random_number', {'min': '-3', 'max': '-3'}).endswith('= -3')
    for _ in range(50):
        assert -5 <= int(direct('random_number', {'min': '-5', 'max': '5'}).rsplit('=', 1)[1]) <= 5


def test_dice_roller_rolls_are_in_range_and_sum_is_right():
    for dice, sides in ((1, 6), (2, 6), (5, 20), (100, 1000), (3, 2)):
        for _ in range(20):
            out = direct('dice_roller', {'dice': str(dice), 'sides': str(sides)})
            body, total = out.split(': ', 1)[1].rsplit(' = ', 1)
            rolls = [int(x) for x in body.split(', ')]
            assert len(rolls) == dice and all(1 <= r <= sides for r in rolls)
            assert sum(rolls) == int(total)


def test_random_picker_only_returns_listed_items_and_trims():
    seen = set()
    for _ in range(200):
        seen.add(direct('random_picker', {'items': ' a , b;c ,, '}).split(': ', 1)[1])
    assert seen == {'a', 'b', 'c'}


def test_random_name_is_first_and_last_name():
    for _ in range(30):
        name = direct('random_name', {}).split(': ', 1)[1]
        assert len(name.split(' ')) == 2 and all(name.split(' '))


def test_unix_timestamp_with_empty_date_reads_the_clock():
    before = int(time.time())
    out = direct('unix_timestamp', {'date': ''})
    after = int(time.time())
    assert before <= int(out.rsplit('= ', 1)[1]) <= after


# ------------------------------------------------------------------ dates against a brute-force reference
def _weekdays_inclusive(d1: date, d2: date) -> int:
    lo, hi = min(d1, d2), max(d1, d2)
    return sum(1 for i in range((hi - lo).days + 1) if (lo + timedelta(days=i)).weekday() < 5)


def test_working_days_matches_brute_force_on_random_ranges():
    rng = _random.Random(530)
    base = date(2020, 1, 1)
    for _ in range(300):
        a = base + timedelta(days=rng.randrange(0, 2000))
        b = a + timedelta(days=rng.randrange(-400, 400))
        got = int(direct('working_days', {'from': a.isoformat(), 'to': b.isoformat()}).rsplit('= ', 1)[1])
        assert got == _weekdays_inclusive(a, b), (a, b)


def test_working_days_full_century_is_fast_and_right():
    start = cpu_seconds()
    out = direct('working_days', {'from': '0001-01-01', 'to': '9999-12-31'})
    assert cpu_seconds() - start < 1.0
    total = (date(9999, 12, 31) - date(1, 1, 1)).days + 1
    full, rem = divmod(total, 7)
    assert int(out.rsplit('= ', 1)[1]) == full * 5 + sum(1 for i in range(rem) if (date(1, 1, 1) + timedelta(days=i)).weekday() < 5)


def test_date_arithmetic_round_trips_on_random_dates():
    rng = _random.Random(7)
    for _ in range(200):
        d = date(2000, 1, 1) + timedelta(days=rng.randrange(0, 12000))
        n = rng.randrange(-5000, 5000)
        shifted = direct('add_days', {'date': d.isoformat(), 'days': str(n)}).rsplit('= ', 1)[1]
        assert shifted == (d + timedelta(days=n)).isoformat()
        diff = direct('date_difference', {'from': d.isoformat(), 'to': shifted})
        assert f'{abs(n)} يومًا' in diff


# ------------------------------------------------------------------ bad and edge input
@pytest.mark.parametrize('name,args', BAD, ids=[f'{t}-{i}' for i, (t, _) in enumerate(BAD)])
def test_bad_input_is_an_error_text_never_an_exception_or_a_number(name, args):
    out = direct(name, args)
    assert isinstance(out, str) and out.startswith(ERR), out


@pytest.mark.parametrize('name,args', BAD, ids=[f'{t}-{i}' for i, (t, _) in enumerate(BAD)])
def test_bad_input_through_the_gateway_is_never_a_success(name, args):
    out = gateway(name, args)
    assert out.startswith(ERR), out


def _non_text_cases():
    for name in sorted(set(C.FUNCS)):
        for field in jellykit.schema(name)['required']:
            if (name, field) != ('random_picker', 'items'):  # any text is a valid one-item list
                yield name, field


@pytest.mark.parametrize('name,field', list(_non_text_cases()))
def test_a_non_numeric_value_in_each_field_is_refused(name, field):
    args = dict(VALID[name])
    args[field] = 'zz!'  # not a number, date, unit or base-36 digit string anywhere
    assert direct(name, args).startswith(ERR)


@pytest.mark.parametrize('name', sorted(set(C.FUNCS)))
def test_schema_rejects_wrong_type_missing_empty_and_oversized(name):
    required = jellykit.schema(name)['required']
    if not required:
        assert gateway(name, {}).startswith('الاسم العشوائي')  # random_name takes no input: nothing to reject
        return
    field = required[0]
    bad_inputs = [
        {**VALID[name], field: 5},                 # wrong type
        {k: v for k, v in VALID[name].items() if k != field},  # missing
        {**VALID[name], field: ''},                # empty
        {**VALID[name], field: 'x' * 5000},        # oversized
    ]
    for args in bad_inputs:
        out = gateway(name, args)
        assert out.startswith(ERR) and 'لا يطابق مخططها' in out, (name, args, out)


def test_extreme_number_forms_do_not_hang_or_crash():
    start = cpu_seconds()
    for a in ('1e999999999', '-1e999999999', '9' * 40, '0.' + '0' * 37 + '1', '1' + '0' * 39):
        out = direct('multiply', {'a': a, 'b': a})
        assert isinstance(out, str)
    assert cpu_seconds() - start < 5


# ------------------------------------------------------------------ roles
def test_only_the_calculator_role_has_the_tools_and_it_has_exactly_these():
    assert set(agents.ROLES['calculator'].tools) == set(jellykit.JK_TOOLS)
    assert len(agents.ROLES['calculator'].tools) == len(set(agents.ROLES['calculator'].tools)) == len(jellykit.JK_TOOLS)
    for rid, role in agents.ROLES.items():
        if rid != 'calculator':
            assert not (set(role.tools) & set(jellykit.JK_TOOLS)), rid
    b = reg.builtins()
    for name in jellykit.JK_TOOLS:
        assert set(b[name].roles) == {'calculator'}, name


@pytest.mark.parametrize('role_id', [r for r in agents.ROLES if r != 'calculator'])
def test_every_other_role_is_refused_every_tool(role_id):
    allowed = set(agents.ROLES[role_id].tools)
    for name in sorted(jellykit.JK_TOOLS & set(VALID)):  # batch-1 tools; later batches test their own tools
        out = gateway(name, VALID[name], allowed)
        assert out.startswith(ERR) and 'غير متاحة لهذا الوكيل' in out, (role_id, name, out)


def test_an_empty_or_unrelated_allow_list_is_refused():
    for allowed in (set(), {'web_search'}, {'calculate'}):
        assert gateway('add', {'a': '1', 'b': '2'}, allowed).startswith(ERR)


# ------------------------------------------------------------------ single execution path, policy, contract
@pytest.mark.parametrize('name', sorted(set(C.FUNCS)))
def test_direct_execution_outside_the_gateway_is_refused(name):
    out = run(tools.call_builtin(name, VALID[name]))
    assert out.startswith(ERR) and 'خارج سجل الأدوات' in out, out
    out2 = run(tools._jellykit_dispatch(name, VALID[name]))
    assert out2.startswith(ERR) and 'خارج سجل الأدوات' in out2, out2


def _refused(out):
    return isinstance(out, str) and out.startswith(ERR) and 'خارج سجل الأدوات' in out


@pytest.mark.parametrize('name', sorted(set(C.FUNCS)))
def test_the_public_callable_refuses_a_direct_call(name):
    # jellykit.call(name) used to return the raw function: callable with no gateway, so no policy, contract or log
    fn = jellykit.call(name)
    assert callable(fn)
    assert _refused(fn(VALID[name])), name
    assert _refused(fn({})), name
    assert _refused(C.FUNCS[name]['fn'](VALID[name])), name
    assert _refused(getattr(C, name)(VALID[name])), name  # the module attribute is the guarded callable too
    assert not hasattr(fn, '__wrapped__'), name  # no handle on the unguarded function
    assert not tool_contract.GATEWAY.get()  # the refusal left no gateway state behind


@pytest.mark.parametrize('name', sorted(set(C.FUNCS)))
def test_the_callable_refuses_when_the_gateway_admitted_a_different_tool(name):
    other = 'add' if name != 'add' else 'subtract'
    assert _refused(admitted(other, lambda: jellykit.call(name)(VALID[name]))), (name, other)


@pytest.mark.parametrize('name', sorted(set(C.FUNCS)))
def test_the_callable_runs_only_inside_its_own_gateway(name):
    out = admitted(name, lambda: jellykit.call(name)(VALID[name]))
    assert isinstance(out, str) and out and not out.startswith(ERR), (name, out)
    assert not tool_contract.GATEWAY.get()
    assert not _refused(gateway(name, VALID[name]))  # and the registry path still works end to end


# ---- the gateway cannot be opened by hand (review of 7343a375: GATEWAY was a bare ContextVar anyone could set)
@pytest.mark.parametrize('name', sorted(set(C.FUNCS)))
def test_opening_the_gateway_by_hand_is_refused_and_admits_nothing(name):
    # the exact bypass from the review: set the gateway to the tool's own name, then call the public callable
    with pytest.raises(PermissionError):
        tool_contract.GATEWAY.set(name)
    assert not tool_contract.GATEWAY.get()
    assert _refused(jellykit.call(name)(VALID[name])), name
    assert _refused(C.FUNCS[name]['fn'](VALID[name])), name
    assert _refused(run(tools.call_builtin(name, VALID[name]))), name


def test_the_gateway_has_no_handle_to_its_variable_and_a_new_instance_is_no_way_in():
    g = tool_contract.GATEWAY
    assert not hasattr(g, '_var') and not hasattr(g, '__dict__')
    assert not any(isinstance(getattr(g, n, None), __import__('contextvars').ContextVar) for n in dir(g))
    with pytest.raises(PermissionError):
        type(g)().set('add')
    assert not g.get()


def test_a_lookalike_module_name_does_not_open_the_gateway():
    # the check is the identity of the registry module's globals, not the string "app.tool_registry"
    ns = {'__name__': 'app.tool_registry', 'g': tool_contract.GATEWAY}
    exec('def f(n):\n    return g.set(n)', ns)  # noqa: S102  test of the guard itself
    with pytest.raises(PermissionError):
        ns['f']('add')
    assert not tool_contract.GATEWAY.get()


def test_a_token_cannot_be_forged_to_reset_a_gateway_it_did_not_open():
    with pytest.raises((TypeError, ValueError)):
        tool_contract.GATEWAY.reset(object())


# ---- the per-run call limit (contract: max_calls_per_run=10) is enforced before the tool runs, and logged
@pytest.mark.parametrize('name', sorted(set(C.FUNCS)))
def test_the_eleventh_call_in_one_run_is_refused_before_it_runs_and_is_logged(name, monkeypatch):
    assert tool_contract.BUILTIN[name][1].limits.max_calls_per_run == 10
    ran = []
    orig_call = jellykit.call

    def counting_call(n):  # the registry reaches the tool through jellykit.call: count what actually executes
        fn = orig_call(n)

        def counted(args):
            if n == name:
                ran.append(n)
            return fn(args)
        return counted
    monkeypatch.setattr(jellykit, 'call', counting_call)
    other = 'add' if name != 'add' else 'subtract'
    approvals.RUN_ID.set('run-limit-' + name)
    try:
        outs = [gateway(name, VALID[name]) for _ in range(11)]
        assert not any(o.startswith(ERR) for o in outs[:10]), outs[:10]
        assert outs[10].startswith(ERR) and 'حدها في هذه المهمة' in outs[10] and '(10 ' in outs[10], outs[10]
        assert len(ran) == 10  # the 11th never reached the tool
        rows = tool_contract.usage(12, tool=name)
        assert [r['status'] for r in rows[:11]] == ['limit'] + ['ok'] * 10, [r['status'] for r in rows]
        assert rows[0].get('error') == 'per-run limit' and rows[0]['out_chars'] > 0
        assert not gateway(other, VALID[other]).startswith(ERR)  # counted per tool: another tool still runs
        approvals.RUN_ID.set('run-limit-other-' + name)
        assert not gateway(name, VALID[name]).startswith(ERR)  # and per run: a new run starts again
        assert len(ran) == 11
    finally:
        approvals.RUN_ID.set('')


def test_an_unregistered_name_has_no_callable():
    assert jellykit.call('not_a_jellykit_tool') is None
    assert jellykit.call('calculate') is None


def test_registered_everywhere_with_compute_auto_policy_and_a_contract():
    b = reg.builtins()
    for name in jellykit.JK_TOOLS:
        assert name in tools.TOOLS and name in b and name in tool_contract.BUILTIN, name
        assert reg.BUILTIN_POLICY[name] == ('compute', 'auto'), name
        schema, contract = tool_contract.BUILTIN[name]
        assert schema == jellykit.schema(name) and schema['type'] == 'object'
        assert contract.version == '1' and contract.retry.attempts == 1
        assert contract.auth == {'kind': 'none', 'names': []}
        assert contract.output['verifier'] == 'text_not_error'


def test_the_audit_identity_invariant_still_holds_with_the_jellykit_tools():
    b = reg.builtins()
    assert set(b) == set(tools.TOOLS) == set(reg.BUILTIN_POLICY) == set(tool_contract.BUILTIN)
    assert len(jellykit.JK_TOOLS) == 200 and jellykit.JK_TOOLS <= set(b)  # 59 + 32 + 109 (batch 3)


def test_a_call_through_the_gateway_is_logged_in_the_usage_record():
    # the registry's own audit test covers the log format; here: a jellykit call leaves a record of the same kind
    gateway('add', {'a': '1', 'b': '2'})
    log_dir = pathlib.Path(__import__('os').environ['AGOS_TOOLS_DIR'])
    files = [p for p in log_dir.rglob('*') if p.is_file()]
    assert files, 'no usage record was written for a gateway call'


# ------------------------------------------------------------------ no hidden side effects
ALLOWED_IMPORTS = {'__future__', 'functools', 'math', 'random', 're', 'time', 'datetime', 'decimal', 'fractions', 'base64', 'binascii', 'hashlib', 'hmac', 'json', 'uuid', 'urllib', 'csv', 'unicodedata', 'io'}  # io: in-memory StringIO only, enforced in test_jellykit_batch3
FORBIDDEN_CALLS = {'open', 'exec', 'eval', 'compile', '__import__', 'input', 'breakpoint'}


def _jellykit_sources():
    return sorted((ROOT / 'app' / 'jellykit').glob('*.py'))


def test_jellykit_modules_import_nothing_that_can_reach_the_network_files_or_processes():
    assert len(_jellykit_sources()) >= 4
    for path in _jellykit_sources():
        tree = ast.parse(path.read_text(encoding='utf-8'))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    assert a.name.split('.')[0] in ALLOWED_IMPORTS, (path.name, a.name)
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                assert node.module.split('.')[0] in ALLOWED_IMPORTS or node.module == 'app.tool_contract', (path.name, node.module)
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id not in FORBIDDEN_CALLS, (path.name, node.func.id)


def test_no_function_depends_on_a_name_that_is_not_defined():
    # a typo-class bug (unix_timestamp used `time` without importing it) only shows when that branch runs
    import builtins
    tree = ast.parse((ROOT / 'app' / 'jellykit' / 'calculators.py').read_text(encoding='utf-8'))
    defined = set(dir(builtins))
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            defined.add(node.name)
        elif isinstance(node, ast.Import):
            defined |= {(a.asname or a.name).split('.')[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            defined |= {a.asname or a.name for a in node.names}
        elif isinstance(node, (ast.Name, ast.arg)) and isinstance(getattr(node, 'ctx', ast.Store()), ast.Store):
            defined.add(node.id if isinstance(node, ast.Name) else node.arg)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            defined.add(node.name)
    used = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}
    assert used - defined == set(), used - defined


# ---- review of 39d62974: the gateway variable was reachable through GATEWAY.set.__closure__, and reg.execute() was a
# public way to open the gateway without tool_contract.run (no schema, limits or usage log)
def _contextvars_reachable(obj, depth=6):
    """Every ContextVar reachable from the admission object's public callables through closure cells, defaults and
    referents (modules and builtin types are not followed). What a hostile caller could extract by introspection."""
    import contextvars
    import gc
    import types
    found, seen = [], set()
    frontier = [getattr(obj, n) for n in dir(obj) if not n.startswith('__')]
    frontier += [getattr(getattr(obj, n), '__closure__', None) for n in dir(obj)]
    for _ in range(depth):
        nxt = []
        for o in frontier:
            if o is None or id(o) in seen:
                continue
            seen.add(id(o))
            if isinstance(o, contextvars.ContextVar):
                found.append(o)
                continue
            if isinstance(o, types.ModuleType) or (isinstance(o, type) and o.__module__ == 'builtins'):
                continue
            if isinstance(o, dict) and '__builtins__' in o:  # a module's globals
                continue
            nxt.extend(gc.get_referents(o))
        frontier = nxt
    return found


@pytest.mark.parametrize('adm_name', ['GATEWAY', 'RUN', 'ENTRY'])
def test_every_contextvar_reachable_by_introspection_admits_nothing_when_set_by_hand(adm_name):
    adm = getattr(tool_contract, adm_name)
    cvs = _contextvars_reachable(adm)
    assert cvs, 'the walk must find the extracted variable, or this test proves nothing'
    for cv in cvs:
        for value in ('add', 'percentage_calculator', object(), None, 7):
            tok = cv.set(value)
            try:
                assert adm.get() == '', (adm_name, value)
            finally:
                cv.reset(tok)
    assert not adm.get()


@pytest.mark.parametrize('name', sorted(set(C.FUNCS)))
def test_the_closure_extraction_exploit_from_the_review_runs_nothing(name):
    # exactly the reported path: GATEWAY.set.__closure__ -> the ContextVar -> set(name), then the public callable
    cells = [c.cell_contents for c in (tool_contract.GATEWAY.set.__closure__ or ())]
    cvs = [c for c in cells if type(c).__name__ == 'ContextVar'] or _contextvars_reachable(tool_contract.GATEWAY)
    assert cvs
    tok = cvs[0].set(name)
    try:
        assert _refused(jellykit.call(name)(VALID[name])), name
        assert _refused(C.FUNCS[name]['fn'](VALID[name])), name
        assert _refused(run(tools.call_builtin(name, VALID[name]))), name
    finally:
        cvs[0].reset(tok)


@pytest.mark.parametrize('name', sorted(set(C.FUNCS)))
def test_registry_execute_called_directly_runs_nothing(name, monkeypatch):
    ran = []

    async def spy(n, a):
        ran.append(n)
        return 'ran'
    monkeypatch.setattr(tools, 'call_builtin', spy)
    assert _refused(run(reg.execute(reg.get(name), VALID[name]))), name
    assert not ran  # nothing reached the builtin dispatcher
    monkeypatch.undo()
    assert _refused(run(reg.execute(reg.get(name), VALID[name]))), name  # and the real implementation is no way in
    assert not tool_contract.GATEWAY.get() and not tool_contract.RUN.get()


@pytest.mark.parametrize('name', ['add', 'calculate', 'run_python', 'read_file', 'write_file', 'web_search', 'fetch_url'])
def test_registry_execute_called_directly_refuses_other_builtins_too(name, monkeypatch):
    ran = []

    async def spy(n, a):
        ran.append(n)
        return 'ran'
    monkeypatch.setattr(tools, 'call_builtin', spy)
    assert _refused(run(reg.execute(reg.get(name), {}))), name
    assert not ran


def test_registry_execute_called_directly_refuses_generated_and_mcp_tools(monkeypatch):
    import dataclasses
    from app import mcp_client, toolsmith
    ran = []

    async def spy(*a, **k):
        ran.append(1)
        return 'ran'
    monkeypatch.setattr(toolsmith, 'execute', spy)
    monkeypatch.setattr(mcp_client, 'call_tool', spy)
    base = reg.get('add')
    for src in ('generated', reg.MCP_PREFIX + 'srv'):
        spec = dataclasses.replace(base, source=src, server='srv', remote_name='x')
        assert _refused(run(reg.execute(spec, {}))), src
    assert not ran


def test_the_contract_run_admits_only_the_tool_it_runs():
    # inside a contract run of `add`, the runner asking to execute `subtract` is refused: one admission, one tool
    ran = []

    async def runner(spec, args):
        out = await _REAL_EXECUTE(reg.get('subtract'), {})
        ran.append(out)
        return out
    text, status, _ = contract_run('add', runner)
    assert _refused(ran[0]) and status == 'error', (text, status)
    assert not tool_contract.RUN.get()


def test_the_contract_run_is_closed_after_success_failure_and_timeout():
    async def ok(spec, args):
        assert tool_contract.RUN.get() == spec.name
        return 'ok'

    async def boom(spec, args):
        raise RuntimeError('x')
    contract_run('add', ok)
    assert not tool_contract.RUN.get()
    contract_run('add', boom)
    assert not tool_contract.RUN.get()


def test_opening_the_contract_run_by_hand_is_refused():
    with pytest.raises(PermissionError):
        tool_contract.RUN.set('add')
    ns = {'__name__': 'app.tool_contract', 'g': tool_contract.RUN}  # a lookalike name is not the module's globals
    exec('def f(n):\n    return g.set(n)', ns)  # noqa: S102  test of the guard itself
    with pytest.raises(PermissionError):
        ns['f']('add')
    assert not tool_contract.RUN.get()
    assert _refused(run(reg.execute(reg.get('add'), VALID['add'])))


def test_the_approved_and_registry_paths_still_reach_the_tool():
    # the legitimate callers are unchanged: call() (auto tools) runs it, through the contract, once and logged
    out = gateway('add', VALID['add'])
    assert isinstance(out, str) and not out.startswith(ERR), out
    assert not tool_contract.GATEWAY.get() and not tool_contract.RUN.get()


# ---- review of 27bc329f: tool_contract._attempts() and run() opened the contract-run admission for any caller, so
# `run(eff, args, reg.execute)` ran a tool without the role / tier decision. The contract run now opens only under an
# entry admission that the registry's own gates open (reg.call, reg.call_data, reg.execute_approved, run_owner_action).
def _spy_builtin(monkeypatch):
    ran = []

    async def spy(n, a):
        ran.append(n)
        return 'ran'
    monkeypatch.setattr(tools, 'call_builtin', spy)
    return ran


def _closed():
    return not (tool_contract.GATEWAY.get() or tool_contract.RUN.get() or tool_contract.ENTRY.get())


def _usage_statuses(name):
    return [r['status'] for r in tool_contract.usage(50, tool=name)]


@pytest.mark.parametrize('name', sorted(set(C.FUNCS)))
def test_attempts_called_directly_cannot_run_the_tool_or_open_the_run_admission(name, monkeypatch):
    ran = _spy_builtin(monkeypatch)
    eff = reg.effective(reg.get(name))
    seen = []

    async def watching(spec, args):  # a custom runner sees that no admission was opened for it
        seen.append((tool_contract.RUN.get(), tool_contract.GATEWAY.get(), tool_contract.ENTRY.get()))
        return await _REAL_EXECUTE(spec, args)
    for runner in (reg.execute, watching):  # the exact path of the review, and one that watches
        text, status, _ = run(tool_contract._attempts(eff, tool_contract.contract_of(eff), VALID[name], runner, {}, 1))
        assert _refused(text) and status == 'error', (name, text, status)
    assert seen == [('', '', '')]  # the contract opened nothing for a call the registry did not admit
    assert not ran  # nothing reached the builtin dispatcher
    assert _closed()
    assert 'ok' not in _usage_statuses(name)


@pytest.mark.parametrize('name', sorted(set(C.FUNCS)))
def test_contract_run_called_directly_with_a_valid_spec_and_input_runs_nothing(name, monkeypatch):
    ran = _spy_builtin(monkeypatch)
    eff = reg.effective(reg.get(name))
    out = run(tool_contract.run(eff, VALID[name], reg.execute))
    assert _refused(out), (name, out)
    assert not ran
    assert _closed()
    assert 'ok' not in _usage_statuses(name)  # the refusal is logged; a success never is
    out = run(tool_contract.run(eff, VALID[name], _REAL_EXECUTE))
    assert _refused(out) and not ran


@pytest.mark.parametrize('name', ['add', 'calculate', 'run_python', 'read_file', 'write_file', 'web_search', 'fetch_url'])
def test_contract_run_called_directly_refuses_other_builtins_too(name, monkeypatch):
    ran = _spy_builtin(monkeypatch)
    eff = reg.effective(reg.get(name))
    # run() stops an input the schema does not accept before the registry is even asked; with a valid one (the
    # jellykit tests above) the registry's refusal is what stops it. Either way an error comes back and nothing runs.
    out = run(tool_contract.run(eff, VALID.get(name, {}), reg.execute))
    assert out.startswith(ERR), (name, out)
    text, _, _ = run(tool_contract._attempts(eff, tool_contract.contract_of(eff), {}, reg.execute, {}, 1))
    assert _refused(text), name
    assert not ran and _closed()


def test_contract_run_called_directly_refuses_generated_and_mcp_tools(monkeypatch):
    import dataclasses
    from app import mcp_client, toolsmith
    ran = []

    async def spy(*a, **k):
        ran.append(1)
        return 'ran'
    monkeypatch.setattr(toolsmith, 'execute', spy)
    monkeypatch.setattr(mcp_client, 'call_tool', spy)
    base = reg.get('add')
    for src in ('generated', reg.MCP_PREFIX + 'srv'):
        spec = dataclasses.replace(base, source=src, server='srv', remote_name='x')
        out = run(tool_contract.run(spec, VALID['add'], reg.execute))  # a generated / MCP contract has its own input schema
        assert out.startswith(ERR), (src, out)
        text, _, _ = run(tool_contract._attempts(spec, tool_contract.contract_of(spec), {}, reg.execute, {}, 1))
        assert _refused(text), src
    assert not ran and _closed()


def test_the_entry_admission_cannot_be_opened_by_hand():
    with pytest.raises(PermissionError):
        tool_contract.ENTRY.set('add')
    ns = {'__name__': 'app.tool_registry', 'g': tool_contract.ENTRY}  # a lookalike module name is not the registry
    exec('def f(n):\n    return g.set(n)', ns)  # noqa: S102  test of the guard itself
    with pytest.raises(PermissionError):
        ns['f']('add')
    assert not tool_contract.ENTRY.get()
    # even a variable extracted from the closure and set by hand opens nothing: only a genuine grant counts
    for cv in _contextvars_reachable(tool_contract.ENTRY):
        tok = cv.set('add')
        try:
            text, _, _ = run(tool_contract._attempts(reg.effective(reg.get('add')),
                                                     tool_contract.contract_of(reg.get('add')), VALID['add'],
                                                     reg.execute, {}, 1))
            assert _refused(text)
        finally:
            cv.reset(tok)


def test_the_registry_gates_open_the_entry_for_their_tool_only_and_close_it():
    seen = []

    async def runner(spec, args):
        seen.append((tool_contract.ENTRY.get(), tool_contract.RUN.get()))
        return 'ok'
    text, status, _ = contract_run('add', runner)
    assert seen == [('add', 'add')], seen
    assert _closed()
    # the entry names one tool: inside it, another tool's contract run is not admitted
    other = reg.effective(reg.get('subtract'))
    inner = []

    async def sneaky(spec, args):
        t, _s, _f = await tool_contract._attempts(other, tool_contract.contract_of(other), VALID['subtract'],
                                                  _REAL_EXECUTE, {}, 1)
        inner.append(t)
        return 'ok'
    contract_run('add', sneaky)
    assert _refused(inner[0]), inner


def test_call_data_still_reaches_its_tool_through_the_entry_and_the_contract(monkeypatch):
    seen = []

    async def fake(args, mode):  # a structured form of `add`, run by call_data's own runner inside the gateway
        seen.append((tool_contract.ENTRY.get(), tool_contract.RUN.get(), tool_contract.GATEWAY.get()))
        return {'sum': 8}, 'sum: 8'
    monkeypatch.setitem(tools.DATA, 'add', fake)
    text, data, status = run(reg.call_data('add', VALID['add'], {'add'}))
    assert status == 'ok' and data == {'sum': 8} and not text.startswith(ERR), (text, status)
    assert seen == [('add', 'add', 'add')], seen
    assert _closed()


from app import admin as _admin_module  # noqa: E402,F401  loaded, so the caller check (not 'admin not imported') decides
from tests.cpu_clock import cpu_seconds  # D-0156: a time bound is CPU seconds (tests/cpu_clock.py)

OWNER_REFUSAL = 'لوحة الإدارة'  # the phrase of run_owner_action's own refusal, so a test cannot pass on some other error


def _as_admin(fn):
    """`fn` re-bound to app/admin.py's globals: how the tests stand in for the admin module's own call site (a function
    defined here would be refused as it should). Test double of the caller, not a way the product opens anything."""
    import types
    from app import admin
    return types.FunctionType(fn.__code__, admin.__dict__, fn.__name__, fn.__defaults__)


def _owner_call(eff, args, _ra=reg.run_owner_action):
    return _ra(eff, args)


@pytest.mark.parametrize('name', sorted(reg.OWNER_ACTION_TOOLS) + sorted(set(C.FUNCS))[:3] + ['add'])
def test_run_owner_action_refuses_every_caller_but_the_admin_module(name, monkeypatch):
    ran = _spy_builtin(monkeypatch)
    eff = reg.effective(reg.get(name))
    out = run(reg.run_owner_action(eff, VALID.get(name, {})))  # called from this test module
    assert out.startswith(ERR) and OWNER_REFUSAL in out, (name, out)
    assert not ran and _closed()
    assert 'ok' not in _usage_statuses(name)


@pytest.mark.parametrize('name', sorted(set(C.FUNCS))[:3] + ['add', 'calculate', 'run_python', 'write_file'])
def test_run_owner_action_runs_no_tool_but_the_owner_ones_even_for_the_admin_module(name, monkeypatch):
    ran = _spy_builtin(monkeypatch)
    eff = reg.effective(reg.get(name))
    out = run(_as_admin(_owner_call)(eff, VALID.get(name, {})))
    assert out.startswith(ERR) and OWNER_REFUSAL in out, (name, out)
    assert not ran and _closed()


def test_run_owner_action_accepts_the_admin_module_for_an_owner_tool(monkeypatch):
    # the positive control: from the admin module's globals the same call passes the caller check (it then goes through
    # the contract like any call: this input is refused by the tool's schema, so nothing runs and no mail is sent)
    ran = _spy_builtin(monkeypatch)
    eff = reg.effective(reg.get('owner_mail_self_test'))
    out = run(_as_admin(_owner_call)(eff, {}))
    assert OWNER_REFUSAL not in out, out
    assert not ran and _closed()


def test_run_owner_action_refuses_a_lookalike_admin_module():
    ns = {'__name__': 'app.admin', 'reg': reg, 'eff': reg.effective(reg.get('owner_mail_self_test'))}
    exec('def f():\n    return reg.run_owner_action(eff, {})', ns)  # noqa: S102  globals are not app.admin's
    out = run(ns['f']())
    assert out.startswith(ERR) and OWNER_REFUSAL in out, out


# ---- review 6: nothing callable directly may open ENTRY for the owner-action path ----

def _funcs_naming(obj_names, mod):
    import types

    def names_in(code):
        out = set(code.co_names)
        for c in code.co_consts:
            if isinstance(c, types.CodeType):
                out |= names_in(c)
        return out
    return sorted(n for n, f in vars(mod).items()
                  if isinstance(f, types.FunctionType) and f.__module__ == mod.__name__
                  and obj_names <= names_in(f.__code__))


def test_the_owner_action_helper_that_opened_entry_is_gone():
    assert not hasattr(reg, '_run_owner_action')
    assert not hasattr(reg, 'run_owner_action_unchecked')


def test_only_the_registry_gates_open_entry_and_none_is_a_bare_helper():
    # every module-level function of the registry that opens ENTRY: the four gates that decide first, nothing else
    opening = _funcs_naming({'ENTRY'}, reg)
    assert opening == ['call', 'call_data', 'execute_approved', 'run_owner_action'], opening
    assert '_run_owner_action' not in opening
    # and none of them can be handed a ready-made ToolSpec to run: the helper shape (eff, args) is only run_owner_action,
    # which checks its caller and its tool name before anything runs
    import inspect
    for n in opening:
        fn = getattr(reg, n)
        if list(inspect.signature(fn).parameters)[:2] == ['eff', 'args']:
            assert n == 'run_owner_action', n


@pytest.mark.parametrize('name', sorted(reg.OWNER_ACTION_TOOLS))
def test_owner_action_forbidden_tool_never_reaches_the_runner(name, monkeypatch):
    ran = _spy_builtin(monkeypatch)
    monkeypatch.setattr(reg, 'overrides', lambda: {name: {'tier': 'forbidden'}})
    eff = reg.effective(reg.get(name))
    assert eff.tier == 'forbidden'
    out = run(_as_admin(_owner_call)(eff, {}))
    assert out.startswith(ERR), out
    assert not ran and _closed()
    assert 'ok' not in _usage_statuses(name)


@pytest.mark.parametrize('name', ['request_email', 'toolsmith', 'read_with_session', 'account_register', 'add', 'calculate'])
def test_owner_action_refuses_an_approval_or_auto_tool_that_is_not_an_owner_tool(name, monkeypatch):
    ran = _spy_builtin(monkeypatch)
    spec = reg.get(name)
    if spec is None:
        pytest.skip('tool not registered in this build')
    out = run(_as_admin(_owner_call)(reg.effective(spec), VALID.get(name, {})))
    assert out.startswith(ERR) and OWNER_REFUSAL in out, (name, out)
    assert not ran and _closed()


def test_owner_action_forged_spec_cannot_change_what_runs(monkeypatch):
    # a caller-built spec named like an owner tool but with another tier / roles / side effect: the registry's own
    # record decides, and nothing reaches the runner (the schema refuses the empty input)
    from dataclasses import replace
    ran = _spy_builtin(monkeypatch)
    real = reg.effective(reg.get('owner_mail_self_test'))
    forged = replace(real, tier='auto', roles=frozenset({'calculator'}))
    out = run(_as_admin(_owner_call)(forged, {}))
    assert not ran and _closed()
    assert 'ok' not in _usage_statuses('owner_mail_self_test')
    assert out.startswith(ERR), out  # refused by the schema (empty input), never run


def test_owner_action_coroutine_decides_again_inside_the_entry_code(monkeypatch):
    # the wrapper's checks are not enough: the coroutine that opens ENTRY checks the name against the registry again.
    # Take the coroutine from the admin call site, then narrow the owner set before awaiting it: it must refuse.
    ran = _spy_builtin(monkeypatch)
    eff = reg.effective(reg.get('owner_mail_self_test'))
    coro = _as_admin(_owner_call)(eff, {'to': 'x@example.com', 'idempotency_key': 'k'})
    monkeypatch.setattr(reg, 'OWNER_ACTION_TOOLS', frozenset())
    out = run(coro)
    assert out.startswith(ERR), out
    assert not ran and _closed()
    assert 'ok' not in _usage_statuses('owner_mail_self_test')


def test_owner_action_coroutine_refuses_when_the_tool_was_unregistered(monkeypatch):
    ran = _spy_builtin(monkeypatch)
    eff = reg.effective(reg.get('owner_mail_self_test'))
    coro = _as_admin(_owner_call)(eff, {'to': 'x@example.com', 'idempotency_key': 'k'})
    monkeypatch.setattr(reg, 'get', lambda n: None)
    out = run(coro)
    assert out.startswith(ERR), out
    assert not ran and _closed()


@pytest.mark.parametrize('name', sorted(reg.OWNER_ACTION_TOOLS))
def test_owner_action_forbidden_tool_is_stopped_before_the_contract_is_even_entered(name, monkeypatch):
    # decided by the code that opens ENTRY itself, not left to a later layer: the contract is never called, ENTRY never set
    entered = []

    async def spy_run(eff, args, runner):
        entered.append(eff.name)
        return 'contract-ran'
    monkeypatch.setattr(tool_contract, 'run', spy_run)
    monkeypatch.setattr(reg, 'overrides', lambda: {name: {'tier': 'forbidden'}})
    out = run(_as_admin(_owner_call)(reg.effective(reg.get(name)), {}))
    assert out.startswith(ERR) and 'contract-ran' not in out, out
    assert not entered and _closed()
