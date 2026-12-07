'''Batch-3 finance and statistics tools: statistical summaries, loans, marketing metrics, rates and design math.

Pure local computation (stdlib only): no network, no files, no processes. Money math uses Decimal with
half-up rounding at the currency/percentage precision; rates are given as percents and divided inside.
'''
from __future__ import annotations

import math
import re
from decimal import ROUND_HALF_UP, Decimal

from . import _common as K

_T = K.Table()
tool = _T.tool
NL = chr(10)


def _numbers(text, what='الأرقام', limit=20000):
    s = K.need(args if False else text, what, limit)
    vals = []
    for tok in re.split(r'[,\s;\u060c]+', s.strip()):
        if not tok:
            continue
        vals.append(K.parse_decimal(tok, what))
    if not vals:
        raise ValueError('لا توجد أرقام صالحة.')
    return vals


def _number_list(args, key='numbers'):
    raw = args.get(key)
    if raw is None:
        raise ValueError('numbers مطلوب.')
    s = K.txt(raw, key, 20000)
    vals = []
    for tok in re.split(r'[,\s;\u060c]+', s.strip()):
        if not tok:
            continue
        vals.append(K.parse_decimal(tok, key))
    if not vals:
        raise ValueError('لا توجد أرقام صالحة.')
    return vals


@tool('statistics_calculator', 'ملخص إحصائي لقائمة أرقام (مفصولة بفاصلة أو مسافة أو سطر): العدد والمتوسط والوسيط والمنوال (إن وُجد) والمدى والتباين (عينة) والانحراف المعياري (عينة). الحقول: numbers.',
      req={'numbers': 20000})
def statistics_calculator(args):
    vals = sorted(_number_list(args))
    n = len(vals)
    mean = sum(vals, Decimal(0)) / Decimal(n)
    med = vals[n // 2] if n % 2 else (vals[n // 2 - 1] + vals[n // 2]) / Decimal(2)
    counts = {}
    for v in vals:
        counts[v] = counts.get(v, 0) + 1
    mx = max(counts.values())
    modes = [v for v, c in counts.items() if c == mx]
    mode = '' if mx == 1 else ', '.join(K.trim(v) for v in modes)
    rng = vals[-1] - vals[0]
    mean_sq = sum((v - mean) ** 2 for v in vals) / Decimal(n - 1) if n > 1 else Decimal(0)
    sd = mean_sq.sqrt()
    return NL.join([
        f'العدد: {n}', f'المتوسط: {K.trim(mean)}', f'الوسيط: {K.trim(med)}',
        f'المنوال: {mode or "لا يوجد"}', f'المدى: {K.trim(rng)}', f'أصغر: {K.trim(vals[0])}', f'أكبر: {K.trim(vals[-1])}',
        f'التباين (عينة): {K.trim(mean_sq)}', f'الانحراف المعياري (عينة): {K.trim(sd)}'])


@tool('standard_deviation', 'الانحراف المعياري لقائمة أرقام: عينة أو مجتمع (الافتراضي عينة). الحقول: numbers, population (yes|no).',
      req={'numbers': 20000}, opt={'population': 5})
def standard_deviation(args):
    vals = _number_list(args)
    n = len(vals)
    mean = sum(vals, Decimal(0)) / Decimal(n)
    var = sum((v - mean) ** 2 for v in vals) / Decimal(n if K.flag(args, 'population') else max(n - 1, 1))
    return 'الانحراف المعياري: ' + K.trim(var.sqrt())


@tool('percentile_calculator', 'حساب الرتبة المئوية لقيمة ضمن قائمة (mode=rank)، أو القيمة عند مئين معين بطريقة أقرب رتبة (mode=value). الحقول: numbers, mode (rank|value)، value، percentile (0-100).',
      req={'numbers': 20000}, opt={'mode': 8, 'value': 40, 'percentile': 8})
def percentile_calculator(args):
    vals = sorted(_number_list(args))
    n = len(vals)
    if K.pick(args, 'mode', ('rank', 'value'), 'rank') == 'rank':
        if args.get('value') is None:
            raise ValueError('value مطلوب في mode=rank.')
        v = K.dec(args, 'value', -10 ** 15, 10 ** 15)
        below = sum(1 for x in vals if x < v)
        at = sum(1 for x in vals if x == v)
        p = (Decimal(below) + Decimal('0.5') * Decimal(at)) / Decimal(n) * 100
        return f'الرتبة المئوية للقيمة {K.trim(v)}: {K.fmt(p, 1)}% (أقل منها {below} من {n})'
    if args.get('percentile') is None:
        raise ValueError('percentile مطلوب في mode=value.')
    p = K.dec(args, 'percentile', 0, 100)
    rank = int((Decimal(p) / 100 * Decimal(n)).to_integral_value(rounding=ROUND_HALF_UP))
    rank = max(1, min(n, rank))
    return f'القيمة عند المئين {K.trim(p)}: {K.trim(vals[rank - 1])} (الرتبة {rank} من {n})'


def _monthly_rate(pct):
    return Decimal(pct) / Decimal(1200)


@tool('loan_calculator', 'حساب القرض: القسط الشهري الثابت وإجمالي الفائدة والإجمالي المدفوع (فائدة بسيطة مركبة شهريًا). الحقول: principal, annual_rate (٪), years (أو months).',
      req={'principal': 30, 'annual_rate': 20}, opt={'years': 8, 'months': 8})
def loan_calculator(args):
    p = K.dec(args, 'principal', 0, 10 ** 15)
    r = _monthly_rate(K.dec(args, 'annual_rate', 0, 1000))
    y, m = args.get('years'), args.get('months')
    if m is not None and str(m).strip():
        n = K.integer(args, 'months', 1, 1200)
    elif y is not None and str(y).strip():
        n = K.integer(args, 'years', 1, 100) * 12
    else:
        raise ValueError('years أو months مطلوب.')
    if r == 0:
        emi = p / Decimal(n)
    else:
        factor = (Decimal(1) + r) ** Decimal(n)
        emi = p * r * factor / (factor - Decimal(1))
    total = emi * Decimal(n)
    return NL.join([f'القسط الشهري: {K.fmt(emi, 2)}', f'إجمالي المدفوع: {K.fmt(total, 2)}',
                    f'إجمالي الفائدة: {K.fmt(total - p, 2)}', f'عدد الدفعات: {n}'])


@tool('mortgage_calculator', 'جدول استهلاك الرهن (أقساط ثابتة): القسط والفوائد المتراكمة وأول وأحدث صفوف مع الرصيد، ويمكن إظهار الصفوف. الحقول: principal, annual_rate (٪), years, show_rows (0-360، الافتراضي 6).',
      req={'principal': 30, 'annual_rate': 20, 'years': 8}, opt={'show_rows': 5})
def mortgage_calculator(args):
    p = K.dec(args, 'principal', 0, 10 ** 15)
    r = _monthly_rate(K.dec(args, 'annual_rate', 0, 1000))
    n = K.integer(args, 'years', 1, 100) * 12
    show = K.integer(args, 'show_rows', 0, 360, 6)
    if r == 0:
        emi = p / Decimal(n)
    else:
        factor = (Decimal(1) + r) ** Decimal(n)
        emi = p * r * factor / (factor - Decimal(1))
    rows, bal = [], p
    for i in range(1, n + 1):
        interest = bal * r
        principal = emi - interest
        bal -= principal
        if i <= show or i > n - show or i % (n // max(show, 1) or 1) == 0 if show and n // show else (i <= show or i > n - show):
            rows.append((i, emi, interest, principal, bal))
    head = f'القسط الشهري: {K.fmt(emi, 2)} | إجمالي الفائدة: {K.fmt(emi * Decimal(n) - p, 2)} | الدفعات: {n}'
    lines = [head, NL, f'الشهر | القسط | الفائدة | أصل | الرصيد']
    lines += [f'{i} | {K.fmt(emi, 2)} | {K.fmt(interest, 2)} | {K.fmt(principal, 2)} | {K.fmt(max(bal, 0), 2)}' for i, emi, interest, principal, bal in rows]
    return NL.join(lines)


@tool('inflation_calculator', 'أثر التضخم: القيمة المستقبلية لمبلغ (mode=future) أو ما يعادله اليوم (mode=present) بمعدل سنوي. الحقول: amount, rate (٪), years, mode (future|present).',
      req={'amount': 30, 'rate': 20, 'years': 8}, opt={'mode': 8})
def inflation_calculator(args):
    a = K.dec(args, 'amount', 0, 10 ** 15)
    r = Decimal(K.dec(args, 'rate', 0, 1000)) / Decimal(100)
    y = K.integer(args, 'years', 1, 200)
    factor = (Decimal(1) + r) ** Decimal(y)
    if K.pick(args, 'mode', ('future', 'present'), 'future') == 'future':
        return f'القيمة المستقبلية بعد {y} سنة: {K.fmt(a * factor, 2)} (قوة شرائية تعادل {K.fmt(a, 2)} اليوم)'
    return f'ما يعادل {K.fmt(a, 2)} بعد {y} سنة اليوم: {K.fmt(a / factor, 2)}'


@tool('savings_goal', 'الادخار الشهري اللازم لبلوغ هدف خلال سنوات بمعدل عائد سنوي (قسط عادي بنهاية الشهر). الحقول: target, years, annual_rate (٪)، current (مدخر حالي اختياري).',
      req={'target': 30, 'years': 8, 'annual_rate': 20}, opt={'current': 30})
def savings_goal(args):
    target = K.dec(args, 'target', 0, 10 ** 15)
    y = K.integer(args, 'years', 1, 100)
    r = _monthly_rate(K.dec(args, 'annual_rate', 0, 1000))
    n = y * 12
    current = K.dec(args, 'current', 0, 10 ** 15, 0)
    needed = target - current * (Decimal(1) + r) ** Decimal(n)
    if needed <= 0:
        return f'هدفك مغطى بالفعل: {K.fmt(current, 2)} + العائد يكفي.'
    if r == 0:
        monthly = needed / Decimal(n)
    else:
        factor = (Decimal(1) + r) ** Decimal(n)
        monthly = needed * r / (factor - Decimal(1))
    return NL.join([f'الادخار الشهري المطلوب: {K.fmt(monthly, 2)}', f'المدة: {y} سنة ({n} شهرًا)',
                    f'الإجمالي المدخر: {K.fmt(monthly * Decimal(n), 2)}', f'العائد المتوقع: {K.fmt(needed - monthly * Decimal(n), 2)}'])


@tool('commission_calculator', 'حساب العمولة: مبلغ العمولة والنسبة من البيع والصافي بعد العمولة. الحقول: sale, rate (٪).',
      req={'sale': 30, 'rate': 20})
def commission_calculator(args):
    sale = K.dec(args, 'sale', 0, 10 ** 15)
    rate = Decimal(K.dec(args, 'rate', 0, 100)) / Decimal(100)
    comm = sale * rate
    return NL.join([f'العمولة: {K.fmt(comm, 2)}', f'النسبة من البيع: {K.fmt(rate * 100, 2)}%', f'الصافي: {K.fmt(sale - comm, 2)}'])


@tool('cpc_calculator', 'تكلفة النقرة: الإنفاق مقسومًا على النقرات. الحقول: spend, clicks.', req={'spend': 30, 'clicks': 20})
def cpc_calculator(args):
    spend = K.dec(args, 'spend', 0, 10 ** 15)
    clicks = K.integer(args, 'clicks', 1, 10 ** 12)
    return f'تكلفة النقرة: {K.fmt(spend / Decimal(clicks), 4)}'


@tool('cpm_calculator', 'تكلفة الألف ظهور: الإنفاق مقسومًا على مرات الظهور مضروبًا في 1000. الحقول: spend, impressions.',
      req={'spend': 30, 'impressions': 20})
def cpm_calculator(args):
    spend = K.dec(args, 'spend', 0, 10 ** 15)
    imp = K.integer(args, 'impressions', 1, 10 ** 12)
    return f'تكلفة الألف ظهور (CPM): {K.fmt(spend / Decimal(imp) * Decimal(1000), 4)}'


@tool('ctr_calculator', 'نسبة النقر إلى الظهور: النقرات ÷ مرات الظهور %. الحقول: clicks, impressions.',
      req={'clicks': 20, 'impressions': 20})
def ctr_calculator(args):
    clicks = K.integer(args, 'clicks', 0, 10 ** 12)
    imp = K.integer(args, 'impressions', 1, 10 ** 12)
    return f'نسبة النقر (CTR): {K.fmt(Decimal(clicks) / Decimal(imp) * 100, 3)}%'


@tool('conversion_rate_calculator', 'معدل التحويل: التحويلات ÷ الزوار %. الحقول: conversions, visitors.',
      req={'conversions': 20, 'visitors': 20})
def conversion_rate_calculator(args):
    conv = K.integer(args, 'conversions', 0, 10 ** 12)
    vis = K.integer(args, 'visitors', 1, 10 ** 12)
    return f'معدل التحويل: {K.fmt(Decimal(conv) / Decimal(vis) * 100, 3)}%'


@tool('roas_calculator', 'العائد على الإنفاق الإعلاني: الإيراد ÷ الإنفاق (ROAS). الحقول: revenue, spend.',
      req={'revenue': 30, 'spend': 30})
def roas_calculator(args):
    rev = K.dec(args, 'revenue', 0, 10 ** 15)
    spend = K.dec(args, 'spend', 0, 10 ** 15)
    if spend == 0:
        raise ValueError('spend يجب أن يكون أكبر من صفر.')
    roas = rev / spend
    return f'ROAS: {K.fmt(roas, 2)}x' + NL + f'الهامش: {K.fmt((rev - spend) / rev * 100, 2)}% من الإيراد'


@tool('freelance_rate_calculator', 'سعر الساعة للمستقل: الدخل السنوي المستهدف ÷ ساعات الفوترة، مع هامش تغطية المصاريف. الحقول: target_annual, billable_hours (الافتراضي 1600), overhead (٪ من المستهدف، الافتراضي 0).',
      req={'target_annual': 30}, opt={'billable_hours': 8, 'overhead': 8})
def freelance_rate_calculator(args):
    target = K.dec(args, 'target_annual', 1, 10 ** 12)
    hours = K.integer(args, 'billable_hours', 1, 8760, 1600)
    overhead = Decimal(K.dec(args, 'overhead', 0, 1000, 0)) / Decimal(100)
    gross = target * (Decimal(1) + overhead)
    hourly = gross / Decimal(hours)
    return NL.join([f'سعر الساعة: {K.fmt(hourly, 2)}', f'الإجمالي السنوي المطلوب: {K.fmt(gross, 2)}',
                    f'ساعات الفوترة: {hours} (نحو {K.fmt(hours / 12, 1)} ساعة/شهر)', f'المستهدف الشهري: {K.fmt(target / Decimal(12), 2)}'])


@tool('revenue_calculator', 'حساب الإيراد والربح: الوحدات × السعر − التكاليف المتغيرة والثابتة، مع الهامش. الحقول: units, price, cost_per_unit (اختياري), fixed_costs (اختياري).',
      req={'units': 20, 'price': 30}, opt={'cost_per_unit': 30, 'fixed_costs': 30})
def revenue_calculator(args):
    units = K.integer(args, 'units', 0, 10 ** 12)
    price = K.dec(args, 'price', 0, 10 ** 15)
    cpg = K.dec(args, 'cost_per_unit', 0, 10 ** 15, 0)
    fixed = K.dec(args, 'fixed_costs', 0, 10 ** 15, 0)
    revenue = Decimal(units) * price
    profit = revenue - Decimal(units) * cpg - fixed
    margin = profit / revenue * 100 if revenue else Decimal(0)
    return NL.join([f'الإيراد: {K.fmt(revenue, 2)}', f'إجمالي التكلفة: {K.fmt(Decimal(units) * cpg + fixed, 2)}',
                    f'الربح: {K.fmt(profit, 2)}', f'الهامش: {K.fmt(margin, 2)}%'])


@tool('emi_calculator', 'قسط القرض الشهري الثابت (EMI) مع الإجماليات. الحقول: principal, annual_rate (٪), years (أو months).',
      req={'principal': 30, 'annual_rate': 20}, opt={'years': 8, 'months': 8})
def emi_calculator(args):
    p = K.dec(args, 'principal', 0, 10 ** 15)
    r = _monthly_rate(K.dec(args, 'annual_rate', 0, 1000))
    y, m = args.get('years'), args.get('months')
    if m is not None and str(m).strip():
        n = K.integer(args, 'months', 1, 1200)
    elif y is not None and str(y).strip():
        n = K.integer(args, 'years', 1, 100) * 12
    else:
        raise ValueError('years أو months مطلوب.')
    if r == 0:
        emi = p / Decimal(n)
    else:
        factor = (Decimal(1) + r) ** Decimal(n)
        emi = p * r * factor / (factor - Decimal(1))
    total = emi * Decimal(n)
    return NL.join([f'القسط الشهري (EMI): {K.fmt(emi, 2)}', f'إجمالي المدفوع: {K.fmt(total, 2)}',
                    f'إجمالي الفائدة: {K.fmt(total - p, 2)}'])


@tool('spacing_calculator', 'قياسات تباعد التصميم (8px grid): عدد الوحدات أو نسبة الشاشة أو قيمة مخصصة بالبكسل، مع أقرب مضاعفات 4 و8. الحقول: value, unit (px|units|percent)، screen (بكسل، الافتراضي 1440).',
      req={'value': 20}, opt={'unit': 10, 'screen': 8})
def spacing_calculator(args):
    v = K.dec(args, 'value', 0, 10 ** 9)
    unit = K.pick(args, 'unit', ('px', 'units', 'percent'), 'px')
    screen = K.integer(args, 'screen', 320, 10000, 1440)
    if unit == 'units':
        px = v * 8
    elif unit == 'percent':
        px = v / 100 * Decimal(screen)
    else:
        px = v
    def near(m):
        return int((px / Decimal(m)).to_integral_value(rounding=ROUND_HALF_UP)) * m
    return NL.join([f'القيمة: {K.trim(px)}px', f'أقرب مضاعف 4: {near(4)}px', f'أقرب مضاعف 8: {near(8)}px',
                    f'وحدات (8px): {K.fmt(px / 8, 1)}', f'نسبة الشاشة ({screen}px): {K.fmt(px / screen * 100, 2)}%'])


@tool('viewport_calculator', 'أبعاد فئة الشاشة (Mobile 375، Tablet 768، Laptop 1280، Desktop 1440) من نسبة عرض معينة، أو نسب الشاشة الشائعة من أبعاد. الحقول: width, height, mode (percent|ratios).',
      req={'width': 8}, opt={'height': 8, 'mode': 8})
def viewport_calculator(args):
    w = K.integer(args, 'width', 1, 10000)
    h = K.integer(args, 'height', 1, 10000, 0) if args.get('height') is not None else 0
    mode = K.pick(args, 'mode', ('percent', 'ratios'), 'percent')
    if mode == 'percent':
        classes = (('Mobile', 375), ('Tablet', 768), ('Laptop', 1280), ('Desktop', 1440))
        rows = []
        for name, base in classes:
            rows.append(f'{name} ({base}px): {K.fmt(Decimal(w) / base * 100, 2)}% من العرض و{K.fmt(Decimal(h) / base * 100, 2)}% من الارتفاع' if h else f'{name} ({base}px): {K.fmt(Decimal(w) / base * 100, 2)}%')
        return NL.join(rows)
    if not h:
        raise ValueError('height مطلوب في mode=ratios.')
    g = math.gcd(w, h)
    return f'النسبة: {w // g}:{h // g} ({K.fmt(Decimal(w) / Decimal(h), 3)}:1)'


@tool('responsive_font_calculator', 'حجم خط متجاوب: متوسط خطي بين min وmax (بكسل) عبر عرض معين بين breakpoints مع خيار التثبيت. الحقول: min_size, max_size, min_width, max_width, viewport (بكسل العرض الحالي، الافتراسب 1440), clamp (yes|no).',
      req={'min_size': 8, 'max_size': 8, 'min_width': 8, 'max_width': 8}, opt={'viewport': 8, 'clamp': 5})
def responsive_font_calculator(args):
    mn, mx = K.dec(args, 'min_size', 1, 1000), K.dec(args, 'max_size', 1, 1000)
    w0, w1 = K.integer(args, 'min_width', 1, 10000), K.integer(args, 'max_width', 1, 10000)
    if w1 <= w0:
        raise ValueError('max_width يجب أن يكون أكبر من min_width.')
    if mx < mn:
        raise ValueError('max_size يجب أن يكون أكبر من min_size.')
    vp = K.integer(args, 'viewport', 1, 10000, 1440)
    slope = (mx - mn) / Decimal(w1 - w0)
    size = mn + slope * Decimal(max(w0, min(w1, vp)) - w0)
    size = max(mn, min(mx, size))
    if K.flag(args, 'clamp'):
        v = f'clamp({K.fmt(mn, 2)}px, {K.fmt(slope * 100, 2)}vw + {K.fmt(mn - slope * Decimal(w0), 2)}px, {K.fmt(mx, 2)}px)'
    else:
        v = f'{K.fmt(size, 2)}px عند عرض {vp}px'
    return v + NL + f'المنحدر: {K.fmt(slope * 100, 2)}px لكل 100px من العرض'


@tool('grid_calculator', 'حساب شبكة CSS: عرض العمود بناءً على الحاوية والفجوات، أو الفجوة بناءً على الأعمدة، أو عدد الأعمدة. الحقول: container (بكسل), columns, gap (بكسل)، mode (columns|gaps|container).',
      req={'container': 8, 'columns': 4, 'gap': 8}, opt={'mode': 10})
def grid_calculator(args):
    container = K.integer(args, 'container', 1, 100000)
    cols = K.integer(args, 'columns', 1, 24)
    gap = K.integer(args, 'gap', 0, 10000)
    mode = K.pick(args, 'mode', ('columns', 'gaps', 'container'), 'columns')
    if mode == 'columns':
        w = (container - gap * (cols - 1)) / Decimal(cols)
        return f'عرض العمود: {K.fmt(w, 2)}px' + NL + f'الصيغة: ({container} - {gap}×{cols - 1}) ÷ {cols}'
    if mode == 'gaps':
        g = (container - cols * 100) / Decimal(max(cols - 1, 1))
        return f'الفجوة لعرض عمود 100px: {K.fmt(g, 2)}px'
    need = cols * 100 + gap * (cols - 1)
    return f'الحد الأدنى للحاوية (أعمدة 100px): {need}px'


@tool('dpi_calculator', 'حساب DPI/PPI من الأبعاد والدقة، أو أبعاد الطباعة من البكسل وDPI. الحقول: width, height, diagonal_inches, mode (dpi|print).',
      req={'width': 8, 'height': 8, 'diagonal_inches': 8}, opt={'mode': 8})
def dpi_calculator(args):
    w = K.integer(args, 'width', 1, 100000)
    h = K.integer(args, 'height', 1, 100000)
    diag = K.dec(args, 'diagonal_inches', 0.01, 1000)
    if K.pick(args, 'mode', ('dpi', 'print'), 'dpi') == 'dpi':
        dpi = Decimal(math.hypot(w, h)) / diag
        return NL.join([f'DPI/PPI: {K.fmt(dpi, 1)}', f'النسبة: {w}:{h}', f'عدد البكسل: {w * h:,}'])
    inches_w = Decimal(w) / Decimal(300)
    inches_h = Decimal(h) / Decimal(300)
    return NL.join([f'عند 300 DPI: {K.fmt(inches_w, 2)}×{K.fmt(inches_h, 2)} بوصة',
                    f'عند 150 DPI: {K.fmt(Decimal(w) / 150, 2)}×{K.fmt(Decimal(h) / 150, 2)} بوصة'])


@tool('aspect_ratio_calculator', 'حساب أبعاد التناسب: البعد الناقص من النسبة (16:9 وغيرها) أو تبسيط النسبة. الحقول: width, height, ratio (مثل 16:9)، mode (missing|simplify).',
      req={'width': 8}, opt={'height': 8, 'ratio': 12, 'mode': 10})
def aspect_ratio_calculator(args):
    w = K.integer(args, 'width', 1, 100000)
    h = K.integer(args, 'height', 1, 100000, 0) if args.get('height') is not None else 0
    has_ratio = bool(K.opt(args, 'ratio', '', 12).strip())
    mode = K.pick(args, 'mode', ('missing', 'simplify'), 'missing' if has_ratio else 'simplify')
    if mode == 'simplify':
        if not h:
            raise ValueError('height مطلوب في mode=simplify.')
        g = math.gcd(w, h)
        return f'النسبة: {w // g}:{h // g} ({K.fmt(Decimal(w) / Decimal(h), 3)}:1)'
    r = K.need(args, 'ratio', limit=12).strip()
    m = re.fullmatch(r'([0-9]+)[:xX]([0-9]+)', r)
    if not m or int(m.group(2)) == 0:
        raise ValueError('ratio غير صالح (مثل 16:9).')
    rx, ry = int(m.group(1)), int(m.group(2))
    if h:
        return f'العرض من الارتفاع {h} عند {rx}:{ry}: {K.fmt(Decimal(h) * rx / ry, 2)}px'
    return f'الارتفاع من العرض {w} عند {rx}:{ry}: {K.fmt(Decimal(w) * ry / rx, 2)}px'


@tool('px_to_rem', 'تحويل px إلى rem أو العكس (الأساس الافتراضي 16px). الحقول: value, base (بكسل، الافتراضي 16)، mode (px_to_rem|rem_to_px).',
      req={'value': 20}, opt={'base': 8, 'mode': 12})
def px_to_rem(args):
    v = K.dec(args, 'value', -10 ** 9, 10 ** 9)
    base = K.dec(args, 'base', 1, 1000, 16)
    if K.pick(args, 'mode', ('px_to_rem', 'rem_to_px'), 'px_to_rem') == 'px_to_rem':
        return f'{K.trim(v)}px = {K.fmt(v / base, 4)}rem'
    return f'{K.trim(v)}rem = {K.fmt(v * base, 2)}px'


FUNCS, S = _T.register(globals())
_IMPL = _T.impl
