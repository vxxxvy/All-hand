"""Pure-compute text & data utility tools (batch 2: the open-source text-utilities cluster).

Every function here is dependency-light (stdlib only) and never touches the network,
files or external services: side-effect class ``compute``, tier ``auto``. Each returns
plain text; failures start with «خطأ» (the contract treats those as failures).

Names follow the common open-source utility slugs (hyphenated). The set is registered
through the same gateway as the calculators: registry tier/roles, contract schema/limits,
usage log, and the single execution path.
"""
from __future__ import annotations

import base64
import binascii
import csv
import functools
import hashlib
import json
import re
import unicodedata
import uuid
from urllib.parse import quote, unquote

MAX_IN = 20000  # the contract also caps inputs; these functions defend too


def _clip(s: str, n: int = 6000) -> str:
    s = str(s).strip()
    return s if len(s) <= n else s[:n] + "..."


def _txt(v, what: str = "النص") -> str:
    s = str(v)
    if len(s) > MAX_IN:
        raise ValueError(f"{what} طويل جدًا (الحد {MAX_IN} حرفًا).")
    return s


def slugify(args) -> str:
    s = _txt(args.get("text", ""), "النص").lower()
    s = re.sub(r"[^a-z0-9\u0600-\u06FF]+", "-", s).strip("-")
    return s or "خطأ: النص لا يحتوي على أحرف صالحة للرابط."


def word_count(args) -> str:
    s = _txt(args.get("text", ""), "النص")
    words = len(re.findall(r"\S+", s))
    chars = len(s)
    lines = s.count("\n") + (1 if s else 0)
    return f"كلمات: {words} | أحرف: {chars} | أسطر: {lines}"


def reverse_string(args) -> str:
    s = _txt(args.get("text", ""), "النص")
    return s[::-1]


def palindrome_check(args) -> str:
    s = _txt(args.get("text", ""), "النص")
    clean = re.sub(r"[^a-z0-9\u0600-\u06FF]", "", s.lower())
    if not clean:
        return "خطأ: النص فارغ بعد إزالة الرموز."
    return "نعم، النص متناظر (Palindrome)." if clean == clean[::-1] else "لا، النص ليس متناظرًا."


def anagram_check(args) -> str:
    a = _txt(args.get("a", ""), "النص الأول")
    b = _txt(args.get("b", ""), "النص الثاني")
    ca = sorted(re.sub(r"\s", "", a).lower())
    cb = sorted(re.sub(r"\s", "", b).lower())
    return "نعم، النصان جناس (Anagram)." if ca == cb else "لا، النصان ليسا جناسًا."


def base64_encode(args) -> str:
    s = _txt(args.get("text", ""), "النص")
    return base64.b64encode(s.encode("utf-8")).decode("ascii")


def base64_decode(args) -> str:
    s = _txt(args.get("text", ""), "النص")
    try:
        return base64.b64decode(s, validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        return "خطأ: نص Base64 غير صالح."


def hex_encode(args) -> str:
    s = _txt(args.get("text", ""), "النص")
    return s.encode("utf-8").hex()


def hex_decode(args) -> str:
    s = _txt(args.get("text", ""), "النص")
    try:
        return bytes.fromhex(s).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return "خطأ: نص سداسي عشري غير صالح."


def url_encode(args) -> str:
    s = _txt(args.get("text", ""), "النص")
    return quote(s, safe="")


def url_decode(args) -> str:
    s = _txt(args.get("text", ""), "النص")
    try:
        return unquote(s)
    except Exception:
        return "خطأ: نص URL غير صالح."


def _reject_constant(name):
    raise ValueError("non-standard JSON constant")


def _finite_float(text):
    value = float(text)
    if value in (float("inf"), float("-inf")):
        raise ValueError("number out of range")
    return value


def _strict_loads(s):
    """RFC 8259 parsing: NaN, Infinity, -Infinity and numbers that overflow to infinity are rejected."""
    return json.loads(s, parse_constant=_reject_constant, parse_float=_finite_float)


def json_validate(args) -> str:
    s = _txt(args.get("text", ""), "النص")
    try:
        _strict_loads(s)
        return "JSON صالح."
    except (ValueError, TypeError):
        return "خطأ: JSON غير صالح."


def json_pretty(args) -> str:
    s = _txt(args.get("text", ""), "النص")
    try:
        return json.dumps(_strict_loads(s), ensure_ascii=False, indent=2, allow_nan=False)
    except (ValueError, TypeError):
        return "خطأ: JSON غير صالح."


def _cell_width(text: str) -> int:
    """Display width: combining/format marks take no column, East-Asian wide characters take two."""
    w = 0
    for ch in text:
        if unicodedata.combining(ch) or unicodedata.category(ch) in ('Mn', 'Me', 'Cf'):
            continue
        w += 2 if unicodedata.east_asian_width(ch) in ('W', 'F') else 1
    return w


def csv_to_table(args) -> str:
    s = _txt(args.get('text', ''), 'النص').lstrip(chr(0xFEFF))
    try:
        parsed = list(csv.reader(s.splitlines(True), strict=True))
    except csv.Error as e:
        raise ValueError('CSV غير صالح: علامة اقتباس غير صحيحة أو غير مغلقة.') from e
    rows = []
    for r in parsed:
        if not any(c.strip() for c in r):
            continue  # blank line
        # a quoted cell may hold line breaks or tabs: show them as single spaces so one record stays one table row
        rows.append([' '.join(c.splitlines()).replace(chr(9), ' ').strip() for c in r])
    if not rows:
        raise ValueError('لا توجد صفوف.')
    ncols = max(len(r) for r in rows)
    rows = [r + [''] * (ncols - len(r)) for r in rows]  # ragged rows are padded, never dropped or crashed on
    widths = [max(_cell_width(r[j]) for r in rows) for j in range(ncols)]
    out = []
    for i, row in enumerate(rows):
        cells = [c + ' ' * (widths[j] - _cell_width(c)) for j, c in enumerate(row)]
        out.append(' | '.join(cells))
        if i == 0:
            out.append('-' * (sum(widths) + 3 * (ncols - 1)))
    return chr(10).join(out)




def md5_hash(args) -> str:
    s = _txt(args.get("text", ""), "النص")
    return hashlib.md5(s.encode("utf-8")).hexdigest()


def sha1_hash(args) -> str:
    s = _txt(args.get("text", ""), "النص")
    return hashlib.sha1(s.encode("utf-8")).hexdigest()


def sha256_hash(args) -> str:
    s = _txt(args.get("text", ""), "النص")
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def uuid_generate(args) -> str:
    return str(uuid.uuid4())


def luhn_check(args) -> str:
    s = _txt(args.get('number', ''), 'الرقم').strip()
    # ASCII digits only; a single space or hyphen may separate digit groups. Letters and other symbols are rejected, never ignored.
    if re.fullmatch('[0-9]+(?:[ -][0-9]+)*', s) is None:
        raise ValueError('يجب أن يتكون الرقم من الأرقام 0-9 فقط، ويُسمح بمسافة أو شرطة واحدة بين المجموعات.')
    digits = s.replace(' ', '').replace('-', '')
    if len(digits) < 2:
        raise ValueError('الرقم قصير جدًا.')
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return 'الرقم صالح وفق خوارزمية Luhn.' if total % 10 == 0 else 'الرقم غير صالح وفق خوارزمية Luhn.'


def isbn_check(args) -> str:
    s = _txt(args.get('isbn', ''), 'الرقم').strip()
    if s.lower().startswith('isbn'):
        s = s[4:].lstrip(': ')
    if re.fullmatch('[0-9Xx]+(?:[ -][0-9Xx]+)*', s) is None:
        raise ValueError('يجب أن يتكون ISBN من أرقام (والحرف X في آخر ISBN-10 فقط)، ويُسمح بمسافة أو شرطة واحدة بين المجموعات.')
    code = s.replace(' ', '').replace('-', '').upper()
    if len(code) == 10:
        if re.fullmatch('[0-9]{9}[0-9X]', code) is None:
            raise ValueError('الحرف X يُسمح به في الخانة الأخيرة فقط من ISBN-10.')
        total = sum((10 - i) * (10 if c == 'X' else int(c)) for i, c in enumerate(code))
        return 'ISBN-10 صالح.' if total % 11 == 0 else 'ISBN-10 غير صالح.'
    if len(code) == 13:
        if not code.isdigit():
            raise ValueError('ISBN-13 يتكون من أرقام فقط (لا يُسمح بالحرف X).')
        total = sum(int(c) * (1 if i % 2 == 0 else 3) for i, c in enumerate(code))
        if code[:3] not in ('978', '979'):
            return 'ISBN-13 غير صالح (البادئة يجب أن تكون 978 أو 979).'
        return 'ISBN-13 صالح.' if total % 10 == 0 else 'ISBN-13 غير صالح.'
    raise ValueError('يجب أن يكون ISBN بطول 10 أو 13 رقمًا.')


_LEET = str.maketrans({'0': 'o', '3': 'e', '4': 'a', '5': 's', '7': 't', '@': 'a', '$': 's'})
_COMMON_PASSWORDS = frozenset({
    'password', 'passw0rd', 'pass', 'admin', 'administrator', 'root', 'login', 'welcome', 'letmein', 'qwerty',
    'qwertyuiop', 'azerty', 'abc', 'abcdef', 'iloveyou', 'monkey', 'dragon', 'master', 'sunshine', 'princess',
    'football', 'baseball', 'shadow', 'trustno', 'trustno1', 'superman', 'batman', 'changeme', 'secret',
    '123456', '1234567', '12345678', '123456789', '1234567890', '111111', '000000', '123123', '654321',
    '1q2w3e4r', '1qaz2wsx', 'zaq12wsx',
})
_KEYBOARD_ROWS = ('qwertyuiop', 'asdfghjkl', 'zxcvbnm')


def _letters(t: str) -> str:
    return ''.join(c for c in t if c.isalpha())


def _has_sequence(t: str) -> bool:
    """Three or more consecutive code points going up or down (abc, 321, xyz) among letters/digits."""
    run, prev = 1, 0
    for a, b in zip(t, t[1:]):
        step = ord(b) - ord(a)
        if a.isalnum() and b.isalnum() and step in (1, -1):
            run = run + 1 if step == prev else 2
            prev = step
        else:
            run, prev = 1, 0
        if run >= 3:
            return True
    return False


def _has_keyboard_run(t: str) -> bool:
    for row in _KEYBOARD_ROWS:
        for r in (row, row[::-1]):
            if any(r[i:i + 4] in t for i in range(len(r) - 3)):
                return True
    return False


def _has_repeat(t: str) -> bool:
    return any(a == b == c for a, b, c in zip(t, t[1:], t[2:]))


def password_strength(args) -> str:
    s = _txt(args.get('password', ''), 'كلمة المرور')
    score = sum([
        len(s) >= 8,
        len(s) >= 12,
        any(c.isalpha() and not c.isupper() for c in s),  # lowercase or caseless scripts (Arabic)
        any(c.isupper() for c in s),
        any(c.isdigit() for c in s),
        any(not c.isalnum() for c in s),
    ])
    folded = s.casefold()
    notes = []
    penalties = 0
    if _has_sequence(folded):
        penalties += 1
        notes.append('تسلسل متوقع')
    if _has_keyboard_run(folded):
        penalties += 1
        notes.append('نمط لوحة المفاتيح')
    if _has_repeat(folded):
        penalties += 1
        notes.append('تكرار الحرف نفسه')
    if len(set(folded)) * 3 <= len(folded):
        penalties += 1
        notes.append('تنوع أحرف منخفض')
    score = max(0, score - penalties)
    leet = folded.translate(_LEET)
    if {folded, leet, _letters(folded), _letters(leet)} & _COMMON_PASSWORDS:
        score = min(score, 1)
        notes.append('كلمة مرور شائعة')
    distinct = len(set(folded))  # a few distinct characters cannot be strong however long or mixed-case they look
    if distinct <= 3:
        score = min(score, 1)
    elif distinct <= 5:
        score = min(score, 2)
    label = ['ضعيفة جدًا', 'ضعيفة', 'متوسطة', 'جيدة', 'قوية', 'قوية جدًا'][min(score, 5)]
    tail = (' ملاحظات: ' + '، '.join(notes) + '.') if notes else ''
    return f'القوة: {label} (نقاط {score}/6).' + tail


def case_convert(args) -> str:
    s = _txt(args.get("text", ""), "النص")
    case = args.get("case", "").strip().lower()
    if case == "upper":
        return s.upper()
    if case == "lower":
        return s.lower()
    if case == "title":
        return s.title()
    if case == "capitalize":
        return s.capitalize()
    words = re.findall(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+|[^\W\d_]+", s)
    if case in ("snake", "kebab", "constant", "camel", "pascal") and words:
        low = [w.lower() for w in words]
        return {"snake": "_".join(low), "kebab": "-".join(low), "constant": "_".join(low).upper(),
                "camel": low[0] + "".join(w.capitalize() for w in low[1:]),
                "pascal": "".join(w.capitalize() for w in low)}[case]
    return "خطأ: اختر case من: upper, lower, title, capitalize, snake, kebab, constant, camel, pascal."


def truncate_text(args) -> str:
    s = _txt(args.get("text", ""), "النص")
    n = args.get("length", "")
    try:
        n = int(n)
    except (ValueError, TypeError):
        return "خطأ: length يجب أن يكون عددًا صحيحًا."
    if n < 0:
        return "خطأ: length لا يمكن أن يكون سالبًا."
    return s if len(s) <= n else s[:n] + "..."


def extract_urls(args) -> str:
    s = _txt(args.get("text", ""), "النص")
    urls = re.findall(r"https?://[^\s<>\"']+", s)
    return "\n".join(urls) if urls else "لا توجد روابط."


def extract_emails(args) -> str:
    s = _txt(args.get("text", ""), "النص")
    emails = re.findall(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", s)
    return "\n".join(emails) if emails else "لا توجد عناوين بريد."


def levenshtein(args) -> str:
    a = _txt(args.get("a", ""), "النص الأول")
    b = _txt(args.get("b", ""), "النص الثاني")
    if len(a) < len(b):
        a, b = b, a
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return f"مسافة التحرير (Levenshtein): {prev[-1]}"


def rot13(args) -> str:
    s = _txt(args.get("text", ""), "النص")
    return s.translate(str.maketrans(
        "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz",
        "NOPQRSTUVWXYZABCDEFGHIJKLMnopqrstuvwxyzabcdefghijklm"))


def caesar_cipher(args) -> str:
    s = _txt(args.get("text", ""), "النص")
    shift = args.get("shift", "")
    try:
        shift = int(shift)
    except (ValueError, TypeError):
        return "خطأ: shift يجب أن يكون عددًا صحيحًا."
    out = []
    for ch in s:
        if "a" <= ch <= "z":
            out.append(chr((ord(ch) - 97 + shift) % 26 + 97))
        elif "A" <= ch <= "Z":
            out.append(chr((ord(ch) - 65 + shift) % 26 + 65))
        else:
            out.append(ch)
    return "".join(out)


_MORSE = {"A": ".-", "B": "-...", "C": "-.-.", "D": "-..", "E": ".", "F": "..-.", "G": "--.",
          "H": "....", "I": "..", "J": ".---", "K": "-.-", "L": ".-..", "M": "--", "N": "-.",
          "O": "---", "P": ".--.", "Q": "--.-", "R": ".-.", "S": "...", "T": "-", "U": "..-",
          "V": "...-", "W": ".--", "X": "-..-", "Y": "-.--", "Z": "--..",
          "0": "-----", "1": ".----", "2": "..---", "3": "...--", "4": "....-", "5": ".....",
          "6": "-....", "7": "--...", "8": "---..", "9": "----."}
_MORSE_REV = {v: k for k, v in _MORSE.items()}


def morse_encode(args) -> str:
    s = _txt(args.get("text", ""), "النص").upper()
    words = []
    for word in s.split():
        codes = [_MORSE.get(ch, "?") for ch in word]
        words.append(" ".join(codes))
    return " / ".join(words)


def morse_decode(args) -> str:
    s = _txt(args.get("text", ""), "النص").strip()
    out = []
    for word in s.split("/"):
        for code in word.split():
            out.append(_MORSE_REV.get(code, "?"))
        out.append(" ")
    return "".join(out).strip()


def binary_encode(args) -> str:
    s = _txt(args.get("text", ""), "النص")
    return " ".join(format(b, "08b") for b in s.encode("utf-8"))


def binary_decode(args) -> str:
    s = _txt(args.get("text", ""), "النص")
    try:
        bits = [b for b in s.split() if b]
        return bytes(int(b, 2) for b in bits).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return "خطأ: نص ثنائي غير صالح."


# ------------------------------------------------------------------ register
def _safe(fn):
    """Bad input is a returned «خطأ» text, never an exception: the contract verifier treats it as a failed call."""
    @functools.wraps(fn)
    def wrapper(args):
        try:
            return fn(args)
        except ValueError as e:
            return f"خطأ: {e}"
        except (ArithmeticError, UnicodeError):
            return "خطأ: النتيجة أو المدخل خارج النطاق المسموح."
    return wrapper


_IMPL: dict = {}


def _gated(name: str, fn):
    """The callable itself refuses to run unless the tool registry admitted this very tool (tool_contract.GATEWAY)."""
    def guarded(args):
        from app.tool_contract import ERROR_MARK, GATEWAY  # lazy: tool_contract imports app.jellykit.contracts
        if GATEWAY.get() != name:
            return f"{ERROR_MARK}: تنفيذ مباشر للأداة '{name}' خارج سجل الأدوات مرفوض؛ لم يُنفَّذ شيء."
        return fn(args)
    guarded.__name__ = guarded.__qualname__ = name
    guarded.__doc__ = fn.__doc__
    return guarded


FUNCS: dict[str, dict] = {}


def _register():
    for _name in ("slugify", "word_count", "reverse_string", "palindrome_check", "anagram_check",
                  "base64_encode", "base64_decode", "hex_encode", "hex_decode", "url_encode", "url_decode",
                  "json_validate", "json_pretty", "csv_to_table", "md5_hash", "sha1_hash", "sha256_hash",
                  "uuid_generate", "luhn_check", "isbn_check", "password_strength", "case_convert",
                  "truncate_text", "extract_urls", "extract_emails", "levenshtein", "rot13", "caesar_cipher",
                  "morse_encode", "morse_decode", "binary_encode", "binary_decode"):
        _IMPL[_name] = globals()[_name]
        guarded = _gated(_name, _safe(_IMPL[_name]))
        FUNCS[_name] = {"desc": _DESC.get(_name, _name.replace("_", " ")), "arg": "spec", "fn": guarded}
        globals()[_name] = guarded  # the public module attribute is the guarded callable too


_DESC = {
    "slugify": "تحويل نص إلى رابط URL. المدخل: {\"text\": \"Hello World!\"}",
    "word_count": "عدد الكلمات والأحرف والأسطر. المدخل: {\"text\": \"مرحبا بالعالم\"}",
    "reverse_string": "عكس نص. المدخل: {\"text\": \"abc\"}",
    "palindrome_check": "فحص تناظر نص. المدخل: {\"text\": \"racecar\"}",
    "anagram_check": "فحص جناس نصين. المدخل: {\"a\": \"listen\", \"b\": \"silent\"}",
    "base64_encode": "ترميز Base64. المدخل: {\"text\": \"hello\"}",
    "base64_decode": "فك ترميز Base64. المدخل: {\"text\": \"aGVsbG8=\"}",
    "hex_encode": "ترميز سداسي عشري. المدخل: {\"text\": \"hello\"}",
    "hex_decode": "فك ترميز سداسي عشري. المدخل: {\"text\": \"68656c6c6f\"}",
    "url_encode": "ترميز URL. المدخل: {\"text\": \"a b&c\"}",
    "url_decode": "فك ترميز URL. المدخل: {\"text\": \"a%20b%26c\"}",
    "json_validate": "فحص صحة JSON. المدخل: {\"text\": \"{\\\"a\\\":1}\"}",
    "json_pretty": "تنسيق JSON. المدخل: {\"text\": \"{\\\"a\\\":1}\"}",
    "csv_to_table": "تحويل CSV إلى جدول. المدخل: {\"text\": \"a,b\\nc,d\"}",
    "md5_hash": "تجزئة MD5. المدخل: {\"text\": \"hello\"}",
    "sha1_hash": "تجزئة SHA-1. المدخل: {\"text\": \"hello\"}",
    "sha256_hash": "تجزئة SHA-256. المدخل: {\"text\": \"hello\"}",
    "uuid_generate": "توليد UUID v4.",
    "luhn_check": "فحص رقم وفق Luhn. المدخل: {\"number\": \"79927398713\"}",
    "isbn_check": "فحص ISBN-10/13. المدخل: {\"isbn\": \"9780306406157\"}",
    "password_strength": "تقدير قوة كلمة المرور. المدخل: {\"password\": \"Abc123!@#\"}",
    "case_convert": "تحويل حالة النص. المدخل: {\"text\": \"hello\", \"case\": \"upper\"}",
    "truncate_text": "اقتطاع نص. المدخل: {\"text\": \"abc\", \"length\": \"2\"}",
    "extract_urls": "استخراج الروابط. المدخل: {\"text\": \"see https://x.com\"}",
    "extract_emails": "استخراج عناوين البريد. المدخل: {\"text\": \"a@b.com\"}",
    "levenshtein": "مسافة التحرير بين نصين. المدخل: {\"a\": \"kitten\", \"b\": \"sitting\"}",
    "rot13": "تشفير ROT13. المدخل: {\"text\": \"hello\"}",
    "caesar_cipher": "تشفير قيصر. المدخل: {\"text\": \"abc\", \"shift\": \"3\"}",
    "morse_encode": "ترميز مورس. المدخل: {\"text\": \"SOS\"}",
    "morse_decode": "فك ترميز مورس. المدخل: {\"text\": \"... --- ...\"}",
    "binary_encode": "ترميز ثنائي. المدخل: {\"text\": \"hi\"}",
    "binary_decode": "فك ترميز ثنائي. المدخل: {\"text\": \"01101000 01101001\"}",
}
_register()
