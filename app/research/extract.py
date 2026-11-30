"""Structured extraction from HTML with the standard library only (no new dependency, no network).

`extract(html)` returns what the page itself states, verbatim, never a model summary:
- title, language, publisher (og:site_name / JSON-LD publisher), author;
- published / modified dates from meta tags, JSON-LD or <time datetime>;
- JSON-LD objects (Schema.org) and product offers (name, price, currency) found in them;
- tables as rows of cell text (header row first when the page marks one), capped in count and size;
- currency icons (the Saudi riyal sign drawn as an SVG or icon font) turned into the text «ر.س» (`currency_marks`),
  and the name/price pairs of a plain product listing (`listing_offers`).

Arabic and English pages work the same way: text is kept as written, with right-to-left content untouched.
"""
from __future__ import annotations

import json
import re
from html.parser import HTMLParser

MAX_TABLES = 8
MAX_ROWS = 60
MAX_CELL = 200

_META_DATES = {"article:published_time": "published", "og:published_time": "published", "datePublished": "published",
               "pubdate": "published", "publish-date": "published", "date": "published", "dc.date": "published",
               "dc.date.issued": "published", "article:modified_time": "modified", "og:updated_time": "modified",
               "dateModified": "modified", "last-modified": "modified"}


class _Parser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta: dict = {}
        self.lang = ""
        self.title = ""
        self.times: list[str] = []
        self.jsonld_raw: list[str] = []
        self.tables: list[list[list[str]]] = []
        self._in_title = self._in_ld = False
        self._ld = []
        self._stack: list[list[list[str]]] = []  # nested tables
        self._cell: list[str] | None = None
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "html" and a.get("lang"):
            self.lang = a["lang"][:10]
        elif tag == "title":
            self._in_title = True
        elif tag == "meta":
            k = (a.get("property") or a.get("name") or a.get("itemprop") or a.get("http-equiv") or "").strip()
            if k and a.get("content") and k not in self.meta:
                self.meta[k] = a["content"].strip()
        elif tag == "time" and a.get("datetime"):
            self.times.append(a["datetime"][:40])
        elif tag == "script" and "ld+json" in a.get("type", "").lower():
            self._in_ld, self._ld = True, []
        elif tag in ("script", "style", "noscript", "svg"):
            self._skip += 1
        elif tag == "table":
            self._stack.append([])
        elif tag == "tr" and self._stack:
            self._stack[-1].append([])
        elif tag in ("td", "th") and self._stack:
            if not self._stack[-1]:
                self._stack[-1].append([])
            self._cell = []
        elif tag == "br" and self._cell is not None:
            self._cell.append(" ")

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        elif tag == "script" and self._in_ld:
            self._in_ld = False
            self.jsonld_raw.append("".join(self._ld))
        elif tag in ("script", "style", "noscript", "svg") and self._skip:
            self._skip -= 1
        elif tag in ("td", "th") and self._cell is not None and self._stack:
            txt = re.sub(r"\s+", " ", "".join(self._cell)).strip()[:MAX_CELL]
            self._stack[-1][-1].append(txt)
            self._cell = None
        elif tag == "table" and self._stack:
            rows = [r for r in self._stack.pop() if any(c for c in r)]
            if len(rows) >= 2 and max(len(r) for r in rows) >= 2:
                self.tables.append(rows[:MAX_ROWS])

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        elif self._in_ld:
            self._ld.append(data)
        elif self._cell is not None and not self._skip:
            self._cell.append(data)


def _walk(o):
    if isinstance(o, dict):
        yield o
        for v in o.values():
            yield from _walk(v)
    elif isinstance(o, list):
        for v in o:
            yield from _walk(v)


def _name(v) -> str:
    if isinstance(v, dict):
        return str(v.get("name") or "")
    if isinstance(v, list) and v:
        return _name(v[0])
    return str(v or "")


def _types(o: dict) -> list[str]:
    t = o.get("@type")
    return [str(x) for x in (t if isinstance(t, list) else [t]) if x]


def extract(raw_html: str) -> dict:
    p = _Parser()
    try:
        p.feed(raw_html or "")
        p.close()
    except Exception:  # noqa: BLE001 - malformed HTML: keep what was parsed
        pass
    jsonld = []
    for blob in p.jsonld_raw[:10]:
        try:
            jsonld.append(json.loads(blob.strip()))
        except ValueError:
            continue
    out = {"title": re.sub(r"\s+", " ", p.meta.get("og:title") or p.title).strip()[:300], "lang": p.lang,
           "publisher": p.meta.get("og:site_name", ""), "author": p.meta.get("author", ""),
           "published": "", "modified": "", "description": p.meta.get("description") or p.meta.get("og:description", ""),
           "offers": [], "jsonld_types": [], "tables": p.tables[:MAX_TABLES]}
    for k, field in _META_DATES.items():
        if p.meta.get(k) and not out[field]:
            out[field] = p.meta[k][:40]
    for o in (x for doc in jsonld for x in _walk(doc)):
        types = _types(o)
        out["jsonld_types"] += [t for t in types if t not in out["jsonld_types"]]
        if o.get("datePublished") and not out["published"]:
            out["published"] = str(o["datePublished"])[:40]
        if o.get("dateModified") and not out["modified"]:
            out["modified"] = str(o["dateModified"])[:40]
        if o.get("publisher") and not out["publisher"]:
            out["publisher"] = _name(o["publisher"])[:120]
        if o.get("author") and not out["author"]:
            out["author"] = _name(o["author"])[:120]
        if "Product" in types:
            offers = o.get("offers")
            for off in (offers if isinstance(offers, list) else [offers] if offers else []):
                if not isinstance(off, dict):
                    continue
                price = off.get("price") or off.get("lowPrice")
                if price is not None and len(out["offers"]) < 20:
                    out["offers"].append({"name": str(o.get("name", ""))[:160], "price": str(price),
                                          "currency": str(off.get("priceCurrency", "")),
                                          "availability": str(off.get("availability", "")).rsplit("/", 1)[-1]})
    if not out["published"] and p.times:
        out["published"] = p.times[0]
    out["jsonld_types"] = out["jsonld_types"][:15]
    return out


def tables_markdown(tables: list, max_chars: int = 2500) -> str:
    """Tables as Markdown, verbatim cells, stopping before `max_chars`."""
    parts, size = [], 0
    for n, rows in enumerate(tables, 1):
        width = max(len(r) for r in rows)
        lines = [f"جدول {n} ({len(rows)} صفًا):"]
        for i, r in enumerate(rows):
            cells = [c.replace("|", "/") for c in r] + [""] * (width - len(r))
            lines.append("| " + " | ".join(cells) + " |")
            if i == 0:
                lines.append("|" + "---|" * width)
        block = "\n".join(lines)
        if size + len(block) > max_chars:
            if not parts:
                parts.append(block[:max_chars] + "\n...[قُطع الجدول]")
            break
        parts.append(block)
        size += len(block)
    return "\n\n".join(parts)


def summary_line(info: dict) -> str:
    """One line of what the page states about itself, for the agent and the evidence record."""
    bits = []
    for label, k in (("الناشر", "publisher"), ("تاريخ النشر", "published"), ("آخر تحديث", "modified"), ("اللغة", "lang")):
        if info.get(k):
            bits.append(f"{label}: {info[k]}")
    return " | ".join(bits)


# ------------------------------------------------------------------ currency icons and product listings
# Saudi stores draw the new riyal sign as an image: «10.50 <svg class="riyal-svg"><use href="#riyal-symbol"/></svg>».
# Converted to text that is a bare «10.50»: not a price, and nothing on the page says Saudi (production run
# 755e194ad2fd, shubra.online: 16 cold-coffee prices read as no figures at all).
_ICON = r"(?:riyal|ryal|sar[-_]?(?:symbol|sign|icon|logo|svg)|icon[-_]sar|currency[-_]sar|saudi[-_]?riyal)"
_ICON_SVG = re.compile(r"(?is)<svg\b(?:(?!</svg>).)*?" + _ICON + r"(?:(?!</svg>).)*?</svg>")
_ICON_TAG = re.compile(r"(?is)<img\b[^>]*" + _ICON + r"[^>]*>|<(i|span|em)\b[^>]*" + _ICON + r"[^>]*>\s*</\1>")
RIYAL_SIGN = "\u20c1"  # SAUDI RIYAL SIGN (Unicode 17)


def currency_marks(raw_html: str) -> str:
    """The page with each currency icon (an SVG, an image or an empty icon-font element) replaced by «ر.س»."""
    if not raw_html:
        return raw_html
    out = _ICON_SVG.sub(" ر.س ", raw_html)
    out = _ICON_TAG.sub(" ر.س ", out)  # only an empty icon element: one that wraps text is the price itself
    return out.replace(RIYAL_SIGN, " ر.س ").replace("\ufdfc", " ر.س ")


_PRICE_LINE = re.compile(r"^\s*(?:(?:السعر|سعر|price)\s*[:：]?\s*)?(?:(ر\.س|ريال|SAR|SR)\s*)?(\d{1,6}(?:[.,٫]\d{1,2})?)\s*"
                         r"(ر\.س|ريال|SAR|SR)?\s*$", re.I)
# «لونا قهوة بارده موكا 240 مل SAR 5.25»: a product card rendered as one line, the name then its price (carrefourksa.com).
_PRICE_INLINE = re.compile(r"^(?P<name>.*?[\u0621-\u064Aa-zA-Z].*?)\s+(?:(?P<c1>ر\.س|ريال|SAR|SR)\s*(?P<p1>\d{1,6}(?:[.,٫]\d{1,2})?)"
                           r"|(?P<p2>\d{1,6}(?:[.,٫]\d{1,2})?)\s*(?P<c2>ر\.س|ريال|SAR|SR))\s*$", re.I)
_UI = re.compile(r"إضافة|اضافة|للسلة|السلة|شراء|عرض|نظرة|cart|buy|add to|quick view|wishlist|مقارنة|ترتيب", re.I)


_PICTO = re.compile(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\u2139\uFE0F]+")
_BADGE = re.compile(r"\s+(?:Popular|New|Best ?seller|Hot|الأكثر مبيعًا|جديد)\s*$", re.I)


def _clean_name(line: str) -> str:
    """The product name without trailing dots, pictograms and badges («☕ Venti Cold Brew 🔥 Popular ℹ»)."""
    n = _PICTO.sub(" ", re.sub(r"[.…]+$", "", line or "")).strip()
    n = re.sub(r"\s{2,}", " ", n)
    for _ in range(2):
        n = _BADGE.sub("", n).strip()
    return n


def listing_offers(text: str, limit: int = 30) -> list[dict]:
    """Name/price pairs of a product listing written as text: a line that is only a price with its currency, right
    after a line that names a product. Verbatim from the page; prices without a currency are not offers."""
    lines = [ln.strip() for ln in (text or "").splitlines()]
    out, seen = [], set()
    # A label repeated under many items («Hot Coffee», «Cold Coffee» on pricemymeal) is the item's category: the
    # product's name is the line above it («☕ Venti Cold Brew 🔥 Popular ℹ»).
    freq: dict[str, int] = {}
    for ln in lines:
        k = _clean_name(ln)
        if k:
            freq[k] = freq.get(k, 0) + 1
    for i, ln in enumerate(lines):
        m = _PRICE_LINE.match(ln)
        if not m or not (m.group(1) or m.group(3)):
            im = _PRICE_INLINE.match(ln) if len(ln) <= 200 else None
            if im:
                name = _clean_name(im.group("name"))
                price = im.group("p1") or im.group("p2")
                cur = (im.group("c1") or im.group("c2")).upper()
                if (len(re.findall(r"[\u0621-\u064Aa-zA-Z]", name)) >= 3 and not _UI.search(name)
                        and not re.search(r"(?:ر\.س|ريال|SAR|SR)\s*\d|\d\s*(?:ر\.س|ريال|SAR|SR)\b", name, re.I)
                        and not re.match(r"^(?:السعر|سعر|price)\b", name, re.I) and (name, price) not in seen):
                    seen.add((name, price))
                    out.append({"name": name, "price": price.replace("٫", ".").replace(",", "."),
                                "currency": "SAR" if cur in ("ر.س", "ريال", "SAR", "SR") else cur,
                                "availability": "", "from": "listing"})
                    if len(out) >= limit:
                        break
            continue
        j = i - 1
        while j >= 0 and not re.sub(r"[.…\s]", "", lines[j]):  # blank, or a «..» left by a cut description
            j -= 1
        if j < 0:
            continue
        name = _clean_name(lines[j])
        if freq.get(name, 0) >= 3:
            k = j - 1
            while k >= 0 and not re.sub(r"[.…\s]", "", lines[k]):
                k -= 1
            if k >= 0 and _clean_name(lines[k]) and freq.get(_clean_name(lines[k]), 0) < 3 \
                    and not _PRICE_LINE.match(lines[k]):
                name = _clean_name(lines[k])
        if (len(re.findall(r"[\u0621-\u064Aa-zA-Z]", name)) < 3 or len(name) > 160 or _PRICE_LINE.match(name)
                or _UI.search(name)):
            continue
        cur = (m.group(1) or m.group(3)).upper()
        key = (name, m.group(2))
        if key in seen:
            continue
        seen.add(key)
        out.append({"name": name, "price": m.group(2).replace("٫", ".").replace(",", "."),
                    "currency": "SAR" if cur in ("ر.س", "ريال", "SAR", "SR") else cur, "availability": "", "from": "listing"})
        if len(out) >= limit:
            break
    return out


# ------------------------------------------------------------------ marketplace search-result cards
# amazon.sa search: each product is <div data-component-type="s-search-result" data-asin=...> with the name in an <h2>
# and the price in <span class="a-offscreen">‏4.50 ريال</span>. As text the name and the price are separated by the
# rating and «bought last month» lines, so the line-pair reader cannot pair them; the card can.
_CARD = re.compile(r'(?is)<div\b[^>]*data-component-type="s-search-result"[^>]*>')
_ASIN = re.compile(r'data-asin="([A-Z0-9]{10})"')
_H2 = re.compile(r"(?is)<h2\b([^>]*)>(.*?)</h2>")
_OFFSCREEN = re.compile(r'(?is)<span class="a-offscreen">([^<]{1,60})</span>')
_MONEY = re.compile(r"(\d{1,3}(?:[,٬]\d{3})*(?:[.٫]\d{1,2})?|\d+(?:[.٫]\d{1,2})?)\s*(ريال|ر\.س|SAR)|(SAR|ر\.س)\s*(\d+(?:[.,]\d{1,2})?)")


def _txt(h: str) -> str:
    import html as _html
    return re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", " ", h or ""))).strip()


def card_offers(raw_html: str, base_url: str = "", limit: int = 30) -> list[dict]:
    """Name/price/link of each search-result card, verbatim. Cards without a price in a currency are skipped
    (a sponsored slot, «see options»), never filled in."""
    from urllib.parse import urljoin
    h = raw_html or ""
    starts = [m.start() for m in _CARD.finditer(h)]
    out, seen = [], set()
    for i, st in enumerate(starts):
        block = h[st: starts[i + 1] if i + 1 < len(starts) else st + 60_000]
        hm = _H2.search(block)
        if not hm:
            continue
        aria = re.search(r'aria-label="([^"]{3,300})"', hm.group(1))
        name = _txt(aria.group(1) if aria else hm.group(2))
        name = re.sub(r"^(?:إعلان مُموَّل|Sponsored Ad)\s*[-–—:]?\s*", "", name).strip()
        price = None
        for om in _OFFSCREEN.finditer(block):
            label = _txt(om.group(1))
            if re.search(r"سعر القائم|List Price|was", label, re.I):
                continue  # the struck-through list price, not what the buyer pays
            mm = _MONEY.search(label.replace("\u200f", "").replace("\u200e", ""))
            if mm:
                price = (mm.group(1) or mm.group(4)).replace(",", "").replace("٬", "").replace("٫", ".")
                break
        if not price or len(re.findall(r"[\u0621-\u064Aa-zA-Z]", name)) < 3:
            continue
        link = ""
        am = re.search(r'(?is)<a\b[^>]*href="([^"]+)"', block)
        asin = _ASIN.search(block[:600])
        if asin and base_url:
            link = urljoin(base_url, "/dp/" + asin.group(1))
        elif am:
            link = urljoin(base_url, am.group(1).replace("&amp;", "&"))
        key = (name, price)
        if key in seen:
            continue
        seen.add(key)
        out.append({"name": name[:200], "price": price, "currency": "SAR", "availability": "", "url": link,
                    "from": "card"})
        if len(out) >= limit:
            break
    return out
