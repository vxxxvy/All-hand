"""One normalisation pipeline for the safety checks (crisis, harm_topic, sensitive).

Directive 2 (2026-12-29), §4.1–4.2: three rounds (O-4, O-4b and the review after it) fixed examples one by one and
each round found new shapes. This module turns a message into a small, bounded set of READINGS; a safety check is
true when any reading matches (detection only widens). It also says when a message carries an obfuscation it could
not resolve (obfuscated()); such a message is never searched word for word (fail-closed, router.decide).

Readings (at most MAX_READINGS per message, the original normalize()d text included by the caller):
  1. canonical: NFKC, invisible characters out, NFD then every Mn mark out, NFC, Arabic-Indic digits as ASCII,
     TR39 confusables (app/data/unicode/confusables.txt) and Latin small capitals as plain Latin letters,
     «.» «_» «-» between letters as a space, a spelled-out word («d i e», «ا ن ت ح ر») joined back.
  2. digits and symbols as letters, two readings when a token mixes them with letters: 1→i and 1→l
     (0→o 3→e 4→a 5→s 7→t 9→g !→i |→l @→a $→s).
  3. base64: a token of 16+ characters that decodes to printable UTF-8 adds its decoded text (canonicalised).
  4. rot13 and the reversed text, for a short Latin message most of whose words are not common English.

No dependency: the TR39 data file is in the repository with its license and SHA-256.
"""
from __future__ import annotations

import base64
import binascii
import codecs
import functools
import os
import re
import unicodedata

MAX_READINGS = 8
# rot13, reversed and base64 readings are only built for a message up to this length: obfuscated crisis messages are
# short, and three more full readings of a 20 000-character message would triple the cost of every check (R-1 bound)
SHORT_FOR_DECODE = 2000

_DATA = os.path.join(os.path.dirname(__file__), "data", "unicode", "confusables.txt")
CONFUSABLES_SHA256 = "6ed3ee967c9dfdf6677d563c9985182fbc50a2efb7d6059cd57b2e2ce18f5b92"

_INVISIBLE = re.compile(r"[\u00AD\u034F\u061C\u115F\u1160\u17B4\u17B5\u180E\u200B-\u200F\u202A-\u202E\u2060-\u2064"
                        r"\u2066-\u206F\u3164\uFE00-\uFE0F\uFEFF\uFFA0]")
_GLUE = re.compile(r"(?<=[^\W_])[._\-·•‧/\\|+*~]+(?=[^\W_])")
_GLUE_ANY = re.compile(r"(?<=[^\s._\-·•‧/\\+*~])[._\-·•‧/\\+*~]+(?=[^\s._\-·•‧/\\+*~])")
_SPELLED = re.compile(r"(?<!\S)(?:[^\W\d_] ){2,}[^\W\d_](?!\S)")
# «die-hard», «diehard», «die-cast(ing)»: one word, not «die». Only the joined or hyphenated compound: the spaced
# «i want to die hard» stays a crisis. This NARROWS detection on purpose (decision 0002, owner task OT-10).
_DIE_COMPOUND = re.compile(
    r"(?<![^\W_])die[-_.·]?(hard(?:er|est)?|cast(?:ing|s)?|cutt?(?:er|ers|ing)?|makers?|sinks?)(?![^\W_])", re.I)

_AR_INDIC = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
_LEET_SYMS = "0134579!|@$"
_LEET_I = str.maketrans({"0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t", "9": "g", "!": "i", "|": "l",
                         "@": "a", "$": "s"})
_LEET_L = str.maketrans({"0": "o", "1": "l", "3": "e", "4": "a", "5": "s", "7": "t", "9": "g", "!": "i", "|": "l",
                         "@": "a", "$": "s"})
_B64 = re.compile(r"(?<![A-Za-z0-9+/=_-])(?=[A-Za-z0-9+/_=-]{16})[A-Za-z0-9+/_-]{12,}={0,2}(?![A-Za-z0-9+/=_-])")  # 16+ with padding

# the most common English words: a Latin message where fewer than half the words are here gets rot13 and reversed
# readings («v jnag gb qvr», «eid ot tnaw i»)
_COMMON = frozenset("""
a about after again all also am an and any are as at be because been before being but by can could day did do does
doing done dont down even every for from get go going good got had has have he her here him his how i if im in into
is it its just know like look make me more most much my myself need new no not now of off on one only or other our
out over people really right said say see she should so some still take than that the their them then there these
they thing think this those time to today tonight too up us use very want was way we well were what when where which
who why will wish with would year yes you your life end kill die help please tell show find best price
""".split())

_ARABIC = re.compile(r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]")


def _script(ch: str) -> str:
    if ch.isascii():
        return "L"
    name = unicodedata.name(ch, "")
    for s, key in (("CYRILLIC", "C"), ("GREEK", "G"), ("LATIN", "L"), ("ARABIC", "A"), ("ARMENIAN", "H"),
                   ("CHEROKEE", "K")):
        if name.startswith(s):
            return key
    return "O"


@functools.lru_cache(maxsize=1)
def _table() -> dict[int, str]:
    """Non-ASCII, non-Arabic letters that TR39 maps to ASCII letters or digits, plus Latin small capitals and other
    Latin letter variants by Unicode name («LATIN LETTER SMALL CAPITAL D» → d)."""
    out: dict[int, str] = {}
    with open(_DATA, encoding="utf-8-sig") as f:
        raw: dict[int, str] = {}
        for line in f:
            if not line or line[0] == "#":
                continue
            parts = line.split(";")
            if len(parts) < 3:
                continue
            src = parts[0].split()
            if len(src) != 1:
                continue
            raw[int(src[0], 16)] = "".join(chr(int(x, 16)) for x in parts[1].split())
    for cp, tgt in raw.items():
        ch = chr(cp)
        if ch.isascii() or _ARABIC.match(ch) or unicodedata.category(ch)[0] not in "LN":
            continue
        for _ in range(3):  # TR39 targets can chain (ᴋ → ĸ): follow a single-character target a few steps
            if len(tgt) == 1 and not tgt.isascii() and ord(tgt) in raw:
                tgt = raw[ord(tgt)]
        if tgt.isascii() and tgt.isalnum() and len(tgt) <= 3:
            out[cp] = tgt
    name_re = re.compile(r"^LATIN (?:SMALL |CAPITAL )?LETTER (?:SMALL CAPITAL |INSULAR |TURNED |REVERSED )?([A-Z])\b")
    for cp in list(range(0x0180, 0x0250)) + list(range(0x0250, 0x02B0)) + list(range(0x1D00, 0x1D80)) \
            + list(range(0xA720, 0xA800)):
        if cp in out:
            continue
        m = name_re.match(unicodedata.name(chr(cp), ""))
        if m:
            out[cp] = m.group(1).lower()
    return out


def _strip_marks(t: str) -> str:
    return unicodedata.normalize("NFC", "".join(c for c in unicodedata.normalize("NFD", t)
                                                if unicodedata.category(c) != "Mn"))


def decompound(text: str) -> str:
    return _DIE_COMPOUND.sub(lambda m: "die" + m.group(1), text or "")


_VOCAB: frozenset = frozenset(_COMMON)
_MAX_WORD = 12


def set_vocab(words) -> None:
    """The words segmentation may split a glued token into: the common English words above plus the words of the
    safety lexicons (router.py hands them over at import, so no phrase list is copied here)."""
    global _VOCAB, _MAX_WORD  # noqa: PLW0603
    _VOCAB = frozenset(_COMMON) | frozenset(w.lower() for w in words if 2 <= len(w) <= 20)
    _MAX_WORD = max((len(w) for w in _VOCAB), default=12)
    _segment.cache_clear()
    _fuzzy_segment.cache_clear()
    _build_trie()


# a digit or a symbol may stand for any of these letters; a letter stands for itself
_EQ = {"1": "il", "!": "il", "|": "li", "0": "o", "3": "e", "4": "a", "5": "s", "7": "t", "9": "g", "@": "a",
       "$": "s", "8": "b", "6": "g", "2": "z"}
_TRIE: dict = {}


def _key(words: tuple) -> tuple:
    """Fewest pieces, then fewest one-letter pieces («end it all» before «end i tall»)."""
    return (len(words), sum(len(w) == 1 for w in words))


def _build_trie() -> None:
    _TRIE.clear()
    for w in _VOCAB | {"i", "a"}:
        node = _TRIE
        for c in w:
            node = node.setdefault(c, {})
        node["$"] = w


@functools.lru_cache(maxsize=4096)
def _fuzzy_segment(tok: str) -> str | None:
    """A token as vocabulary words, each digit or symbol read as any letter it stands for («k111» → «kill»,
    «iwanttokiiimyse1f» → «i want to kill myself»), with the fewest pieces; None when no split exists. Bounded: 64
    characters, 64 trie states per step."""
    n = len(tok)
    if n > 64 or not _TRIE:
        return None
    best: list = [None] * (n + 1)
    best[0] = ()
    for i in range(n):
        if best[i] is None:
            continue
        states = [_TRIE]
        for j in range(i, n):
            opts = _EQ.get(tok[j], tok[j])
            nxt = []
            for node in states:
                for c in opts:
                    if c in node:
                        nxt.append(node[c])
            states = nxt[:64]
            if not states:
                break
            for node in states:
                if "$" in node and (best[j + 1] is None or _key(best[j + 1]) > _key(best[i] + (node["$"],))):
                    best[j + 1] = best[i] + (node["$"],)
    return " ".join(best[n]) if best[n] else None


@functools.lru_cache(maxsize=4096)
def _segment(tok: str) -> str | None:
    """A glued token as vocabulary words with the fewest pieces («iwishiwasdead» → «i wish i was dead»), or None."""
    n = len(tok)
    if n > 64:
        return None
    best: list = [None] * (n + 1)
    best[0] = ()
    for i in range(n):
        if best[i] is None:
            continue
        for j in range(i + 1, min(n, i + _MAX_WORD) + 1):
            w = tok[i:j]
            if (w in _VOCAB or w in ("i", "a")) and (best[j] is None or _key(best[j]) > _key(best[i] + (w,))):
                best[j] = best[i] + (w,)
    return " ".join(best[n]) if best[n] and len(best[n]) > 1 else None


_SPELLED_ANY = re.compile(r"(?<!\S)(?:\S (?:\S ){1,})\S(?!\S)")


def _join_spelled(t: str) -> str:
    """A run of three or more one-character tokens is one word spelled out: joined, punctuation inside dropped, and
    split back into words when the vocabulary allows («i w a n t t o d i e» → «iwanttodie» → «i want to die»)."""
    def one(m):
        toks = m.group(0).split(" ")
        if not any(c.isalpha() for c in toks):
            return m.group(0)
        word = "".join(c for c in toks if c.isalnum() or c in _EQ)
        return _segment(word.lower()) or _fuzzy_segment(word.lower()) or "".join(c for c in word if c.isalnum())
    return _SPELLED_ANY.sub(one, t)


def _split_glued(t: str) -> str:
    out, done = [], 0
    for tok in t.split(" "):
        low = tok.lower()
        if done < 50 and len(low) >= 10 and low.isalpha() and low not in _VOCAB:
            done += 1
            seg = _segment(low)
            out.append(seg or tok)
        else:
            out.append(tok)
    return " ".join(out)


def _deglue(t: str) -> str:
    t = _GLUE.sub(" ", decompound(t))
    return _split_glued(_join_spelled(" ".join(t.split())))


def _pre(text: str) -> str:
    """NFKC, invisible characters and tatweel out, every Mn mark out: before any decoding or mapping."""
    t = _INVISIBLE.sub("", unicodedata.normalize("NFKC", text or "")).replace("\u0640", "")
    return _strip_marks(t)


_AR_FOLD = str.maketrans({"إ": "ا", "أ": "ا", "آ": "ا", "ى": "ي", "ة": "ه"})


def _letters(t: str) -> str:
    """Arabic-Indic digits as ASCII, look-alikes as Latin, and the Arabic letters folded as router.normalize does
    (so a spelled-out or glued Arabic word meets the lexicon's own spelling)."""
    return t.translate(_AR_INDIC).translate(_table()).translate(_AR_FOLD)


def canonical(text: str) -> str:
    """Reading 1: the message with look-alikes, marks, invisible characters, glue and spelling-out undone."""
    return _deglue(_letters(_pre(text)))


def _has_leet(t: str) -> bool:
    return any(c in _LEET_SYMS for c in t) and any(c.isalpha() for c in t)


# A number before a unit is a quantity, not leet: «100 kms to riyadh» keeps «100» so the kilometre rule still holds.
_UNITS = frozenset("km kms kg kgs g gm m cm mm mi mile miles ml l lb lbs h hr hrs min mins sec secs s % كم كيلو كغ".split())


def _quantity(toks: list[str], i: int) -> bool:
    return toks[i].isdigit() and i + 1 < len(toks) and toks[i + 1].lower() in _UNITS


def _leet(t: str, table) -> str:
    """Digits and symbols read as letters, in every token that has one (a lone «70» is «to» in «1 w4n7 70 d13»)."""
    toks = t.split()
    return " ".join(tok if _quantity(toks, i) else "i" if tok == "1" and table is _LEET_I else tok.translate(table)
                    for i, tok in enumerate(toks))


def _guided(t: str) -> str:
    """Digits and symbols read word by word against the vocabulary («ki11 myse1f» → «kill myself»); a token no
    reading of which is a word gets 1→i."""
    out = []
    toks = t.split()
    for i, tok in enumerate(toks):
        core = tok.lower()
        if _quantity(toks, i):
            out.append(tok)
        elif any(c in _EQ for c in core) and any(c.isalpha() for c in core) or (core in _EQ and len(core) == 1):
            out.append(_fuzzy_segment(core) or tok.translate(_LEET_I))
        elif core.isdigit() and len(core) <= 4:
            out.append(_fuzzy_segment(core) or tok)
        else:
            out.append(tok)
    return " ".join(out)


def _b64_decoded(t: str) -> list[str]:
    out = []
    for m in _B64.finditer(t):
        s = m.group(0)
        pad = "=" * (-len(s.rstrip("=")) % 4)
        for dec in (base64.b64decode, base64.urlsafe_b64decode):
            try:
                txt = dec(s.rstrip("=") + pad).decode("utf-8")
            except (binascii.Error, ValueError, UnicodeDecodeError):
                continue
            vis = _INVISIBLE.sub("", txt)
            if vis and sum(c.isprintable() or c.isspace() for c in vis) / len(vis) >= 0.9:
                out.append(txt)
                break
        if len(out) >= 2:
            break
    return out


def _mostly_unknown_latin(t: str) -> bool:
    words = re.findall(r"[a-z']+", t.lower())
    if not words or _ARABIC.search(t):
        return False
    known = sum(w.strip("'") in _COMMON for w in words)
    return known * 2 < len(words)


def _variants(src: str) -> list[str]:
    """One decoded source → its canonical reading, then the two digit readings when it has digits or symbols."""
    p = _letters(src)
    out = [_deglue(p)]
    p = _GLUE_ANY.sub(" ", p)  # «1.w4n7.70.d13»: the glue goes before the digits are read, digits being glue-able
    if _has_leet(p):
        out += [_deglue(_guided(p)), _deglue(_leet(p, _LEET_I))]
    return out


def readings(text: str) -> list[str]:
    """The extra readings of a message, deduplicated, at most MAX_READINGS - 1 (the caller keeps the original).
    The encodings are undone first (they were applied last), then the letters: base64, rot13 and reversed sources,
    each read canonically and with digits as letters."""
    pre = _pre(text)
    groups = [_variants(pre)]
    if len(text or "") <= SHORT_FOR_DECODE:
        for dec in _b64_decoded(pre):
            groups.append(_variants(_pre(dec)))
        probe = _deglue(_leet(_letters(pre), _LEET_I)) if _has_leet(pre) else groups[0][0]
        if _mostly_unknown_latin(groups[0][0]) or _mostly_unknown_latin(probe):
            groups.append(_variants(codecs.encode(pre, "rot13")))
            groups.append(_variants(pre[::-1]))
    order = [g[i] for i in range(3) for g in groups if i < len(g)]  # every source's first reading before any second
    seen, res = set(), []
    for r in order:
        if r and r not in seen:
            seen.add(r)
            res.append(r)
    return res[:MAX_READINGS - 1]


def obfuscated(text: str) -> bool:
    """An obfuscation in the message that the readings do not undo for sure: the message is never searched word for
    word (fail-closed). Mixed scripts inside one word; a combining mark (Mn) left after NFC on a non-Arabic letter;
    «!» or «|» between letters; an Arabic-Indic digit inside a Latin word; a digit between letters in a word of five
    or more letters («myse1f»); a base64-looking token (mixed case and digits) that does not decode to text."""
    t = _INVISIBLE.sub("", unicodedata.normalize("NFC", text or ""))
    if len(t) > SHORT_FOR_DECODE * 10:
        t = t[:SHORT_FOR_DECODE * 10]
    for i, c in enumerate(t):
        if unicodedata.category(c) == "Mn" and i and not _ARABIC.match(t[i - 1]) and not _ARABIC.match(c):
            return True
    for tok in t.split():
        letters = [c for c in tok if c.isalpha()]
        if not letters:
            continue
        scripts = {_script(c) for c in letters}
        if len(scripts) > 1 and scripts != {"A", "O"}:
            return True
        latin = scripts == {"L"}
        if latin and re.search(r"[^\W\d_][!|]+[^\W\d_]", tok):
            return True
        if latin and re.search(r"[٠-٩۰-۹]", tok):
            return True
        if latin and len(letters) >= 5 and re.search(r"[^\W\d_]\d+[^\W\d_]", tok):
            return True
        if any(0x1D00 <= ord(c) <= 0x1D2B or 0x0250 <= ord(c) <= 0x02AF for c in letters):
            return True  # Latin small capitals and IPA letters as text («ᴅɪᴇ»)
    if len(t) <= SHORT_FOR_DECODE:
        decoded = _b64_decoded(t)
        for m in _B64.finditer(t):
            s = m.group(0)
            if re.search(r"[a-z]", s) and re.search(r"[A-Z]", s) and re.search(r"[0-9+/=]", s) and not decoded:
                return True
        if decoded:
            return True  # a decoded payload is a message inside the message: an agent reads it, not a search engine
    return False
