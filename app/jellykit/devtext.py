'''Batch-3 text tools: line operations, counters, extraction, cleaning, number and amount words, Unicode, Markdown.

Pure local computation (stdlib only): no network, no files, no processes, no eval. Heuristic tools (sentences,
phone numbers, redaction) say so in their description. Every tool goes through the gated registry path in
_common.Table; none of the tools calls another public tool.
'''
from __future__ import annotations

import random
import re
import unicodedata
from decimal import ROUND_HALF_UP, Decimal

from . import _common as K

_T = K.Table()
tool = _T.tool
NL = chr(10)
TAB = chr(9)
_EOL = re.compile(r'\r\n|\r|\n')
_ASCII_LOWER = str.maketrans('ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz')
_D = '[0-9' + chr(0x660) + '-' + chr(0x669) + chr(0x6F0) + '-' + chr(0x6F9) + ']'


def _norm(s):
    return _EOL.sub(NL, s)


def _lines(s):
    parts = _EOL.split(s)
    if len(parts) > 1 and parts[-1] == '':
        parts.pop()
    return parts


# ------------------------------------------------------------------ line tools
@tool('sort_lines', 'ترتيب الأسطر أبجديًا أو رقميًا أو حسب الطول. الحقول: text, order (asc|desc), mode (alpha|numeric|length), ignore_case (yes|no).',
      req={'text': 20000}, opt={'order': 8, 'mode': 10, 'ignore_case': 5})
def sort_lines(args):
    lines = _lines(K.need(args, 'text'))
    order = K.pick(args, 'order', ('asc', 'desc'), 'asc')
    mode = K.pick(args, 'mode', ('alpha', 'numeric', 'length'), 'alpha')
    ic = K.flag(args, 'ignore_case')
    if mode == 'numeric':
        keys = [K.parse_decimal(x, 'السطر ' + str(i)) for i, x in enumerate(lines, 1)]
    elif mode == 'length':
        keys = [len(x) for x in lines]
    else:
        keys = [x.casefold() if ic else x for x in lines]
    pairs = sorted(zip(keys, lines), key=lambda p: p[0], reverse=(order == 'desc'))
    return NL.join(p[1] for p in pairs)


@tool('shuffle_lines', 'خلط ترتيب الأسطر عشوائيًا (عشوائية عادية غير مناسبة للأمان). seed اختياري لنتيجة قابلة للتكرار. الحقول: text, seed.',
      req={'text': 20000}, opt={'seed': 60})
def shuffle_lines(args):
    lines = _lines(K.need(args, 'text'))
    seed = K.opt(args, 'seed', '', 60)
    rnd = random.Random(seed) if seed else random.Random()
    rnd.shuffle(lines)
    return NL.join(lines)


@tool('reverse_lines', 'عكس ترتيب الأسطر (الأخير أولًا). الحقول: text.', req={'text': 20000})
def reverse_lines(args):
    return NL.join(reversed(_lines(K.need(args, 'text'))))


@tool('remove_duplicate_lines', 'حذف الأسطر المكررة مع إبقاء أول ظهور. الحقول: text, ignore_case (yes|no), trim (yes|no: تجاهل المسافات الطرفية عند المقارنة).',
      req={'text': 20000}, opt={'ignore_case': 5, 'trim': 5})
def remove_duplicate_lines(args):
    lines = _lines(K.need(args, 'text'))
    ic, tr = K.flag(args, 'ignore_case'), K.flag(args, 'trim')
    seen, out = set(), []
    for line in lines:
        k = line.strip() if tr else line
        if ic:
            k = k.casefold()
        if k not in seen:
            seen.add(k)
            out.append(line)
    return NL.join(out)


@tool('remove_empty_lines', 'حذف الأسطر الفارغة أو التي فيها مسافات فقط. الحقول: text.', req={'text': 20000})
def remove_empty_lines(args):
    return NL.join(x for x in _lines(K.need(args, 'text')) if x.strip())


@tool('remove_extra_spaces', 'دمج المسافات والتابات المتتالية في مسافة واحدة وإزالة مسافات أطراف كل سطر. الحقول: text.', req={'text': 20000})
def remove_extra_spaces(args):
    return NL.join(re.sub(r'[ \t\u00a0\u3000]+', ' ', x).strip(' ') for x in _lines(K.need(args, 'text')))


@tool('trim_whitespace', 'إزالة المسافات من أطراف النص. الحقول: text, scope (lines|text), side (both|start|end).',
      req={'text': 20000}, opt={'scope': 8, 'side': 8})
def trim_whitespace(args):
    s = K.need(args, 'text')
    scope = K.pick(args, 'scope', ('lines', 'text'), 'lines')
    side = K.pick(args, 'side', ('both', 'start', 'end'), 'both')
    cut = {'both': str.strip, 'start': str.lstrip, 'end': str.rstrip}[side]
    if scope == 'text':
        return cut(_norm(s))
    return NL.join(cut(x) for x in _lines(s))


@tool('line_numbers', 'إضافة أرقام لبداية كل سطر. الحقول: text, start (رقم البداية، الافتراضي 1), separator (الفاصل، الافتراضي ": ").',
      req={'text': 20000}, opt={'start': 10, 'separator': 20})
def line_numbers(args):
    lines = _lines(K.need(args, 'text'))
    start = K.integer(args, 'start', -1000000, 1000000, 1)
    sep = K.opt(args, 'separator', ': ', 20)
    w = max(len(str(start)), len(str(start + len(lines) - 1)))
    return NL.join(str(start + i).rjust(w) + sep + x for i, x in enumerate(lines))


# ------------------------------------------------------------------ counters
@tool('line_counter', 'عدّ الأسطر (الكل، غير الفارغة، الفارغة) وأطول سطر. الحقول: text.', req={'text': 20000})
def line_counter(args):
    lines = _lines(K.need(args, 'text'))
    nonempty = sum(1 for x in lines if x.strip())
    longest = max(range(len(lines)), key=lambda i: len(lines[i]))
    return (f'الأسطر: {len(lines)} | غير الفارغة: {nonempty} | الفارغة: {len(lines) - nonempty} | '
            f'أطول سطر: {len(lines[longest])} حرفًا (السطر {longest + 1})')


@tool('character_counter', 'عدّ الأحرف: الكل، بدون مسافات، حروف، أرقام، مسافات، علامات ترقيم (بنقاط يونيكود). الحقول: text.', req={'text': 20000})
def character_counter(args):
    s = K.need(args, 'text')
    letters = sum(1 for c in s if c.isalpha())
    digits = sum(1 for c in s if unicodedata.category(c) == 'Nd')
    spaces = sum(1 for c in s if c.isspace())
    punct = sum(1 for c in s if unicodedata.category(c).startswith('P'))
    return (f'الأحرف: {len(s)} | بدون مسافات: {len(s) - spaces} | حروف: {letters} | أرقام: {digits} | '
            f'مسافات: {spaces} | علامات ترقيم: {punct} | أسطر: {len(_lines(s))}')


_SENT_END = re.compile(r'[.!?؟…]+["\)\]]*(?=\s|$)')


@tool('sentence_counter', 'عدّ الجمل بالتقدير (تنتهي بـ . ! ? ؟ …؛ الاختصارات مثل Dr. قد تُحسب جملًا) ومتوسط الكلمات في الجملة. الحقول: text.',
      req={'text': 20000})
def sentence_counter(args):
    s = K.need(args, 'text')
    n = len([p for p in _SENT_END.split(s) if p.strip()])
    w = len(s.split())
    return f'الجمل: {n} | الكلمات: {w} | متوسط الكلمات في الجملة: {K.fmt(Decimal(w) / Decimal(n), 1)}'


@tool('paragraph_counter', 'عدّ الفقرات (يفصل بينها سطر فارغ) ومتوسط الكلمات في الفقرة. الحقول: text.', req={'text': 20000})
def paragraph_counter(args):
    parts = [p for p in re.split(r'\n\s*\n', _norm(K.need(args, 'text'))) if p.strip()]
    w = sum(len(p.split()) for p in parts)
    return f'الفقرات: {len(parts)} | الكلمات: {w} | متوسط الكلمات في الفقرة: {K.fmt(Decimal(w) / Decimal(len(parts)), 1)}'


@tool('reading_time', 'تقدير وقت القراءة. الحقول: text, wpm (كلمات في الدقيقة، من 50 إلى 1000، الافتراضي 200).',
      req={'text': 20000}, opt={'wpm': 6})
def reading_time(args):
    words = len(K.need(args, 'text').split())
    wpm = K.integer(args, 'wpm', 50, 1000, 200)
    secs = (words * 60 + wpm // 2) // wpm
    return f'وقت القراءة: {secs // 60} دقيقة و{secs % 60} ثانية ({words} كلمة بسرعة {wpm} كلمة/دقيقة)'


# ------------------------------------------------------------------ find, replace, diff
@tool('find_replace', 'بحث واستبدال حرفي (ليس تعبيرًا نمطيًا) مع عدد الاستبدالات. الحقول: text, find, replace (الافتراضي فارغ), ignore_case (yes|no), whole_word (yes|no).',
      req={'text': 20000, 'find': 1000}, opt={'replace': 5000, 'ignore_case': 5, 'whole_word': 5})
def find_replace(args):
    s = K.need(args, 'text')
    find = K.txt(args.get('find'), 'find', 1000)
    if not find:
        raise ValueError('find مطلوب.')
    rep = K.txt(args.get('replace'), 'replace', 5000)
    pat = re.escape(find)
    if K.flag(args, 'whole_word'):
        pat = r'(?<!\w)' + pat + r'(?!\w)'
    rx = re.compile(pat, re.IGNORECASE if K.flag(args, 'ignore_case') else 0)
    n = len(rx.findall(s))
    if len(s) + n * max(len(rep) - len(find), 0) > 100000:
        raise ValueError('ناتج الاستبدال سيكون أطول من الحد المسموح.')
    return f'عدد الاستبدالات: {n}' + NL + NL + rx.sub(lambda m: rep, s)


def _diff(a, b):
    n, m = len(a), len(b)
    t = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(n - 1, -1, -1):
        for j in range(m - 1, -1, -1):
            t[i][j] = t[i + 1][j + 1] + 1 if a[i] == b[j] else max(t[i + 1][j], t[i][j + 1])
    i = j = 0
    out = []
    while i < n and j < m:
        if a[i] == b[j]:
            out.append(('=', a[i]))
            i += 1
            j += 1
        elif t[i + 1][j] >= t[i][j + 1]:
            out.append(('-', a[i]))
            i += 1
        else:
            out.append(('+', b[j]))
            j += 1
    out += [('-', x) for x in a[i:]] + [('+', x) for x in b[j:]]
    return out


@tool('text_diff', 'مقارنة نصين سطرًا بسطر (أطول تتابع مشترك): + مضاف، - محذوف. الحقول: a (الأصل), b (الجديد).',
      req={'a': 20000, 'b': 20000})
def text_diff(args):
    a, b = _lines(K.need(args, 'a')), _lines(K.need(args, 'b'))
    if (len(a) + 1) * (len(b) + 1) > 1000000:
        raise ValueError('عدد الأسطر كبير جدًا للمقارنة.')
    if a == b:
        return 'النصان متطابقان.'
    d = _diff(a, b)
    adds, dels = sum(1 for k, _ in d if k == '+'), sum(1 for k, _ in d if k == '-')
    head = f'إضافات: {adds} | حذف: {dels} | دون تغيير: {len(d) - adds - dels}'
    mark = {'=': '  ', '-': '- ', '+': '+ '}
    return head + NL + NL.join(mark[k] + x for k, x in d)


# ------------------------------------------------------------------ words and phrases
@tool('duplicate_word_finder', 'إيجاد الكلمات المكررة وعدد تكرار كل منها (دون حساسية للحالة؛ الفاصلة العليا تفصل الكلمة). الحقول: text.',
      req={'text': 20000})
def duplicate_word_finder(args):
    words = [w.casefold() for w in K.WORD.findall(K.need(args, 'text'))]
    counts, first = {}, {}
    for i, w in enumerate(words):
        counts[w] = counts.get(w, 0) + 1
        first.setdefault(w, i)
    dup = sorted((w for w, c in counts.items() if c > 1), key=lambda w: (-counts[w], first[w]))
    return NL.join(f'{w}: {counts[w]}' for w in dup) if dup else 'لا كلمات مكررة.'


@tool('repeated_phrase_finder', 'إيجاد العبارات (n كلمات متتالية) التي تتكرر. الحقول: text, n (من 2 إلى 8، الافتراضي 3), min_count (الافتراضي 2).',
      req={'text': 20000}, opt={'n': 3, 'min_count': 4})
def repeated_phrase_finder(args):
    words = [w.casefold() for w in K.WORD.findall(K.need(args, 'text'))]
    n = K.integer(args, 'n', 2, 8, 3)
    mc = K.integer(args, 'min_count', 2, 1000, 2)
    counts, first = {}, {}
    for i in range(len(words) - n + 1):
        g = ' '.join(words[i:i + n])
        counts[g] = counts.get(g, 0) + 1
        first.setdefault(g, i)
    rep = sorted((g for g, c in counts.items() if c >= mc), key=lambda g: (-counts[g], first[g]))[:30]
    return NL.join(f'{g}: {counts[g]}' for g in rep) if rep else 'لا عبارات مكررة.'


_HASHTAG = re.compile(r'(?<![\w#&])#(\w*[^\W\d_]\w*)')
_MENTION = re.compile(r'(?<![\w@.])@(\w{1,50})')
_NUMBER = re.compile(r'(?<![\w.,])[-+]?(?:' + _D + r'{1,3}(?:,' + _D + r'{3})+|' + _D + r'+)(?:[.]' + _D + r'+)?')
_PHONE = re.compile(r'(?<![\w+(])[+(]?[0-9][0-9 ().-]{5,20}[0-9](?!\w)')
_DATEISH = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}|[0-9]{1,2}[./-][0-9]{1,2}[./-][0-9]{2,4}')


def _unique(items):
    seen, out = set(), []
    for x in items:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out


def _phones(s):
    out = []
    for m in _PHONE.finditer(s):
        t = m.group(0).strip()
        digits = sum(c.isdigit() for c in t)
        if 7 <= digits <= 15 and not _DATEISH.fullmatch(t):
            out.append(t)
    return out


@tool('extract_hashtags', 'استخراج الوسوم #hashtag بدون تكرار بترتيب الظهور (الوسم يحتاج حرفًا واحدًا على الأقل). الحقول: text.', req={'text': 20000})
def extract_hashtags(args):
    found = _unique('#' + m.group(1) for m in _HASHTAG.finditer(K.need(args, 'text')))
    return NL.join(found) if found else 'لا نتائج.'


@tool('extract_mentions', 'استخراج الإشارات @user بدون تكرار (عناوين البريد لا تُحسب إشارات). الحقول: text.', req={'text': 20000})
def extract_mentions(args):
    found = _unique('@' + m.group(1) for m in _MENTION.finditer(K.need(args, 'text')))
    return NL.join(found) if found else 'لا نتائج.'


@tool('extract_numbers', 'استخراج الأرقام (مع الإشارة والفاصل العشري وفاصل الآلاف) وعددها ومجموعها. الحقول: text.', req={'text': 20000})
def extract_numbers(args):
    found = [m.group(0) for m in _NUMBER.finditer(K.need(args, 'text'))]
    if not found:
        return 'لا نتائج.'
    total = sum((K.parse_decimal(x) for x in found), Decimal(0))
    return NL.join(found) + NL + f'العدد: {len(found)} | المجموع: {K.trim(total)}'


@tool('extract_phone_numbers', 'استخراج أرقام الهاتف بالتقدير (7 إلى 15 رقمًا غربيًا؛ تُستبعد التواريخ). قد تفوته صيغ وتلتقط أرقامًا ليست هواتف. الحقول: text.',
      req={'text': 20000})
def extract_phone_numbers(args):
    found = _unique(_phones(K.need(args, 'text')))
    return NL.join(found) if found else 'لا نتائج.'


# ------------------------------------------------------------------ numbers and amounts in words (English, US style)
_ONES = ('zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen '
         'seventeen eighteen nineteen').split()
_TENS = ('', '', 'twenty', 'thirty', 'forty', 'fifty', 'sixty', 'seventy', 'eighty', 'ninety')
_SCALES = ('', 'thousand', 'million', 'billion', 'trillion', 'quadrillion')
_CURR = {'usd': ('dollar', 'dollars', 'cent', 'cents', 2), 'eur': ('euro', 'euros', 'cent', 'cents', 2),
         'gbp': ('pound', 'pounds', 'penny', 'pence', 2), 'sar': ('riyal', 'riyals', 'halala', 'halalas', 2),
         'aed': ('dirham', 'dirhams', 'fils', 'fils', 2), 'egp': ('pound', 'pounds', 'piastre', 'piastres', 2),
         'jpy': ('yen', 'yen', '', '', 0)}


def _below_1000(n):
    out = []
    if n >= 100:
        out.append(_ONES[n // 100] + ' hundred')
        n %= 100
    if n >= 20:
        out.append(_TENS[n // 10] + ('-' + _ONES[n % 10] if n % 10 else ''))
    elif n > 0:
        out.append(_ONES[n])
    return ' '.join(out)


def _int_words(n):
    if n == 0:
        return 'zero'
    groups, i = [], 0
    while n:
        n, g = divmod(n, 1000)
        if g:
            groups.append((_below_1000(g) + ' ' + _SCALES[i]).strip())
        i += 1
    return ' '.join(reversed(groups))


@tool('number_to_words', 'تحويل رقم إلى كلمات إنجليزية (نمط أمريكي بلا and): حتى 15 خانة صحيحة، والكسور رقمًا برقم. الحقول: number.',
      req={'number': 60})
def number_to_words(args):
    d = K.parse_decimal(K.need(args, 'number', limit=60))
    s = format(d, 'f')
    neg = s.startswith('-')
    ip, _, fp = s.lstrip('+-').partition('.')
    if len(ip.lstrip('0')) > 15 or len(fp) > 20:
        raise ValueError('الرقم كبير جدًا (الحد 15 خانة صحيحة و20 خانة عشرية).')
    words = _int_words(int(ip or '0'))
    if fp:
        words += ' point ' + ' '.join(_ONES[int(c)] for c in fp)
    return ('minus ' if neg and d != 0 else '') + words


@tool('amount_in_words', 'كتابة مبلغ مالي بالكلمات الإنجليزية (للشيكات والفواتير): يُقرّب للوحدة الصغرى (نصف لأعلى). الحقول: amount, currency (usd|eur|gbp|sar|aed|egp|jpy، الافتراضي usd).',
      req={'amount': 40}, opt={'currency': 5})
def amount_in_words(args):
    one, many, m1, mm, places = _CURR[K.pick(args, 'currency', tuple(_CURR), 'usd')]
    d = K.dec(args, 'amount', -999999999999999, 999999999999999)
    q = abs(d).quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
    major = int(q)
    minor = int((q - major) * 100) if places else 0
    parts = []
    if major or not minor:
        parts.append(_int_words(major) + ' ' + (one if major == 1 else many))
    if minor:
        parts.append(_int_words(minor) + ' ' + (m1 if minor == 1 else mm))
    s = ' and '.join(parts)
    if d < 0 and (major or minor):
        s = 'minus ' + s
    return s[:1].upper() + s[1:]


# ------------------------------------------------------------------ HTML and entities
_ENT = {'amp': 38, 'lt': 60, 'gt': 62, 'quot': 34, 'apos': 39, 'nbsp': 160, 'copy': 169, 'reg': 174, 'trade': 8482,
        'euro': 8364, 'pound': 163, 'yen': 165, 'cent': 162, 'sect': 167, 'deg': 176, 'plusmn': 177, 'times': 215,
        'divide': 247, 'hellip': 8230, 'mdash': 8212, 'ndash': 8211, 'lsquo': 8216, 'rsquo': 8217, 'ldquo': 8220,
        'rdquo': 8221, 'laquo': 171, 'raquo': 187, 'bull': 8226, 'middot': 183, 'para': 182, 'larr': 8592,
        'rarr': 8594, 'uarr': 8593, 'darr': 8595, 'hearts': 9829}
_ENT_RX = re.compile(r'&(?:#([0-9]{1,7})|#[xX]([0-9a-fA-F]{1,6})|([A-Za-z][A-Za-z0-9]{1,10}));')
_TAG = re.compile(r'<(/?)([A-Za-z][A-Za-z0-9-]*)[^<>]*>|<![^<>]*>|<[?][^<>]*>')
_BLOCK = frozenset(('p div br li ul ol tr table h1 h2 h3 h4 h5 h6 section article header footer blockquote pre hr').split())


def _decode_entities(s):
    def one(m):
        d, h, name = m.groups()
        cp = _ENT.get(name) if name is not None else int(d) if d is not None else int(h, 16)
        if cp is None or cp == 0 or cp > 0x10FFFF or 0xD800 <= cp <= 0xDFFF or (cp < 32 and cp not in (9, 10, 13)):
            return m.group(0)
        return chr(cp)
    return _ENT_RX.sub(one, s)


def _drop_blocks(s, open_m, close_m, need_gt):
    out, i = [], 0
    low = s.translate(_ASCII_LOWER)
    while True:
        a = low.find(open_m, i)
        if a < 0:
            out.append(s[i:])
            break
        out.append(s[i:a])
        b = low.find(close_m, a + len(open_m))
        if b < 0:
            break
        end = low.find('>', b) if need_gt else b + len(close_m) - 1
        if end < 0:
            break
        i = end + 1
    return ''.join(out)


@tool('strip_html_tags', 'إزالة وسوم HTML مع حذف محتوى script وstyle والتعليقات وفك الكيانات الشائعة. لا يُنفّذ أي شيء ولا يتصل بشبكة. ليس مطهّر HTML للنشر. الحقول: text.',
      req={'text': 20000})
def strip_html_tags(args):
    s = K.need(args, 'text')
    s = _drop_blocks(s, '<!--', '-->', False)
    s = _drop_blocks(s, '<script', '</script', True)
    s = _drop_blocks(s, '<style', '</style', True)
    s = _TAG.sub(lambda m: NL if (m.group(2) or '').lower() in _BLOCK else '', s)
    s = _decode_entities(s)
    lines = [re.sub(r'[ \t]+', ' ', x).strip() for x in _norm(s).split(NL)]
    return re.sub(r'\n{3,}', '\n\n', NL.join(lines)).strip()


@tool('html_entities', 'ترميز النص إلى كيانات HTML. الحقول: text, mode (basic: & < > " فقط، all: وكل حرف خارج ASCII ككيان رقمي).',
      req={'text': 20000}, opt={'mode': 6})
def html_entities(args):
    s = K.need(args, 'text')
    mode = K.pick(args, 'mode', ('basic', 'all'), 'basic')
    table = {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', chr(39): '&#39;'}
    return ''.join(table.get(c) or ('&#%d;' % ord(c) if mode == 'all' and ord(c) > 126 else c) for c in s)


@tool('html_decode', 'فك كيانات HTML (الأسماء الشائعة والأرقام العشرية والسداسية) مرة واحدة فقط، ويبقي الكيان غير المعروف كما هو. الحقول: text.', req={'text': 20000})
def html_decode(args):
    return _decode_entities(K.need(args, 'text'))


# ------------------------------------------------------------------ typography, Markdown, names
@tool('smart_quotes', 'تحويل علامات الاقتباس المستقيمة إلى منحنية والفاصلة العليا إلى فاصلة منحنية. الحقول: text.', req={'text': 20000})
def smart_quotes(args):
    s = K.need(args, 'text')
    openers = '([{<' + chr(0x2014) + chr(0x2013) + '-'
    out, prev = [], ''
    for c in s:
        if c == '"':
            out.append(chr(0x201C) if prev == '' or prev.isspace() or prev in openers else chr(0x201D))
        elif c == chr(39):
            out.append(chr(0x2018) if prev == '' or prev.isspace() or prev in openers + '"' + chr(0x201C) else chr(0x2019))
        else:
            out.append(c)
        prev = c
    return ''.join(out)


_HEAD = re.compile(r'^ {0,3}(#{1,6})[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*$')
_LINK = re.compile(r'\[([^\]]*)\]\([^)]*\)')


@tool('markdown_toc', 'توليد فهرس Markdown من عناوين # (يتجاهل الكتل البرمجية وعناوين Setext) بمراسي بنمط GitHub. الحقول: text, min_level (1-6), max_level (1-6).',
      req={'text': 20000}, opt={'min_level': 2, 'max_level': 2})
def markdown_toc(args):
    lo, hi = K.integer(args, 'min_level', 1, 6, 1), K.integer(args, 'max_level', 1, 6, 6)
    if lo > hi:
        raise ValueError('min_level أكبر من max_level.')
    heads, fenced = [], False
    for line in _lines(K.need(args, 'text')):
        if line.lstrip().startswith(('```', '~~~')):
            fenced = not fenced
            continue
        m = None if fenced else _HEAD.match(line)
        if m and lo <= len(m.group(1)) <= hi:
            title = _LINK.sub(r'\1', m.group(2)).strip()
            if title:
                heads.append((len(m.group(1)), title))
    if not heads:
        raise ValueError('لا توجد عناوين ضمن المستوى المطلوب.')
    base, seen, out = min(h[0] for h in heads), {}, []
    for level, title in heads:
        slug = re.sub(r'[^\w\- ]', '', title.lower()).replace(' ', '-')
        n = seen.get(slug, 0)
        seen[slug] = n + 1
        out.append('  ' * (level - base) + '- [' + title + '](#' + slug + ('-' + str(n) if n else '') + ')')
    return NL.join(out)


_GIT_TYPES = ('feat', 'fix', 'chore', 'docs', 'refactor', 'test', 'perf', 'ci', 'build', 'hotfix', 'release', 'style')


@tool('git_branch_name', 'توليد اسم فرع Git آمن من وصف (أحرف لاتينية وأرقام فقط، حد 50 حرفًا للوصف). الحقول: text, type (feat|fix|chore|docs|refactor|test|perf|ci|build|hotfix|release|style)، issue (مثل 123 أو ABC-123).',
      req={'text': 300}, opt={'type': 10, 'issue': 20})
def git_branch_name(args):
    t = unicodedata.normalize('NFKD', K.need(args, 'text', limit=300))
    slug = re.sub(r'[^a-z0-9]+', '-', ''.join(c for c in t if not unicodedata.combining(c)).lower()).strip('-')
    if not slug:
        raise ValueError('النص لا يحتوي أحرفًا لاتينية أو أرقامًا صالحة لاسم فرع.')
    if len(slug) > 50:
        cut = slug[:51]
        slug = cut.rsplit('-', 1)[0] if '-' in cut else cut[:50]
    typ = K.opt(args, 'type', '', 10).strip().lower()
    if typ and typ not in _GIT_TYPES:
        raise ValueError('type: القيم المسموحة: ' + ', '.join(_GIT_TYPES) + '.')
    issue = K.opt(args, 'issue', '', 20).strip().lower()
    if issue and not re.fullmatch(r'[a-z0-9]+(?:-[a-z0-9]+)*', issue):
        raise ValueError('issue يجب أن يكون أحرفًا لاتينية أو أرقامًا أو شرطات.')
    return (typ + '/' if typ else '') + (issue + '-' if issue else '') + slug


@tool('hashtag_formatter', 'تحويل عبارات (كل سطر أو مقطع بفاصلة) إلى وسوم CamelCase. الحقول: text.', req={'text': 5000})
def hashtag_formatter(args):
    tags = []
    for item in re.split(r'[,\n\u060c]', K.need(args, 'text', limit=5000)):
        words = K.WORD.findall(item)
        if not words:
            continue
        tag = '#' + ''.join(w[:1].upper() + w[1:] for w in words)
        if not any(c.isalpha() for c in tag):
            raise ValueError('الوسم يحتاج حرفًا واحدًا على الأقل: ' + item.strip()[:40])
        if tag not in tags:
            tags.append(tag)
    if not tags:
        raise ValueError('لا كلمات صالحة للوسوم.')
    return ' '.join(tags)


@tool('regex_escape', 'تهريب المحارف الخاصة لتعبير نمطي. لا ينفّذ تعبيرًا نمطيًا. الحقول: text, flavor (python|js، الافتراضي python).',
      req={'text': 5000}, opt={'flavor': 8})
def regex_escape(args):
    s = K.need(args, 'text', limit=5000)
    if K.pick(args, 'flavor', ('python', 'js'), 'python') == 'python':
        return re.escape(s)
    return re.sub(r'[.*+?^${}()|[\]\\/]', lambda m: chr(92) + m.group(0), s)


# ------------------------------------------------------------------ redaction (heuristic)
_R_EMAIL = re.compile(r'(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:[.][A-Za-z0-9-]+)*[.][A-Za-z]{2,}')
_R_URL = re.compile(r'https?://[^\s<>]+', re.IGNORECASE)
_R_CARD = re.compile(r'(?<![0-9])(?:[0-9][ -]?){12,18}[0-9](?![0-9])')
_R_IP = re.compile(r'(?<![0-9.])(?:[0-9]{1,3}[.]){3}[0-9]{1,3}(?![0-9])')
_REDACT_TYPES = ('email', 'phone', 'card', 'ip', 'url')


def _luhn_ok(digits):
    total = 0
    for i, c in enumerate(reversed(digits)):
        n = int(c)
        if i % 2:
            n = n * 2 - 9 if n > 4 else n * 2
        total += n
    return total % 10 == 0


@tool('text_redactor', 'حجب البيانات الحساسة من النص بالتقدير: بريد ورابط وهاتف وبطاقة (يتطلب نجاح فحص Luhn) وIPv4. قائمة معدّلة فقط: ليست ضمانًا كاملًا، راجع النتيجة قبل النشر. الحقول: text, types (من: email,phone,card,ip,url، الافتراضي الكل).',
      req={'text': 20000}, opt={'types': 60})
def text_redactor(args):
    s = K.need(args, 'text')
    raw = K.opt(args, 'types', ','.join(_REDACT_TYPES), 60)
    types = [x.strip().lower() for x in raw.split(',') if x.strip()]
    bad = [x for x in types if x not in _REDACT_TYPES]
    if bad or not types:
        raise ValueError('types: القيم المسموحة: ' + ', '.join(_REDACT_TYPES) + '.')
    count = [0]

    def hit(token, keep=''):
        count[0] += 1
        return token + keep

    if 'email' in types:
        s = _R_EMAIL.sub(lambda m: hit('[EMAIL]'), s)
    if 'url' in types:
        def url(m):
            core = m.group(0)
            body = core.rstrip('.,;:!?)]' + chr(39) + chr(34))
            return hit('[URL]', core[len(body):])
        s = _R_URL.sub(url, s)
    if 'card' in types:
        def card(m):
            digits = ''.join(c for c in m.group(0) if c.isdigit())
            return hit('[CARD]') if 13 <= len(digits) <= 19 and _luhn_ok(digits) else m.group(0)
        s = _R_CARD.sub(card, s)
    if 'ip' in types:
        def ip(m):
            return hit('[IP]') if all(int(p) <= 255 for p in m.group(0).split('.')) else m.group(0)
        s = _R_IP.sub(ip, s)
    if 'phone' in types:
        def phone(m):
            t = m.group(0).strip()
            digits = sum(c.isdigit() for c in t)
            return hit('[PHONE]') if 7 <= digits <= 15 and not _DATEISH.fullmatch(t) else m.group(0)
        s = _PHONE.sub(phone, s)
    return f'عدد الحالات المحجوبة: {count[0]}' + NL + NL + s


# ------------------------------------------------------------------ Unicode styles
_SMALL = {chr(97 + i): chr(c) for i, c in enumerate(
    [0x1D00, 0x299, 0x1D04, 0x1D05, 0x1D07, 0xA730, 0x262, 0x29C, 0x26A, 0x1D0A, 0x1D0B, 0x29F, 0x1D0D, 0x274,
     0x1D0F, 0x1D18, 0x1EB, 0x280, 0xA731, 0x1D1B, 0x1D1C, 0x1D20, 0x1D21, 0x78, 0x28F, 0x1D22])}
_UNSMALL = {v: k for k, v in _SMALL.items() if v != k}
_FLIP = {c: chr(v) for c, v in zip('abcdefghijklmnopqrstuvwxyz', [
    0x250, 0x71, 0x254, 0x70, 0x1DD, 0x25F, 0x183, 0x265, 0x1D09, 0x27E, 0x29E, 0x6C, 0x26F, 0x75, 0x6F, 0x64,
    0x62, 0x279, 0x73, 0x287, 0x6E, 0x28C, 0x28D, 0x78, 0x28E, 0x7A])}
_FLIP.update({'0': '0', '1': chr(0x196), '2': chr(0x1105), '3': chr(0x190), '4': chr(0x3123), '5': chr(0x3DB),
              '6': '9', '7': chr(0x3125), '8': '8', '9': '6', '.': chr(0x2D9), ',': chr(39), chr(39): ',',
              '?': chr(0xBF), '!': chr(0xA1), '(': ')', ')': '(', '[': ']', ']': '[', '{': '}', '}': '{',
              '<': '>', '>': '<', '_': chr(0x203E), '&': chr(0x214B)})
_STYLES = {'bold': (0x1D400, 0x1D41A, 0x1D7CE), 'italic': (0x1D434, 0x1D44E, None),
           'bold_italic': (0x1D468, 0x1D482, None), 'sans': (0x1D5A0, 0x1D5BA, 0x1D7E2),
           'sans_bold': (0x1D5D4, 0x1D5EE, 0x1D7EC), 'monospace': (0x1D670, 0x1D68A, 0x1D7F6)}
_MARKS = {'strikethrough': chr(0x336), 'underline': chr(0x332)}
_DECOR = {c: None for c in (0x332, 0x333, 0x335, 0x336, 0x337, 0x338)}


@tool('small_caps_text', 'تحويل الحروف اللاتينية إلى حروف صغيرة من يونيكود (مثل ᴀ ʙ ᴄ). الحقول: text.', req={'text': 20000})
def small_caps_text(args):
    return ''.join(_SMALL.get(c.lower(), c) if c.isascii() else c for c in K.need(args, 'text'))


@tool('upside_down_text', 'قلب النص اللاتيني رأسًا على عقب بأحرف وأرقام مقلوبة من يونيكود (الأحرف الكبيرة تُقلب كصغيرة، وغير اللاتيني يبقى كما هو). الحقول: text.',
      req={'text': 20000})
def upside_down_text(args):
    return ''.join(_FLIP.get(c.lower(), c) if c.isascii() else c for c in reversed(K.need(args, 'text')))


def _style_char(c, up, lo, dg):
    if 'A' <= c <= 'Z':
        return chr(up + ord(c) - 65)
    if 'a' <= c <= 'z':
        return chr(0x210E) if (up == 0x1D434 and c == 'h') else chr(lo + ord(c) - 97)
    if '0' <= c <= '9' and dg:
        return chr(dg + ord(c) - 48)
    return c


@tool('fancy_text_generator', 'نص بخطوط يونيكود زخرفية للأحرف اللاتينية والأرقام (تظهر بشكل مختلف حسب الخط وقد لا تقرأها قارئات الشاشة). الحقول: text, style (bold|italic|bold_italic|sans|sans_bold|monospace|strikethrough|underline).',
      req={'text': 5000, 'style': 20})
def fancy_text_generator(args):
    s = K.need(args, 'text', limit=5000)
    style = K.pick(args, 'style', tuple(_STYLES) + tuple(_MARKS), 'bold')
    if style in _MARKS:
        return ''.join(c if c.isspace() else c + _MARKS[style] for c in s)
    up, lo, dg = _STYLES[style]
    return ''.join(_style_char(c, up, lo, dg) for c in s)


@tool('fancy_to_plain_text', 'تحويل النص الزخرفي (خطوط رياضية وعريضة العرض ومحارف دائرية وشطب وخط تحتي والحروف الصغيرة اللاتينية) إلى نص عادي بتطبيع NFKC. الحقول: text.', req={'text': 20000})
def fancy_to_plain_text(args):
    s = unicodedata.normalize('NFKC', K.need(args, 'text')).translate(_DECOR)
    return ''.join(_UNSMALL.get(c, c) for c in s)


# ------------------------------------------------------------------ Unicode inspection and conversion
@tool('unicode_inspector', 'فحص كل حرف في النص (حتى 200 حرف): رقمه في يونيكود واسمه وفئته وبايتات UTF-8. الحقول: text.', req={'text': 200})
def unicode_inspector(args):
    rows = []
    for c in K.need(args, 'text', limit=200):
        name = unicodedata.name(c, '(بلا اسم)')
        rows.append(f'U+{ord(c):04X} | {name} | {unicodedata.category(c)} | UTF-8: ' + c.encode('utf-8').hex(' ').upper())
    return NL.join(rows)


@tool('code_point_converter', 'تحويل نص إلى نقاط الترميز U+XXXX أو العكس. الحقول: text, mode (to|from، الافتراضي to).',
      req={'text': 5000}, opt={'mode': 6})
def code_point_converter(args):
    s = K.need(args, 'text', limit=5000)
    if K.pick(args, 'mode', ('to', 'from'), 'to') == 'to':
        return ' '.join(f'U+{ord(c):04X}' for c in s)
    out = []
    for tok in re.split(r'[\s,]+', s.strip()):
        h = tok[2:] if tok[:2].lower() in ('u+', '0x') else tok
        if not re.fullmatch(r'[0-9A-Fa-f]{1,6}', h):
            raise ValueError('رمز غير صالح: ' + tok[:20])
        cp = int(h, 16)
        if cp > 0x10FFFF or 0xD800 <= cp <= 0xDFFF:
            raise ValueError('نقطة ترميز خارج النطاق: ' + tok[:20])
        out.append(chr(cp))
    return ''.join(out)


_ASCII_BASES = {'dec': (10, r'[0-9]{1,3}'), 'hex': (16, r'[0-9A-Fa-f]{1,2}'), 'bin': (2, r'[01]{1,8}'), 'oct': (8, r'[0-7]{1,3}')}


@tool('ascii_converter', 'تحويل نص ASCII إلى أكواد (عشرية أو سداسية أو ثنائية أو ثمانية) أو العكس. الحقول: text, mode (encode|decode), base (dec|hex|bin|oct).',
      req={'text': 5000}, opt={'mode': 8, 'base': 4})
def ascii_converter(args):
    s = K.need(args, 'text', limit=5000)
    base, pat = _ASCII_BASES[K.pick(args, 'base', tuple(_ASCII_BASES), 'dec')]
    if K.pick(args, 'mode', ('encode', 'decode'), 'encode') == 'encode':
        out = []
        for c in s:
            o = ord(c)
            if o > 127:
                raise ValueError(f'حرف غير ASCII: U+{o:04X}')
            out.append({10: str(o), 16: f'{o:02X}', 2: f'{o:08b}', 8: f'{o:03o}'}[base])
        return ' '.join(out)
    out = []
    for tok in s.split():
        if not re.fullmatch(pat, tok) or int(tok, base) > 127:
            raise ValueError('كود غير صالح: ' + tok[:20])
        out.append(chr(int(tok, base)))
    return ''.join(out)


_VIS = {' ': chr(0xB7), TAB: chr(0x2192), chr(13): chr(0x240D), chr(0xA0): chr(0x237D), chr(0x200B): '[ZWSP]',
        chr(0x200C): '[ZWNJ]', chr(0x200D): '[ZWJ]', chr(0xFEFF): '[BOM]', chr(0x2009): '[THIN]',
        chr(0x3000): '[IDEOGRAPHIC SPACE]'}


@tool('whitespace_visualizer', 'إظهار المسافات والمحارف الخفية: مسافة · تاب → سطر جديد ↵ ومسافة غير منقسمة ⍽ ومسافات عديمة العرض [ZWSP]. الحقول: text.', req={'text': 20000})
def whitespace_visualizer(args):
    return ''.join(chr(0x21B5) + NL if c == NL else _VIS.get(c, c) for c in K.need(args, 'text'))


# ------------------------------------------------------------------ generation and analysis
_LOREM = ('lorem ipsum dolor sit amet consectetur adipiscing elit sed do eiusmod tempor incididunt ut labore et '
          'dolore magna aliqua enim ad minim veniam quis nostrud exercitation ullamco laboris nisi aliquip ex ea '
          'commodo consequat duis aute irure in reprehenderit voluptate velit esse cillum fugiat nulla pariatur '
          'excepteur sint occaecat cupidatat non proident sunt culpa qui officia deserunt mollit anim id est '
          'laborum').split()


@tool('lorem_ipsum', 'توليد نص Lorem Ipsum قابل للتكرار (نفس seed يعطي نفس النص). الحقول: paragraphs (1-20، الافتراضي 3), sentences (1-12، الافتراضي 5), seed, classic_start (yes|no).',
      opt={'paragraphs': 3, 'sentences': 3, 'seed': 60, 'classic_start': 5})
def lorem_ipsum(args):
    n_par, n_sen = K.integer(args, 'paragraphs', 1, 20, 3), K.integer(args, 'sentences', 1, 12, 5)
    rnd = random.Random(K.opt(args, 'seed', 'lorem', 60))
    classic = K.flag(args, 'classic_start', True)
    paras = []
    for p in range(n_par):
        sents = []
        for i in range(n_sen):
            if classic and p == 0 and i == 0:
                sents.append('Lorem ipsum dolor sit amet, consectetur adipiscing elit.')
                continue
            n = rnd.randint(6, 14)
            ws = [rnd.choice(_LOREM) for _ in range(n)]
            ws[0] = ws[0].capitalize()
            if n > 9:
                ws[n // 2] += ','
            sents.append(' '.join(ws) + '.')
        paras.append(' '.join(sents))
    return (NL + NL).join(paras)


@tool('text_analyzer', 'تحليل نص: كلمات وكلمات فريدة ومتوسط الطول وأطول كلمة وجمل وفقرات وأكثر الكلمات تكرارًا (من 3 أحرف فأكثر). الحقول: text.', req={'text': 20000})
def text_analyzer(args):
    s = K.need(args, 'text')
    words = [w.casefold() for w in K.WORD.findall(s)]
    if not words:
        raise ValueError('لا توجد كلمات في النص.')
    counts, first = {}, {}
    for i, w in enumerate(words):
        counts[w] = counts.get(w, 0) + 1
        first.setdefault(w, i)
    top = sorted((w for w in counts if len(w) >= 3), key=lambda w: (-counts[w], first[w]))[:5]
    avg = Decimal(sum(len(w) for w in words)) / Decimal(len(words))
    sentences = len([p for p in _SENT_END.split(s) if p.strip()])
    paragraphs = len([p for p in re.split(r'\n\s*\n', _norm(s)) if p.strip()])
    return NL.join([
        f'الكلمات: {len(words)}', f'كلمات فريدة: {len(counts)}', f'متوسط طول الكلمة: {K.fmt(avg, 1)}',
        f'أطول كلمة: {max(words, key=len)}', f'الجمل: {sentences}', f'الفقرات: {paragraphs}', f'الأحرف: {len(s)}',
        'أكثر الكلمات تكرارًا: ' + (', '.join(f'{w} ({counts[w]})' for w in top) if top else 'لا شيء')])


_ZW = {0x200B: None, 0x2060: None, 0xFEFF: None}
_KEEP = NL + chr(13) + TAB


@tool('text_cleaner', 'تنظيف نص منسوخ: تطبيع NFC، حذف المحارف الخفية ومحارف التحكم، تحويل المسافات الغريبة إلى مسافة، دمج المسافات والأسطر الفارغة المتتالية. يبقي ZWNJ وZWJ لأنهما لهما معنى في الفارسية وغيرها. الحقول: text.',
      req={'text': 20000})
def text_cleaner(args):
    s = unicodedata.normalize('NFC', K.need(args, 'text')).translate(_ZW)
    s = ''.join(' ' if unicodedata.category(c) == 'Zs' else c for c in s if c in _KEEP or unicodedata.category(c) != 'Cc')
    lines = [re.sub(r' {2,}', ' ', x).strip() for x in _norm(s).split(NL)]
    return re.sub(r'\n{3,}', '\n\n', NL.join(lines)).strip()


FUNCS, S = _T.register(globals())
_IMPL = _T.impl
