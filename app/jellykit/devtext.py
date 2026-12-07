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
#@@CONTINUE@@
