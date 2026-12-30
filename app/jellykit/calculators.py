"""Pure-compute calculator tools (batch 1: the Jellykit calculator cluster).

Every function here is dependency-light (stdlib + decimal) and
never touches the network, files or external services (random_* use the non-cryptographic random module; unix_timestamp with an empty date reads the clock): side-effect class
``compute``, tier ``auto``. Each returns plain text; failures start with
«خطأ» (the contract treats those as failures).
"""
from __future__ import annotations

import functools
import math
import random
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
from fractions import Fraction

MAX_IN = 2000  # the contract also caps inputs; these functions defend too


def _clip(s: str, n: int = 6000) -> str:
    s = str(s).strip()
    return s if len(s) <= n else s[:n] + "..."


def _ungroup(v) -> str:
    """Strip thousands separators, but only well-formed ones: 1,000 and 2,500.5 are numbers; 1,2,3 and 1,00 are not."""
    s = str(v).strip().replace("٬", ",")
    if "," not in s:
        return s
    head, dot, frac = s.partition(".")
    parts = head.split(",")
    first = parts[0].lstrip("+-")
    if not (1 <= len(first) <= 3 and first.isdigit() and all(len(x) == 3 and x.isdigit() for x in parts[1:])):
        raise ValueError(f"صيغة الفواصل غير صالحة في الرقم: {v!r}")
    return head.replace(",", "") + dot + frac


def _num(v, what: str = "قيمة") -> Decimal:
    try:
        d = Decimal(_ungroup(v))
    except (InvalidOperation, ValueError, AttributeError):
        raise ValueError(f"{what} يجب أن يكون رقمًا: {v!r}")
    if not d.is_finite():
        raise ValueError(f"{what} يجب أن يكون رقمًا منتهيًا: {v!r}")
    return d


def _int(v, what: str = "قيمة") -> int:
    d = _num(v, what)
    if d != d.to_integral_value():
        raise ValueError(f"{what} يجب أن يكون عددًا صحيحًا: {v!r}")
    return int(d)


def _fmt(d: Decimal, places: int | None = None) -> str:
    if places is None:
        places = 6
        # D-0051: a non-zero value below half a millionth printed as «0», so a tool printed false equations
        # («0.0000001 + 0 = 0», «0 ^ -100 = …»): such a value keeps six significant digits instead
        if d.is_finite() and d != 0 and abs(d) < Decimal("0.0000005"):
            places = min(-d.adjusted() + 5, 4000)
    with localcontext() as ctx:
        ctx.prec = 5000  # exact digits for big results (factorial(1000) has 2568 digits)
        q = d.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
    s = format(q, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    if s in ("", "-0"):
        s = "0"
    return s


def _in(d: Decimal) -> str:
    """An operand echoed back exactly as given. D-0053: operands went through _fmt (six decimals), so a tool printed
    equations that are false for the shown numbers («0.5 + 0.5 = 0.999999», «999999999 ^ 1 = 999999996.93»)."""
    n = d.normalize()
    s = format(n, "f")
    if len(s) > 200:  # 1e-3000 is a valid input: keep it readable rather than 3000 zeros
        s = str(n)
    return "0" if s in ("-0", "") else s


def _pow(base: Decimal, exp: Decimal) -> Decimal:
    """base ** exp. D-0050: a non-integer power at the 2500-digit precision _safe sets took ~0.5 s of C code that holds
    the GIL, so asyncio.to_thread did not keep the event loop free. A non-integer power is not exact at any precision;
    60 significant digits is far beyond the six decimals printed, and returns in microseconds."""
    if exp == exp.to_integral_value():
        return base ** exp
    with localcontext() as ctx:
        ctx.prec = 60
        return (+base) ** (+exp)  # unary plus rounds a 2500-digit operand (1 / years) to the 60 digits too


def _pct(x: Decimal, places: int = 2) -> str:
    return _fmt(x, places) + "%"


FUNCS: dict[str, dict] = {}


# ------------------------------------------------------------------ basic arithmetic

def add(args) -> str:
    x, y = _num(args.get("a", ""), "العدد الأول"), _num(args.get("b", ""), "العدد الثاني")
    return f"الجمع: {_in(x)} + {_in(y)} = {_fmt(x + y)}"


def subtract(args) -> str:
    x, y = _num(args.get("a", ""), "العدد الأول"), _num(args.get("b", ""), "العدد الثاني")
    return f"الطرح: {_in(x)} - {_in(y)} = {_fmt(x - y)}"


def multiply(args) -> str:
    x, y = _num(args.get("a", ""), "العدد الأول"), _num(args.get("b", ""), "العدد الثاني")
    return f"الضرب: {_in(x)} × {_in(y)} = {_fmt(x * y)}"


def divide(args) -> str:
    x, y = _num(args.get("a", ""), "العدد الأول"), _num(args.get("b", ""), "العدد الثاني")
    if y == 0:
        return "خطأ: القسمة على صفر غير ممكنة."
    return f"القسمة: {_in(x)} ÷ {_in(y)} = {_fmt(x / y)}"


# ------------------------------------------------------------------ classic calculators

def percentage_calculator(args) -> str:
    v = _num(args.get("value", ""), "القيمة")
    p = _num(args.get("percent", ""), "النسبة")
    return f"{_pct(p)} من {_fmt(v)} = {_fmt(v * p / 100)}"


def percentage_change(args) -> str:
    old, new = _num(args.get("from", ""), "القيمة القديمة"), _num(args.get("to", ""), "القيمة الجديدة")
    if old == 0:
        return "خطأ: لا يمكن حساب التغيّر من قيمة صفرية."
    return f"التغيّر من {_fmt(old)} إلى {_fmt(new)} = {_pct((new - old) / old * 100)}"


def discount_calculator(args) -> str:
    price = _num(args.get("price", ""), "السعر")
    pct = _num(args.get("percent", ""), "نسبة الخصم")
    disc = price * pct / 100
    return f"الخصم {_pct(pct)}: وفّر {_fmt(disc)}، المبلغ بعد الخصم {_fmt(price - disc)}"


def tip_calculator(args) -> str:
    bill = _num(args.get("bill", ""), "الفاتورة")
    pct = _num(args.get("percent", ""), "نسبة الإكرامية")
    tip = bill * pct / 100
    return f"إكرامية {_pct(pct)} = {_fmt(tip)}، الإجمالي {_fmt(bill + tip)}"


def split_bill(args) -> str:
    bill = _num(args.get("bill", ""), "الفاتورة")
    pct = _num(args.get("percent", ""), "نسبة الإكرامية")
    n = _int(args.get("people", ""), "عدد الأشخاص")
    if n <= 0:
        return "خطأ: عدد الأشخاص يجب أن يكون أكبر من صفر."
    total = bill * (1 + pct / 100)
    return f"إجمالي {_fmt(total)} على {n} أشخاص = {_fmt(total / n)} لكل شخص"


def average_calculator(args) -> str:
    raw = args.get("numbers", "")
    nums = [_num(x, f"الرقم {i+1}") for i, x in enumerate(str(raw).replace(";", ",").split(","))]
    if not nums:
        return "خطأ: أدخل قائمة أرقام مفصولة بفواصل."
    avg = sum(nums, Decimal(0)) / len(nums)
    return f"المتوسط لـ {len(nums)} أرقام = {_fmt(avg)}"


def weighted_average(args) -> str:
    vals = [_num(x, "القيمة") for x in str(args.get("values", "")).replace(";", ",").split(",")]
    wts = [_num(x, "الوزن") for x in str(args.get("weights", "")).replace(";", ",").split(",")]
    if not vals or len(vals) != len(wts):
        return "خطأ: يجب أن تتساوى أعداد القيم والأوزان."
    tw = sum(wts, Decimal(0))
    if tw == 0:
        return "خطأ: مجموع الأوزان لا يمكن أن يكون صفرًا."
    return f"المتوسط الموزون = {_fmt(sum((v * w for v, w in zip(vals, wts)), Decimal(0)) / tw)}"


def simple_interest(args) -> str:
    p = _num(args.get("principal", ""), "أصل المبلغ")
    r = _num(args.get("rate", ""), "معدل الفائدة السنوي")
    t = _num(args.get("years", ""), "المدة بالسنوات")
    interest = p * r / 100 * t
    return f"الفائدة البسيطة لـ {_fmt(t)} سنوات = {_fmt(interest)}، الإجمالي {_fmt(p + interest)}"


def compound_interest(args) -> str:
    p = _num(args.get("principal", ""), "أصل المبلغ")
    r = _num(args.get("rate", ""), "معدل الفائدة السنوي")
    n = _int(args.get("times", ""), "عدد المركّبات سنويًا")
    t = _num(args.get("years", ""), "المدة بالسنوات")
    if n <= 0:
        return "خطأ: عدد المركّبات يجب أن يكون أكبر من صفر."
    if n > 1000 or t < 0 or t > 1000:
        return "خطأ: عدد المركّبات حتى 1000 والمدة بين 0 و1000 سنة."
    amt = p * _pow(1 + r / 100 / n, n * t)
    return f"المركّب بعد {_fmt(t)} سنوات = {_fmt(amt)}"


def cagr_calculator(args) -> str:
    beg, end = _num(args.get("begin", ""), "القيمة البداية"), _num(args.get("end", ""), "القيمة النهائية")
    years = _num(args.get("years", ""), "عدد السنوات")
    if beg <= 0 or years <= 0:
        return "خطأ: القيمة البداية وعدد السنوات يجب أن يكونا أكبر من صفر."
    if end < 0:
        return "خطأ: القيمة النهائية لا يمكن أن تكون سالبة."
    cagr = _pow(end / beg, 1 / years) - 1
    return f"معدل النمو المركب (CAGR) = {_pct(cagr * 100)}"


def rule_of_72(args) -> str:
    r = _num(args.get("rate", ""), "معدل العائد السنوي")
    if r <= 0:
        return "خطأ: المعدل يجب أن يكون أكبر من صفر."
    return f"قاعدة 72: مضاعفة المال خلال {_fmt(Decimal(72) / r)} سنة تقريبًا"


def vat_calculator(args) -> str:
    amt = _num(args.get("amount", ""), "المبلغ")
    rate = _num(args.get("rate", ""), "نسبة الضريبة")
    tax = amt * rate / 100
    return f"الضريبة {_pct(rate)} = {_fmt(tax)}، الإجمالي شامل الضريبة {_fmt(amt + tax)}"


def profit_margin(args) -> str:
    cost = _num(args.get("cost", ""), "التكلفة")
    price = _num(args.get("price", ""), "سعر البيع")
    if price == 0:
        return "خطأ: سعر البيع لا يمكن أن يكون صفرًا."
    return f"هامش الربح = {_pct((price - cost) / price * 100)} (ربح {_fmt(price - cost)})"


def markup_calculator(args) -> str:
    cost = _num(args.get("cost", ""), "التكلفة")
    pct = _num(args.get("percent", ""), "نسبة الربح المضاف")
    if cost == 0:
        return "خطأ: التكلفة لا يمكن أن تكون صفرًا."
    return f"سعر البيع بتعليم {_pct(pct)} = {_fmt(cost * (1 + pct / 100))}"


def break_even_calculator(args) -> str:
    fixed = _num(args.get("fixed", ""), "التكاليف الثابتة")
    price = _num(args.get("price", ""), "سعر الوحدة")
    var = _num(args.get("variable", ""), "التكلفة المتغيرة للوحدة")
    if price - var <= 0:
        return "خطأ: هامش الوحدة (السعر - المتغير) يجب أن يكون أكبر من صفر."
    return f"نقطة التعادل = {_fmt(fixed / (price - var))} وحدة"


def roi_calculator(args) -> str:
    gain = _num(args.get("gain", ""), "العائد")
    cost = _num(args.get("cost", ""), "التكلفة")
    if cost == 0:
        return "خطأ: التكلفة لا يمكن أن تكون صفرًا."
    return f"العائد على الاستثمار = {_pct(gain / cost * 100)}"


def unit_price(args) -> str:
    price = _num(args.get("price", ""), "السعر")
    qty = _num(args.get("quantity", ""), "الكمية")
    if qty <= 0:
        return "خطأ: الكمية يجب أن تكون أكبر من صفر."
    return f"سعر الوحدة = {_fmt(price / qty)}"


def salary_calculator(args) -> str:
    monthly = _num(args.get("monthly", ""), "الراتب الشهري")
    days = _int(args.get("days", ""), "عدد أيام العمل في الشهر")
    hours = _int(args.get("hours", ""), "عدد ساعات العمل اليومي")
    if days <= 0 or hours <= 0:
        return "خطأ: أيام العمل والساعات يجب أن تكون أكبر من صفر."
    daily = monthly / days
    hourly = daily / hours
    return f"يوميًا {_fmt(daily)}، بالساعة {_fmt(hourly)}"


def electricity_cost_calculator(args) -> str:
    watts = _num(args.get("watts", ""), "الاستهلاك بالواط")
    hours = _num(args.get("hours", ""), "ساعات الاستخدام")
    rate = _num(args.get("rate", ""), "سعر الكيلوواط/ساعة")
    kwh = watts * hours / 1000
    return f"الاستهلاك {_fmt(kwh)} كيلوواط/ساعة = {_fmt(kwh * rate)} ({_fmt(rate)} لكل كيلوواط/ساعة)"


def fuel_cost_calculator(args) -> str:
    dist = _num(args.get("distance", ""), "المسافة")
    mpg = _num(args.get("efficiency", ""), "الاستهلاك (مسافة لكل وحدة وقود)")
    price = _num(args.get("price", ""), "سعر وحدة الوقود")
    if mpg <= 0:
        return "خطأ: كفاءة الاستهلاك يجب أن تكون أكبر من صفر."
    units = dist / mpg
    return f"تحتاج {_fmt(units)} وحدة وقود = {_fmt(units * price)}"


# ------------------------------------------------------------------ number theory & bases

def factorial_calculator(args) -> str:
    n = _int(args.get("n", ""), "العدد")
    if n < 0 or n > 1000:
        return "خطأ: أدخل عددًا صحيحًا بين 0 و1000."
    return f"مضروب {n} = {_fmt(Decimal(math.factorial(n)))}"


def prime_checker(args) -> str:
    n = _int(args.get("n", ""), "العدد")
    if n < 2:
        return f"{n} ليس عددًا أوليًا."
    if n == 2:
        return "2 عدد أولي."
    if n % 2 == 0:
        return f"{n} ليس عددًا أوليًا."
    i = 3
    while i * i <= n:
        if n % i == 0:
            return f"{n} ليس عددًا أوليًا."
        i += 2
    return f"{n} عدد أولي."


def gcd_lcm(args) -> str:
    a, b = _int(args.get("a", ""), "العدد الأول"), _int(args.get("b", ""), "العدد الثاني")
    if a == 0 or b == 0:
        return "خطأ: الأعداد يجب أن تكون غير صفرية."
    g = math.gcd(a, b)
    l = abs(a * b) // g
    return f"القاسم المشترك الأكبر = {g}، المضاعف المشترك الأصغر = {l}"


def exponent_calculator(args) -> str:
    base = _num(args.get("base", ""), "الأساس")
    exp = _num(args.get("exponent", ""), "الأس")
    if abs(float(exp)) > 100 or abs(float(base)) > 1e9:
        return "خطأ: الأس أو الأساس خارج النطاق الآمن."
    return f"{_in(base)} ^ {_in(exp)} = {_fmt(_pow(base, exp))}"


def logarithm_calculator(args) -> str:
    x = _num(args.get("x", ""), "العدد")
    base = _num(args.get("base", ""), "الأساس") if args.get("base") not in (None, "") else Decimal(10)
    if x <= 0 or base <= 0 or base == 1:
        return "خطأ: العدد يجب أن يكون أكبر من صفر، والأساس موجبًا ولا يساوي 1."
    return f"لوغاريتم {_in(x)} للأساس {_in(base)} = {_fmt(Decimal(str(math.log(float(x), float(base)))))}"


def quadratic_solver(args) -> str:
    a = _num(args.get("a", ""), "معامل a")
    b = _num(args.get("b", ""), "معامل b")
    c = _num(args.get("c", ""), "معامل c")
    if a == 0:
        return "خطأ: معامل a لا يمكن أن يكون صفرًا لمعادلة تربيعية."
    disc = float(b) ** 2 - 4 * float(a) * float(c)
    if disc < 0:
        re_ = -float(b) / (2 * float(a))
        im = math.sqrt(-disc) / (2 * float(a))
        return f"جذران مركّبان: {_fmt(Decimal(str(re_)))} ± {_fmt(Decimal(str(im)))}i"
    sq = math.sqrt(disc)
    x1 = (-float(b) + sq) / (2 * float(a))
    x2 = (-float(b) - sq) / (2 * float(a))
    return f"الجذران: {_fmt(Decimal(str(x1)))} و {_fmt(Decimal(str(x2)))}"


def fibonacci(args) -> str:
    n = _int(args.get("n", ""), "الرقم التسلسلي")
    if n < 0 or n > 1000:
        return "خطأ: أدخل عددًا بين 0 و1000."
    a, b = 0, 1
    for _ in range(n):
        a, b = b, a + b
    return f"فيبوناتشي {n} = {a}"


def number_base_converter(args) -> str:
    value = str(args.get("value", "")).strip()
    fr = _int(args.get("from", ""), "الأساس المصدر")
    to = _int(args.get("to", ""), "الأساس الهدف")
    if not (2 <= fr <= 36 and 2 <= to <= 36):
        return "خطأ: الأساسات بين 2 و36."
    try:
        n = int(value, fr)
    except ValueError:
        return f"خطأ: '{value}' ليس رقمًا صالحًا في الأساس {fr}."
    digs = "0123456789abcdefghijklmnopqrstuvwxyz"
    if n == 0:
        return f"{value} (أساس {fr}) = 0 (أساس {to})"
    neg = n < 0
    n = abs(n)
    out = ""
    while n:
        n, r = divmod(n, to)
        out = digs[r] + out
    return f"{value} (أساس {fr}) = {'-' if neg else ''}{out} (أساس {to})"


def roman_numerals(args) -> str:
    n = _int(args.get("n", ""), "العدد")
    if not 0 < n < 4000:
        return "خطأ: أدخل عددًا بين 1 و3999."
    vals = [(1000, "M"), (900, "CM"), (500, "D"), (400, "CD"), (100, "C"), (90, "XC"),
            (50, "L"), (40, "XL"), (10, "X"), (9, "IX"), (5, "V"), (4, "IV"), (1, "I")]
    out = ""
    for v, s in vals:
        while n >= v:
            out += s
            n -= v
    return f"الأرقام الرومانية: {out}"


# ------------------------------------------------------------------ converters & dates

def temperature_converter(args) -> str:
    v = _num(args.get("value", ""), "القيمة")
    fr = str(args.get("from", "")).strip().lower()
    to = str(args.get("to", "")).strip().lower()
    if fr not in ("c", "f", "k") or to not in ("c", "f", "k"):
        return "خطأ: اختر C أو F أو K."
    kelvin = {"c": v + Decimal("273.15"), "f": (v - 32) * 5 / 9 + Decimal("273.15"), "k": v}[fr]
    if kelvin < 0:  # D-0056: -10 K or -500 °C was converted as if it existed
        return "خطأ: درجة الحرارة أدنى من الصفر المطلق (0 K = -273.15°C = -459.67°F)."
    if fr == to:
        return f"{_fmt(v)}°{fr.upper()}"
    if fr == "c":
        out = v * 9 / 5 + 32 if to == "f" else v + Decimal("273.15")
    elif fr == "f":
        out = (v - 32) * 5 / 9 if to == "c" else (v - 32) * 5 / 9 + Decimal("273.15")
    elif fr == "k":
        out = v - Decimal("273.15") if to == "c" else (v - Decimal("273.15")) * 9 / 5 + 32
    else:
        return "خطأ: اختر C أو F أو K."
    return f"{_in(v)}°{fr.upper()} = {_fmt(out)}°{to.upper()}"


def length_converter(args) -> str:
    v = _num(args.get("value", ""), "القيمة")
    fr = str(args.get("from", "")).strip().lower()
    to = str(args.get("to", "")).strip().lower()
    units = {"m": 1, "km": 1000, "cm": Decimal("0.01"), "mm": Decimal("0.001"),
             "in": Decimal("0.0254"), "ft": Decimal("0.3048"), "yd": Decimal("0.9144"), "mi": Decimal("1609.344")}
    if fr not in units or to not in units:
        return "خطأ: وحدات غير معروفة (m, km, cm, mm, in, ft, yd, mi)."
    meters = v * Decimal(str(units[fr]))
    return f"{_in(v)} {fr} = {_fmt(meters / Decimal(str(units[to])))} {to}"


def weight_converter(args) -> str:
    v = _num(args.get("value", ""), "القيمة")
    fr = str(args.get("from", "")).strip().lower()
    to = str(args.get("to", "")).strip().lower()
    units = {"kg": 1, "g": Decimal("0.001"), "mg": Decimal("0.000001"), "lb": Decimal("0.45359237"),
             "oz": Decimal("0.028349523125"), "t": 1000}
    if fr not in units or to not in units:
        return "خطأ: وحدات غير معروفة (kg, g, mg, lb, oz, t)."
    kg = v * Decimal(str(units[fr]))
    return f"{_in(v)} {fr} = {_fmt(kg / Decimal(str(units[to])))} {to}"


def bytes_converter(args) -> str:
    v = _num(args.get("value", ""), "القيمة")
    fr = str(args.get("from", "")).strip().lower()
    to = str(args.get("to", "")).strip().lower()
    units = {"b": 1, "kb": 1024, "mb": 1024 ** 2, "gb": 1024 ** 3, "tb": 1024 ** 4, "pb": 1024 ** 5}
    if fr not in units or to not in units:
        return "خطأ: وحدات غير معروفة (b, kb, mb, gb, tb, pb)."
    return f"{_in(v)} {fr} = {_fmt(v * units[fr] / units[to])} {to}"


def speed_converter(args) -> str:
    v = _num(args.get("value", ""), "القيمة")
    alias = {"m/s": "mps", "ms": "mps", "km/h": "kmh", "kph": "kmh", "kmph": "kmh", "knots": "knot", "kn": "knot", "kt": "knot"}
    fr = str(args.get("from", "")).strip().lower()
    to = str(args.get("to", "")).strip().lower()
    fr, to = alias.get(fr, fr), alias.get(to, to)
    # D-0055: km/h and knot were 15-digit truncations of 1/3.6 and 1852/3600, wrong in the sixth decimal for large values
    mps = {"mps": Decimal(1), "kmh": Decimal(1000) / 3600, "mph": Decimal("0.44704"), "knot": Decimal(1852) / 3600}
    if fr not in mps or to not in mps:
        return "خطأ: وحدات غير معروفة (mps, kmh, mph, knot)."
    return f"{_in(v)} {fr} = {_fmt(v * mps[fr] / mps[to])} {to}"


def area_converter(args) -> str:
    v = _num(args.get("value", ""), "القيمة")
    fr = str(args.get("from", "")).strip().lower()
    to = str(args.get("to", "")).strip().lower()
    sqm = {"m2": 1, "km2": 1_000_000, "cm2": Decimal("0.0001"), "ft2": Decimal("0.09290304"),
           "yd2": Decimal("0.83612736"), "acre": Decimal("4046.8564224"), "ha": 10_000}
    if fr not in sqm or to not in sqm:
        return "خطأ: وحدات غير معروفة (m2, km2, cm2, ft2, yd2, acre, ha)."
    return f"{_in(v)} {fr} = {_fmt(v * sqm[fr] / sqm[to])} {to}"


def volume_converter(args) -> str:
    v = _num(args.get("value", ""), "القيمة")
    fr = str(args.get("from", "")).strip().lower()
    to = str(args.get("to", "")).strip().lower()
    ltr = {"l": 1, "ml": Decimal("0.001"), "m3": 1000, "gal": Decimal("3.785411784"),
           "qt": Decimal("0.946352946"), "pt": Decimal("0.473176473"), "cup": Decimal("0.2365882365")}
    if fr not in ltr or to not in ltr:
        return "خطأ: وحدات غير معروفة (l, ml, m3, gal, qt, pt, cup)."
    return f"{_in(v)} {fr} = {_fmt(v * ltr[fr] / ltr[to])} {to}"


def unit_converter(args) -> str:
    # the public module attributes are guarded (see _gated); the admitted unit_converter call uses the private
    # implementations, so one admitted tool call never needs a second gateway entry
    kinds = {k: _IMPL[k + "_converter"] for k in ("length", "weight", "temperature", "bytes", "speed", "area", "volume")}
    kind = str(args.get("kind", "")).strip().lower()
    fn = kinds.get(kind)
    if not fn:
        return "خطأ: kind يجب أن يكون length, weight, temperature, bytes, speed, area أو volume."
    return fn(args)


def date_difference(args) -> str:
    try:
        d1 = date.fromisoformat(str(args.get("from", "")).strip())
        d2 = date.fromisoformat(str(args.get("to", "")).strip())
    except ValueError:
        return "خطأ: الصيغة يجب أن تكون YYYY-MM-DD."
    days = (d2 - d1).days
    return f"من {d1} إلى {d2}: {abs(days)} يومًا ({abs(days) // 7} أسبوعًا)"


def add_days(args) -> str:
    try:
        d = date.fromisoformat(str(args.get("date", "")).strip())
    except ValueError:
        return "خطأ: الصيغة يجب أن تكون YYYY-MM-DD."
    days = _int(args.get("days", ""), "عدد الأيام")
    return f"{d} + {days} يومًا = {d + timedelta(days=days)}"


def working_days(args) -> str:
    try:
        d1 = date.fromisoformat(str(args.get("from", "")).strip())
        d2 = date.fromisoformat(str(args.get("to", "")).strip())
    except ValueError:
        return "خطأ: الصيغة يجب أن تكون YYYY-MM-DD."
    lo, hi = (d1, d2) if d1 <= d2 else (d2, d1)
    full, rem = divmod((hi - lo).days + 1, 7)
    n = full * 5 + sum(1 for i in range(rem) if (lo + timedelta(days=i)).weekday() < 5)
    return f"أيام العمل بين {d1} و {d2} (شاملة الطرفين) = {n}"


def week_number(args) -> str:
    try:
        d = date.fromisoformat(str(args.get("date", "")).strip())
    except ValueError:
        return "خطأ: الصيغة يجب أن تكون YYYY-MM-DD."
    return f"{d} في الأسبوع {d.isocalendar().week} من سنة {d.isocalendar().year}"


def timestamp_converter(args) -> str:
    v = _num(args.get("timestamp", ""), "الطابع الزمني")
    if abs(float(v)) > 1e15:
        return "خطأ: طابع زمني خارج النطاق."
    try:
        dt = datetime.fromtimestamp(float(v), tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return "خطأ: طابع زمني غير صالح."
    return f"{dt:%Y-%m-%d %H:%M:%S} UTC"


def unix_timestamp(args) -> str:
    s = str(args.get("date", "")).strip()
    if not s:
        return f"الآن = {int(time.time())}"
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return "خطأ: صيغة التاريخ يجب أن تكون ISO 8601."
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return f"{dt.isoformat()} = {int(dt.timestamp())}"


def duration_calculator(args) -> str:
    return _duration_impl(args)


def _duration_impl(args) -> str:
    try:
        h = _int(args.get("hours", ""), "الساعات")
        m = _int(args.get("minutes", ""), "الدقائق")
        s = _int(args.get("seconds", ""), "الثواني")
    except ValueError:
        return "خطأ: أدخل أرقامًا صحيحة للساعات والدقائق والثواني."
    if m >= 60 or s >= 60 or h < 0 or m < 0 or s < 0:
        return "خطأ: الدقائق والثواني بين 0 و59، والساعات غير سالبة."
    total = h * 3600 + m * 60 + s
    return f"المدة = {h}:{m:02d}:{s:02d} = {total} ثانية"


def time_calculator(args) -> str:
    return _duration_impl(args)


# ------------------------------------------------------------------ randomness

def random_number(args) -> str:
    lo = _int(args.get("min", ""), "الحد الأدنى")
    hi = _int(args.get("max", ""), "الحد الأعلى")
    if hi < lo:
        return "خطأ: الحد الأعلى أصغر من الأدنى."
    return f"رقم عشوائي بين {lo} و {hi} = {random.randint(lo, hi)}"


def dice_roller(args) -> str:
    n = _int(args.get("dice", ""), "عدد النردات")
    sides = _int(args.get("sides", ""), "عدد الوجوه")
    if not 1 <= n <= 100 or not 2 <= sides <= 1000:
        return "خطأ: عدد النردات بين 1 و100، والوجوه بين 2 و1000."
    rolls = [random.randint(1, sides) for _ in range(n)]
    return f"النرد: {', '.join(str(r) for r in rolls)} = {sum(rolls)}"


def random_picker(args) -> str:
    items = [x.strip() for x in str(args.get("items", "")).replace(";", ",").split(",") if x.strip()]
    if not items:
        return "خطأ: أدخل قائمة عناصر مفصولة بفواصل."
    return f"الاختيار العشوائي: {random.choice(items)}"


def random_name(args) -> str:
    first = ["أحمد", "سارة", "محمد", "نور", "خالد", "ليلى", "عمر", "هند", "يوسف", "ريم", "فيصل", "دانة"]
    last = ["العلي", "الحسن", "الشمري", "الزهراني", "العباسي", "القحطاني", "الدوسري", "المطيري"]
    return f"الاسم العشوائي: {random.choice(first)} {random.choice(last)}"


# ------------------------------------------------------------------ misc math

def bmi_calculator(args) -> str:
    w = _num(args.get("weight", ""), "الوزن بالكيلوغرام")
    h = _num(args.get("height", ""), "الطول بالسنتيمتر")
    if w <= 0 or h <= 0:
        return "خطأ: الوزن والطول يجب أن يكونا أكبر من صفر."
    bmi = w / (h / 100) ** 2
    cat = ("نقص وزن" if bmi < 18.5 else "طبيعي" if bmi < 25 else "زيادة وزن" if bmi < 30 else "سمنة")
    return f"مؤشر كتلة الجسم = {_fmt(bmi)} ({cat})"


def golden_ratio(args) -> str:
    a = _num(args.get("a", ""), "الجزء الأكبر")
    b = _num(args.get("b", ""), "الجزء الأصغر")
    if a <= 0 or b <= 0:
        return "خطأ: الجزءان يجب أن يكونا أكبر من صفر."
    phi = (Decimal(1) + Decimal(5).sqrt()) / 2
    return f"النسبة الذهبية ≈ {_fmt(phi)}، a/b = {_fmt(a / b)}"


def modulo_calculator(args) -> str:
    x, y = _num(args.get("a", ""), "العدد"), _num(args.get("b", ""), "المعامل")
    if y == 0:
        return "خطأ: المعامل لا يمكن أن يكون صفرًا."
    return f"{_in(x)} mod {_in(y)} = {_fmt(x % y)}"


def ratio_calculator(args) -> str:
    x, y = _num(args.get("a", ""), "العدد الأول"), _num(args.get("b", ""), "العدد الثاني")
    if y == 0:
        return "خطأ: المقام لا يمكن أن يكون صفرًا."
    fr = Fraction(str(x)) / Fraction(str(y))
    return f"النسبة = {fr.numerator}:{fr.denominator} ≈ {_fmt(x / y)}"


def proportion_calculator(args) -> str:
    a = _num(args.get("a", ""), "قيمة a")
    b = _num(args.get("b", ""), "قيمة b")
    c = _num(args.get("c", ""), "قيمة c")
    if a == 0:
        return "خطأ: a لا يمكن أن تكون صفرًا."
    d = b * c / a  # a/b = c/d  =>  d = b*c/a (the previous a*c/b printed a false equation, e.g. 2/4 = 10/5)
    return f"{_in(a)}/{_in(b)} = {_in(c)}/{_fmt(d)} → d = {_fmt(d)}"


def fraction_calculator(args) -> str:
    n1 = _int(args.get("n1", ""), "بسط الكسر الأول")
    d1 = _int(args.get("d1", ""), "مقام الكسر الأول")
    n2 = _int(args.get("n2", ""), "بسط الكسر الثاني")
    d2 = _int(args.get("d2", ""), "مقام الكسر الثاني")
    if d1 == 0 or d2 == 0:
        return "خطأ: المقامات لا يمكن أن تكون صفرًا."
    num = n1 * d2 + n2 * d1
    den = d1 * d2
    g = math.gcd(num, den)
    if den < 0:  # D-0054: 1/2 + 1/-3 printed «-1/-6»; the sign belongs to the numerator
        g = -g
    return f"{n1}/{d1} + {n2}/{d2} = {num // g}/{den // g}"


# ------------------------------------------------------------------ register
def _safe(fn):
    """Bad input is a returned «خطأ» text, never an exception: the contract verifier treats it as a failed call."""
    @functools.wraps(fn)
    def wrapper(args):
        try:
            with localcontext() as ctx:
                ctx.prec = 2500  # exact for the 40-digit inputs the schemas allow (the default 28 digits would round silently)
                return fn(args)
        except ValueError as e:
            return f"خطأ: {e}"
        except ArithmeticError:
            return "خطأ: النتيجة أو المدخل خارج النطاق الحسابي المسموح."
    return wrapper


_IMPL: dict = {}  # name -> the unguarded function; private to this module, filled by _register


def _gated(name: str, fn):
    """The callable itself refuses to run unless the tool registry admitted this very tool (tool_contract.GATEWAY).

    jellykit.call(name), FUNCS[name]["fn"] and the module-level function all hand out this guarded callable, so a
    caller cannot reach a tool without the registry's role, tier and contract checks and its usage log. Refused: an
    error text, nothing runs. Deliberately not functools.wraps: that would expose the raw function as __wrapped__.
    """
    def guarded(args):
        from app.tool_contract import ERROR_MARK, GATEWAY  # lazy: tool_contract imports app.jellykit.contracts
        if GATEWAY.get() != name:
            return f"{ERROR_MARK}: تنفيذ مباشر للأداة '{name}' خارج سجل الأدوات مرفوض؛ لم يُنفَّذ شيء."
        return fn(args)
    guarded.__name__ = guarded.__qualname__ = name
    guarded.__doc__ = fn.__doc__
    return guarded


def _register():
    for _name in ("add", "subtract", "multiply", "divide", "percentage_calculator", "percentage_change",
                  "discount_calculator", "tip_calculator", "split_bill", "average_calculator",
                  "weighted_average", "simple_interest", "compound_interest", "cagr_calculator", "rule_of_72",
                  "vat_calculator", "profit_margin", "markup_calculator", "break_even_calculator",
                  "roi_calculator", "unit_price", "salary_calculator", "electricity_cost_calculator",
                  "fuel_cost_calculator", "factorial_calculator", "prime_checker", "gcd_lcm",
                  "exponent_calculator", "logarithm_calculator", "quadratic_solver", "fibonacci",
                  "number_base_converter", "roman_numerals", "temperature_converter", "length_converter",
                  "weight_converter", "bytes_converter", "speed_converter", "area_converter",
                  "volume_converter", "unit_converter", "date_difference", "add_days", "working_days",
                  "week_number", "timestamp_converter", "unix_timestamp", "duration_calculator",
                  "time_calculator", "random_number", "dice_roller", "random_picker", "random_name",
                  "bmi_calculator", "golden_ratio", "modulo_calculator", "ratio_calculator",
                  "proportion_calculator", "fraction_calculator"):
        _IMPL[_name] = globals()[_name]
        guarded = _gated(_name, _safe(_IMPL[_name]))
        FUNCS[_name] = {"desc": _DESC.get(_name, _name.replace("_", " ")), "arg": "spec", "fn": guarded}
        globals()[_name] = guarded  # the public module attribute is the guarded callable too, never the raw function

_DESC = {
    "add": "جمع عددين. المدخل: {\"a\": \"5\", \"b\": \"3\"}",
    "subtract": "طرح عددين. المدخل: {\"a\": \"5\", \"b\": \"3\"}",
    "multiply": "ضرب عددين. المدخل: {\"a\": \"5\", \"b\": \"3\"}",
    "divide": "قسمة عددين. المدخل: {\"a\": \"6\", \"b\": \"2\"}",
    "percentage_calculator": "حساب نسبة من قيمة. المدخل: {\"value\": \"200\", \"percent\": \"15\"}",
    "percentage_change": "نسبة التغيّر بين قيمتين. المدخل: {\"from\": \"80\", \"to\": \"100\"}",
    "discount_calculator": "حساب الخصم. المدخل: {\"price\": \"100\", \"percent\": \"20\"}",
    "tip_calculator": "حساب الإكرامية. المدخل: {\"bill\": \"120\", \"percent\": \"10\"}",
    "split_bill": "تقسيم الفاتورة. المدخل: {\"bill\": \"120\", \"percent\": \"10\", \"people\": \"3\"}",
    "average_calculator": "المتوسط الحسابي لقائمة أرقام. المدخل: {\"numbers\": \"1,2,3,4\"}",
    "weighted_average": "المتوسط الموزون. المدخل: {\"values\": \"80,90\", \"weights\": \"1,3\"}",
    "simple_interest": "الفائدة البسيطة. المدخل: {\"principal\": \"1000\", \"rate\": \"5\", \"years\": \"2\"}",
    "compound_interest": "الفائدة المركبة. المدخل: {\"principal\": \"1000\", \"rate\": \"5\", \"times\": \"12\", \"years\": \"2\"}",
    "cagr_calculator": "معدل النمو المركب. المدخل: {\"begin\": \"100\", \"end\": \"200\", \"years\": \"5\"}",
    "rule_of_72": "قاعدة 72 لمضاعفة المال. المدخل: {\"rate\": \"6\"}",
    "vat_calculator": "حساب ضريبة القيمة المضافة. المدخل: {\"amount\": \"100\", \"rate\": \"15\"}",
    "profit_margin": "هامش الربح. المدخل: {\"cost\": \"80\", \"price\": \"100\"}",
    "markup_calculator": "سعر البيع بتعليم النسبة. المدخل: {\"cost\": \"80\", \"percent\": \"25\"}",
    "break_even_calculator": "نقطة التعادل. المدخل: {\"fixed\": \"1000\", \"price\": \"50\", \"variable\": \"30\"}",
    "roi_calculator": "العائد على الاستثمار. المدخل: {\"gain\": \"150\", \"cost\": \"500\"}",
    "unit_price": "سعر الوحدة. المدخل: {\"price\": \"90\", \"quantity\": \"6\"}",
    "salary_calculator": "تحويل الراتب الشهري إلى يومي وساعي. المدخل: {\"monthly\": \"9000\", \"days\": \"22\", \"hours\": \"8\"}",
    "electricity_cost_calculator": "تكلفة الكهرباء. المدخل: {\"watts\": \"2000\", \"hours\": \"5\", \"rate\": \"0.2\"}",
    "fuel_cost_calculator": "تكلفة الوقود. المدخل: {\"distance\": \"300\", \"efficiency\": \"15\", \"price\": \"2\"}",
    "factorial_calculator": "مضروب عدد. المدخل: {\"n\": \"5\"}",
    "prime_checker": "فحص أولية عدد. المدخل: {\"n\": \"17\"}",
    "gcd_lcm": "القاسم المشترك الأكبر والمضاعف المشترك الأصغر. المدخل: {\"a\": \"12\", \"b\": \"18\"}",
    "exponent_calculator": "الأس. المدخل: {\"base\": \"2\", \"exponent\": \"10\"}",
    "logarithm_calculator": "اللوغاريتم. المدخل: {\"x\": \"100\", \"base\": \"10\"}",
    "quadratic_solver": "حل معادلة تربيعية ax²+bx+c. المدخل: {\"a\": \"1\", \"b\": \"-3\", \"c\": \"2\"}",
    "fibonacci": "حد متتالية فيبوناتشي. المدخل: {\"n\": \"10\"}",
    "number_base_converter": "تحويل بين الأساسات 2-36. المدخل: {\"value\": \"ff\", \"from\": \"16\", \"to\": \"10\"}",
    "roman_numerals": "تحويل إلى أرقام رومانية. المدخل: {\"n\": \"1987\"}",
    "temperature_converter": "تحويل درجات الحرارة C/F/K. المدخل: {\"value\": \"100\", \"from\": \"c\", \"to\": \"f\"}",
    "length_converter": "تحويل الأطوال. المدخل: {\"value\": \"5\", \"from\": \"km\", \"to\": \"mi\"}",
    "weight_converter": "تحويل الأوزان. المدخل: {\"value\": \"2\", \"from\": \"kg\", \"to\": \"lb\"}",
    "bytes_converter": "تحويل وحدات التخزين. المدخل: {\"value\": \"1024\", \"from\": \"kb\", \"to\": \"mb\"}",
    "speed_converter": "تحويل السرعات. المدخل: {\"value\": \"100\", \"from\": \"kmh\", \"to\": \"mph\"}",
    "area_converter": "تحويل المساحات. المدخل: {\"value\": \"1\", \"from\": \"acre\", \"to\": \"m2\"}",
    "volume_converter": "تحويل الحجوم. المدخل: {\"value\": \"1\", \"from\": \"gal\", \"to\": \"l\"}",
    "unit_converter": "وحدة تحويل موحّدة. المدخل: {\"kind\": \"length\", \"value\": \"5\", \"from\": \"km\", \"to\": \"mi\"}",
    "date_difference": "الفرق بين تاريخين. المدخل: {\"from\": \"2026-01-01\", \"to\": \"2026-01-15\"}",
    "add_days": "إضافة أيام لتاريخ. المدخل: {\"date\": \"2026-01-01\", \"days\": \"10\"}",
    "working_days": "أيام العمل بين تاريخين. المدخل: {\"from\": \"2026-01-05\", \"to\": \"2026-01-09\"}",
    "week_number": "رقم الأسبوع في السنة. المدخل: {\"date\": \"2026-06-15\"}",
    "timestamp_converter": "طابع زمني إلى تاريخ UTC. المدخل: {\"timestamp\": \"1750000000\"}",
    "unix_timestamp": "تاريخ ISO إلى طابع زمني. المدخل: {\"date\": \"2026-01-01T00:00:00Z\"}",
    "duration_calculator": "المدة بالساعات والدقائق والثواني. المدخل: {\"hours\": \"1\", \"minutes\": \"30\", \"seconds\": \"0\"}",
    "time_calculator": "مرادف duration_calculator. المدخل: {\"hours\": \"1\", \"minutes\": \"30\", \"seconds\": \"0\"}",
    "random_number": "رقم عشوائي في نطاق. المدخل: {\"min\": \"1\", \"max\": \"100\"}",
    "dice_roller": "رمي نرد. المدخل: {\"dice\": \"2\", \"sides\": \"6\"}",
    "random_picker": "اختيار عشوائي من قائمة. المدخل: {\"items\": \"a,b,c\"}",
    "random_name": "اسم عربي عشوائي.",
    "bmi_calculator": "مؤشر كتلة الجسم. المدخل: {\"weight\": \"70\", \"height\": \"175\"}",
    "golden_ratio": "النسبة الذهبية. المدخل: {\"a\": \"5\", \"b\": \"3\"}",
    "modulo_calculator": "الباقي. المدخل: {\"a\": \"17\", \"b\": \"5\"}",
    "ratio_calculator": "تبسيط النسبة. المدخل: {\"a\": \"8\", \"b\": \"12\"}",
    "proportion_calculator": "حل التناسب. المدخل: {\"a\": \"2\", \"b\": \"4\", \"c\": \"6\"}",
    "fraction_calculator": "جمع كسرين. المدخل: {\"n1\": \"1\", \"d1\": \"2\", \"n2\": \"1\", \"d2\": \"3\"}",
}
_register()