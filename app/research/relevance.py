"""Relevance gate: is this page evidence for THIS study, and for which information?

Why (production run 6a03d324e329, a Saudi market study): the system read an NPR story on cannabis prices, a
Vietnamese article on fuel prices, an arXiv paper on an Arabic dialect model and a story about Russian and Saudi
oil competing in West Africa. Some were marked useful because one study word («السعودي») appeared in them; the
others were marked not useful but still reached the agents through search listings and the reviewer.

Each reading gets, per research facet, one explainable label:
    direct       - about the product (or its category) in the target market, with information for the facet
    supporting   - useful context: the product's category, the market's official statistics, or a topic the facet
                   needs (packaging, shipping, food rules, consumer behaviour) without naming the product
    weak         - mentions the subject in passing, or names it without any information for the facet
    irrelevant   - about another subject or another market
    insufficient - relevant, but the page cannot prove what the facet needs (no figure in its text, a figure that
                   appears only in the title, or data too old for a facet that changes)
Only direct and supporting readings are handed to agents and used to verify figures. The label never replaces
checking the figure itself: a figure still has to appear in the page's text (see app/finmodel.py, _claim_check).

The rules are deterministic, so every decision is reproducible from the stored signals and reasons.
"""
from __future__ import annotations

import re
from datetime import date

VERSION = "4.1"  # shown in /health, so a deploy can be verified by content
USABLE = ("direct", "supporting")
LABEL_AR = {"direct": "ذات صلة مباشرة", "supporting": "ذات صلة مساندة", "weak": "ضعيفة الصلة",
            "irrelevant": "غير ذات صلة", "insufficient": "غير كافية لإثبات المعلومة"}
RANK = {"direct": 4, "supporting": 3, "insufficient": 2, "weak": 1, "irrelevant": 0}

_DIAC = re.compile(r"[\u064B-\u0652\u0640]")


def norm(s: str) -> str:
    """Lower-case, no diacritics or tatweel, one alef, ة→ه, ى→ي: «معلّبة» and «معلبه» match."""
    s = _DIAC.sub("", (s or "").lower())
    return s.translate(str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ة": "ه", "ى": "ي"}))


def _rx(words) -> re.Pattern:
    return re.compile("|".join(re.escape(norm(w)) for w in words if w), re.I)


_AR = "\u0621-\u064A"


def _place_rx(words) -> re.Pattern:
    """Whole words only: «جده» is Jeddah, not the «تجده» (you find it) inside a Vietnamese article; «الخبر» is
    Khobar, not «الخبراء». Arabic allows the proclitics و/ب/ل/ف and the nisba endings (السعودي/السعوديين), not «ه»: «الخبره» is
    expertise."""
    alts = []
    for w in words:
        n = norm(w).strip()
        if not n:
            continue
        if re.search(f"[{_AR}]", n):
            stem = re.escape(n)
            if n.startswith("ال"):  # «للسعوديين»: ل + ال drops the alef
                stem = f"(?:{stem}|(?<=ل)ل{re.escape(n[2:])})"
            alts.append(f"(?<![{_AR}])(?:[وبلف]{{1,2}})?{stem}(?:ي|يه|ين|يون|يين)?(?![{_AR}])")
        else:
            alts.append(f"(?<![a-z]){re.escape(n)}(?![a-z])")
    return re.compile("|".join(alts), re.I)


# Product categories: a page about the category supports a study of a product in it.
CATEGORIES = [
    ("beverages", r"قهوه|كوفي|شاي|عصير|مشروب|مياه|حليب|لبن|طاقه|coffee|tea|juice|drink|beverage|water|milk|soda|latte",
     ["مشروب", "مشروبات", "beverage", "beverages", "drinks", "ready to drink", "ready-to-drink", "rtd", "جاهز للشرب",
      "قهوه", "coffee", "كافيين", "caffeine", "الاغذيه والمشروبات", "food and beverage", "food & beverage"]),
    ("food", r"غذا|اطعمه|طعام|تمر|حلوي|شوكولا|وجبات|مخبوزات|food|snack|dates|chocolate|bakery|sauce",
     ["اغذيه", "غذائي", "غذائيه", "food", "foods", "fmcg", "سلع استهلاكيه", "حلويات", "snack", "snacks"]),
    ("cosmetics", r"عطر|عطور|تجميل|بشره|perfume|fragrance|cosmetic|skincare",
     ["عطر", "عطور", "perfume", "fragrance", "تجميل", "cosmetics", "beauty", "عنايه بالبشره", "skincare"]),
    ("fashion", r"ملابس|ازياء|عبايات|احذيه|fashion|apparel|clothing|shoes",
     ["ملابس", "ازياء", "fashion", "apparel", "clothing", "عبايات", "footwear"]),
    ("software", r"تطبيق|منصه|برنامج|\bapp\b|platform|saas|software",
     ["تطبيق", "تطبيقات", "app", "apps", "منصه", "منصات", "platform", "software", "saas", "تنزيلات", "downloads"]),
    ("food_service", r"مطعم|مقهي|كافيه|restaurant|cafe|coffee shop",
     ["مطعم", "مطاعم", "مقهي", "مقاهي", "cafe", "cafes", "restaurant", "restaurants", "food service"]),
]

# Fields that use the product's category word without being about its market (production run 755e194ad2fd read a
# dental study on coffee and local anaesthesia and an FAO guide to growing Arabica beans, and took both as demand
# evidence for canned cold coffee). Several distinct terms of one field, with no stronger market framing, mean the
# page is about that field, not about selling the product.
OFF_DOMAIN = {
    "طبي": ["مرضي", "مريض", "سريري", "سريريه", "تخدير", "اسنان", "علاج", "اعراض", "مستشفي", "patient", "patients",
            "clinical", "anesthesia", "anaesthesia", "anaesthetic", "anesthetic", "dental", "dentist", "treatment",
            "symptoms", "hospital", "disease", "therapy", "pharmacolog", "cross-sectional", "epidemiolog"],
    "زراعي": ["زراعه", "مزارع", "مزارعين", "حصاد", "شتلات", "تربه", "محصول", "cultivation", "farming", "farmers",
              "farm", "harvest", "irrigation", "seedling", "agronom", "agroforestry", "pruning", "yields", "soil"],
    "مخبري": ["اكريلاميد", "ملوثات", "سميه", "acrylamide", "contaminant", "contaminants", "toxic", "toxicity",
              "chromatograph", "laboratory", "assay", "spectrometr"],
}
OFF_RX = {k: re.compile("|".join(re.escape(w) for w in v), re.I) for k, v in OFF_DOMAIN.items()}
OFF_MIN = 3
OFF_OK = {"regulation", "technology", "literature", "risks"}  # facets a lab, medical or farming source can serve

# What each facet needs, beyond its own name: a page about these topics supports the facet without naming the
# product (packaging and shipping prices for costs, food rules for regulation, retail for channels).
SUPPORT = {
    "costs": ["تغليف", "تعبئه", "عبوات", "علب", "packaging", "cans", "bottles", "شحن", "shipping", "freight", "لوجست",
              "logistics", "نقل", "تخزين", "warehouse", "مستودع", "رواتب", "اجور", "wages", "salary", "ايجار", "rent",
              "جمارك", "customs", "رسوم", "fees", "كهرباء", "electricity", "مواد خام", "raw material", "تكلفه الانتاج",
              "production cost", "تكاليف التشغيل", "operating cost"],
    "regulation": ["هيئه الغذاء والدواء", "الغذاء والدواء", "sfda", "saso", "اشتراطات", "بطاقه البيان", "labeling",
                   "labelling", "ترخيص", "تراخيص", "سجل تجاري", "ضريبه القيمه المضافه", "vat", "الضريبه الانتقائيه",
                   "excise", "مواصفات", "standards", "لائحه", "regulation"],
    "channels": ["تجزئه", "retail", "سوبرماركت", "supermarket", "هايبر", "hypermarket", "بقالات", "بقاله", "grocery",
                 "توصيل", "delivery", "تجاره الكترونيه", "e-commerce", "ecommerce", "موزع", "distributor", "توزيع",
                 "distribution", "سلاسل الامداد", "supply chain", "convenience store"],
    "consumers": ["سلوك المستهلك", "consumer behavior", "consumer behaviour", "purchase intention", "نيه الشراء",
                  "المستهلكين", "consumers", "شريحه", "segment", "سكان", "population", "دخل الفرد", "income", "انفاق",
                  "spending", "شباب", "youth"],
    "demand": ["استهلاك", "consumption", "الطلب على", "demand for", "per capita", "للفرد", "مبيعات", "sales volume",
               "حجم المبيعات"],
    "market_size": ["حجم السوق", "حجم سوق", "market size", "market value", "قيمه السوق", "cagr", "معدل النمو السنوي",
                    "مليار", "billion", "مليون", "million"],
    "prices": ["سعر", "اسعار", "price", "prices", "ريال", "sar", "ر.س", "خصم", "discount", "عرض", "offer"],
    "competitors": ["منافس", "منافسين", "competitor", "competitors", "علامه تجاريه", "علامات", "brand", "brands",
                    "حصه سوقيه", "market share", "شركه", "company"],
    "trends": ["اتجاه", "اتجاهات", "trend", "trends", "نمو", "growth", "توقعات", "forecast"],
    "risks": ["مخاطر", "تحديات", "risk", "risks", "challenge", "challenges"],
}
SUPPORT_RX = {k: _rx(v) for k, v in SUPPORT.items()}
# Commercial framing: terms of the market facets together (a market report names sales, prices, brands, retail).
MARKET_RX = _rx(sorted({w for k in ("market_size", "demand", "prices", "competitors", "channels") for w in SUPPORT[k]}))
# Facets whose information depends on the market: a page about another country does not answer them.
MARKET_FACETS = {"market_size", "demand", "competitors", "prices", "channels", "regulation", "consumers"}
# Facets where a page about the product elsewhere (a global report, a packaging supplier) can still support.
GLOBAL_OK = {"trends", "costs", "technology", "literature", "risks", "market_size"}
NUMERIC = {"market_size", "demand", "prices", "costs", "consumers"}
FRESH = {"market_size", "demand", "prices", "competitors", "trends"}
MAX_AGE = 3

TARGET_PLACES = {
    "SAU": ["السعوديه", "السعودي", "المملكه العربيه السعوديه", "saudi", "ksa", "الرياض", "جده", "الدمام", "مكه",
            "المدينه المنوره", "الخبر", "الطائف", "تبوك", "بريده", "القصيم", "ابها", "حائل", "جازان", "نجران", "الاحساء", "ينبع", "riyadh", "jeddah", "dammam", "mecca", "makkah", "ريال", "sar", "ر.س"],
    "ARE": ["الامارات", "اماراتي", "uae", "emirates", "دبي", "ابوظبي", "dubai", "abu dhabi", "درهم", "aed"],
    "EGY": ["مصر", "مصري", "egypt", "القاهره", "cairo", "جنيه", "egp"],
    "KWT": ["الكويت", "kuwait", "دينار كويتي", "kwd"],
    "QAT": ["قطر", "qatar", "الدوحه", "doha", "qar"],
    "JOR": ["الاردن", "jordan", "عمّان", "دينار اردني", "jod"],
    "OMN": ["سلطنه عمان", "oman", "مسقط", "muscat", "omr"],
    "BHR": ["البحرين", "bahrain", "المنامه", "bhd"],
}
TARGET_TLD = {"SAU": "sa", "ARE": "ae", "EGY": "eg", "KWT": "kw", "QAT": "qa", "JOR": "jo", "OMN": "om", "BHR": "bh"}
# Other countries, to see that a page is about another market (Vietnam fuel prices, US cannabis prices).
FOREIGN = {
    "vn": ["فيتنام", "vietnam", "هانوي", "hanoi", "dong"], "us": ["الولايات المتحدة", "أمريكا", "united states", "u.s.",
    "america", "american", "دولار امريكي"], "gb": ["بريطانيا", "المملكة المتحدة", "united kingdom", "britain", "uk "],
    "eg": ["مصر", "egypt", "جنيه", "egp"], "sy": ["سوريا", "syria", "ليره سوريه"], "ng": ["نيجيريا", "nigeria", "naira"],
    "in": ["الهند", "india", "rupee"], "cn": ["الصين", "china", "yuan"], "ru": ["روسيا", "russia", "ruble"],
    "tr": ["تركيا", "turkey", "turkiye", "lira"], "ir": ["إيران", "iran"], "pk": ["باكستان", "pakistan"],
    "id": ["إندونيسيا", "indonesia"], "jp": ["اليابان", "japan"], "de": ["ألمانيا", "germany"], "fr": ["فرنسا", "france"],
    "ca": ["كندا", "canada"], "au": ["أستراليا", "australia"], "br": ["البرازيل", "brazil"], "mx": ["المكسيك", "mexico"],
    "iq": ["العراق", "iraq"], "lb": ["لبنان", "lebanon"], "ma": ["المغرب", "morocco"], "dz": ["الجزائر", "algeria"],
    "tn": ["تونس", "tunisia"], "ke": ["كينيا", "kenya"], "za": ["جنوب أفريقيا", "south africa"], "gh": ["غانا", "ghana"],
    "ph": ["الفلبين", "philippines"], "th": ["تايلاند", "thailand"], "my": ["ماليزيا", "malaysia"], "kr": ["كوريا", "korea"],
    "ae": ["الإمارات", "uae", "dubai", "دبي"], "kw": ["الكويت", "kuwait"], "qa": ["قطر", "qatar"], "jo": ["الأردن", "jordan"],
    "bh": ["البحرين", "bahrain"], "om": ["سلطنة عمان", "oman"], "sa": ["السعودية", "saudi", "ksa", "الرياض", "riyadh"],
}
# Local currencies: a price in Egyptian pounds is a price in Egypt, whatever the page says about coffee. The US
# dollar is left out on purpose: Saudi stores show USD to foreign visitors (geo-pricing), so it proves no country.
CURRENCIES = {
    "SAU": ["ريال", "ر.س", "﷼", "sar", "sr"], "ARE": ["درهم", "aed"], "EGY": ["جنيه", "egp"],
    "KWT": ["دينار كويتي", "kwd", "د.ك"], "QAT": ["ريال قطري", "qar"], "JOR": ["دينار اردني", "jod"],
    "OMN": ["ريال عماني", "omr"], "BHR": ["دينار بحريني", "bhd"], "_other": ["دينار", "ليره", "lira", "روبيه", "rupee",
    "دونغ", "vnd", "naira", "yuan", "يوان", "ruble", "روبل", "€", "eur", "يورو", "£", "gbp", "استرليني"],
}
_ISO2 = {"SAU": "sa", "ARE": "ae", "EGY": "eg", "KWT": "kw", "QAT": "qa", "JOR": "jo", "OMN": "om", "BHR": "bh"}
_NUM_UNIT = re.compile(r"(\d[\d,.]*)\s*(?:%|٪|ريال|ر\.س|﷼|sar|sr\b|دولار|usd|\$|مليون|مليار|billion|million)", re.I)
_STOPW = set(norm(w) for w in """منتج منتجات جديد جديده السوق سوق في من الى على مع جاهز جاهزه فرصه اطلاق دراسه مشروع خدمه
المنافسين منافسين والطلب الطلب طلب اسعار الاسعار السعودي السعوديه المملكه the a an of in for and to ready new product
products market markets saudi arabia opportunity launch launching study project service competitors demand prices""".split())


class Topic:
    """What the study is about, built once per run from the subject, the country and the facets."""

    def __init__(self, subject: dict | None, country: dict | None, facets=(), today: date | None = None):
        s = subject or {}
        ar = [w for w in re.findall(r"[\u0621-\u064A]{3,}", norm(s.get("ar", ""))) if w not in _STOPW]
        en = [w for w in re.findall(r"[a-z]{3,}", norm(s.get("en", ""))) if w not in _STOPW]
        ar = [re.sub(r"^(?:ال|وال|بال)", "", w) for w in ar]
        ar = [w[:-1] if len(w) > 4 and w.endswith("ه") else w for w in ar]  # «معلبه» also matches «معلب»
        self.head = [w for w in (ar[:1] + en[-1:]) if len(w) >= 3]  # Arabic head first, English head last
        self.mods = [w for w in ar[1:] + en[:-1] if len(w) >= 3]
        self.has_ar, self.has_en = bool(ar), bool(en)
        hay = " ".join(ar + en)
        self.categories = [c for c, pat, _ in CATEGORIES if re.search(pat, hay)]
        # «قهوه» / «coffee» name the category, not the product: alone they do not make a page about canned cold coffee.
        self.generic = {w for w in self.head if any(re.search(pat, w) for c, pat, _ in CATEGORIES if c in self.categories)}
        self.cat_rx = _rx([t for c, _, terms in CATEGORIES if c in self.categories for t in terms]) if self.categories else None
        self.country = country or None
        iso = (country or {}).get("iso")
        self.iso2 = _ISO2.get(iso or "", "")
        self.target_rx = _place_rx(TARGET_PLACES.get(iso, [])) if iso else None
        self.foreign = {k: _place_rx(v) for k, v in FOREIGN.items() if k != self.iso2}
        cur = CURRENCIES.get(iso or "")
        self.cur_rx = _place_rx(cur) if cur else None
        self.cur_foreign_rx = _place_rx([w for k, ws in CURRENCIES.items() if k != iso for w in ws
                                         if not cur or norm(w) not in {norm(c) for c in cur}]) if cur else None
        self.facets = list(facets or [])
        self.today = today or date.today()

    @property
    def known(self) -> bool:
        return bool(self.head or self.categories)


def _count(rx: re.Pattern | None, text: str) -> int:
    return len(rx.findall(text)) if rx is not None and text else 0


def _distinct(rx: re.Pattern | None, text: str) -> int:
    """Different terms, not repetitions: «التوزيع» five times in a film interview is still one topic word."""
    return len({m.lower() for m in rx.findall(text)}) if rx is not None and text else 0


def _year(s: str) -> int | None:
    m = re.search(r"(19|20)\d{2}", s or "")
    return int(m.group(0)) if m else None


def signals(topic: Topic, url: str, title: str, text: str, figures=(), offers=(), tables=()) -> dict:
    """Counts the decision is made from (stored with the label so it can be audited)."""
    t, body = norm(title), norm(text)[:40000]
    hay = t + " " + body
    host = re.sub(r"^https?://", "", (url or "").lower()).split("/")[0]
    tld = host.rsplit(".", 1)[-1] if "." in host else ""
    head_title = sum(1 for w in topic.head if w in t)
    head_n = sum(hay.count(w) for w in topic.head)
    mod_each = {w: hay.count(w) for w in topic.mods}
    mod_n = sum(mod_each.values())
    cat_title = _count(topic.cat_rx, t)
    cat_n = _count(topic.cat_rx, hay)
    target = _count(topic.target_rx, hay) + (3 if topic.iso2 and (tld == topic.iso2 or f".{topic.iso2}/" in (url or ""))
                                             else 0)
    foreign = {k: _count(rx, hay) for k, rx in topic.foreign.items()}
    if tld in topic.foreign and tld != topic.iso2:
        foreign[tld] = foreign.get(tld, 0) + 3  # vietnam.vn: the publisher's own country
    foreign = {k: v for k, v in foreign.items() if v}
    letters = re.findall(r"[\u0621-\u064A]|[a-z]", hay[:20000])
    arabic_page = sum(1 for c in letters if c >= "\u0621") >= 0.3 * max(1, len(letters))
    title_nums = [m.group(1).rstrip(".,") for m in _NUM_UNIT.finditer(t)]
    body_flat = body.replace(",", "")
    title_unproven = [n for n in title_nums if n.replace(",", "") not in body_flat]
    price_text = " ".join([norm(x) for x in (figures or []) if isinstance(x, str)]
                          + [norm(f"{o.get('price', '')} {o.get('currency', '')}") for o in (offers or [])
                             if isinstance(o, dict)])
    currency = {"target": _count(topic.cur_rx, price_text), "foreign": _count(topic.cur_foreign_rx, price_text)}
    return {"currency": currency, "head_title": head_title, "head": head_n, "mods": mod_n, "mod_each": mod_each, "cat_title": cat_title, "category": cat_n,
            "target": target, "foreign": foreign, "figures": len(figures or []), "offers": len(offers or []),
            "tables": len(tables or []), "title_unproven": title_unproven, "chars": len(text or ""),
            "matchable": (topic.has_ar if arabic_page else topic.has_en) or cat_n > 0}


def assess(topic: Topic, facet: str | None, url: str, title: str, text: str, *, figures=(), offers=(), tables=(),
           published: str = "", cls: str = "", method: str = "") -> dict:
    """One facet's verdict for one reading: {label, label_ar, reasons, usable, unproven, signals}."""
    sg = signals(topic, url, title, text, figures, offers, tables)
    hay = norm(title) + " " + norm(text)[:40000]
    reasons, usable, unproven = [], [], []
    f = facet if facet in SUPPORT or facet in NUMERIC else None
    support_n = _distinct(SUPPORT_RX.get(f), hay) if f else max([_distinct(SUPPORT_RX.get(x), hay) for x in topic.facets
                                                                 if x in SUPPORT_RX] or [0])
    content = sg["figures"] + sg["offers"] + sg["tables"]
    market_dep = bool(topic.country) and (f in MARKET_FACETS if f else bool(set(topic.facets) & MARKET_FACETS))
    tgt, fgn = sg["target"], sum(sg["foreign"].values())
    foreign_dom = bool(topic.country) and fgn >= 2 and (tgt == 0 or fgn >= 3 * tgt + 3)
    where = "، ".join(FOREIGN[k][0] for k in sorted(sg["foreign"], key=lambda k: -sg["foreign"][k])[:3])

    if method == "api:worldbank":  # official indicator for a country
        if topic.country and tgt == 0 and fgn:
            return _out("irrelevant", ["مؤشر رسمي لبلد غير البلد المستهدف"], [], [], sg)
        lab = "supporting" if f != "prices" else "weak"
        return _out(lab, ["مؤشر رسمي من البنك الدولي للبلد المستهدف: سياق عام لا يخص المنتج"], ["مؤشر رسمي للبلد"], [], sg)

    off = {k: _distinct(rx, hay) for k, rx in OFF_RX.items()}
    field = max(off, key=off.get)
    if (f not in OFF_OK and off[field] >= OFF_MIN and off[field] > _distinct(MARKET_RX, hay) and not sg["offers"]
            and topic.country):
        return _out("weak", [f"موضوعها {field} يذكر فئة المنتج، لا سوقه ولا بيعه"], [],
                    ["لا تثبت طلبًا ولا سعرًا ولا منافسة ولا تكلفة للمنتج"], sg)

    if topic.generic and len(topic.generic) == len(topic.head):
        # The head word is the category word: the page is about the product only with a modifier (cold, canned).
        strong = sg["head"] >= 1 and sg["mods"] >= 1
    else:
        strong = sg["head_title"] > 0 or sg["head"] >= 2 or (sg["head"] >= 1 and sg["mods"] >= 1)
    category = sg["category"] >= 2 or sg["cat_title"] > 0
    topical = strong or category
    passing = (sg["head"] + sg["category"]) > 0 and not topical

    if not topic.known or not sg["matchable"]:
        # No product name to compare in this page's language: judge by market and facet only, never "direct".
        why = "لا منتج محدد في الطلب" if not topic.known else "لا اسم للمنتج بلغة الصفحة"
        if (foreign_dom and market_dep) or (tgt == 0 and fgn and topic.country):
            return _out("irrelevant", [f"عن سوق آخر ({where}) ولا تذكر السوق المستهدف"], [], [], sg)
        if (market_dep or f in NUMERIC) and tgt == 0 and topic.country:
            return _out("weak", [f"{why}، ولا تذكر السوق المستهدف"], [], [], sg)
        if f in SUPPORT and support_n < 2:
            return _out("weak", [f"{why}، ولا معلومة فيها عن المحور"], [], [], sg)
        reasons.append(f"{why}: حُكم عليها بالسوق والمحور فقط")
        label = "supporting"
        return _finish(label, reasons, usable, unproven, sg, f, content, published, topic, figures, tables, hay)

    if foreign_dom and market_dep and not (topical and f in GLOBAL_OK):
        return _out("irrelevant", [f"عن سوق آخر ({where}) ولا تذكر السوق المستهدف"], [], [], sg)
    cur = sg["currency"]
    if f == "prices" and topic.country and cur["foreign"] and cur["foreign"] > 2 * cur["target"]:
        # «أسعار المشروبات الباردة» in Egyptian pounds is not a Saudi price, even if the page is about cold drinks.
        return _out("irrelevant", ["أسعارها بعملة بلد آخر، فهي ليست أسعار السوق المستهدف"], [],
                    ["لا تثبت سعرًا في السوق المستهدف"], sg)
    if not topical and support_n < 2:
        if passing:
            return _out("weak", ["تذكر المنتج أو فئته ذكرًا عابرًا دون أن تكون عنه"], [], [], sg)
        return _out("irrelevant", ["لا تتناول المنتج ولا فئته ولا موضوعًا يحتاجه المحور"], [], [], sg)
    info = support_n + (sg["offers"] if f in (None, "prices", "competitors") else 0)
    if topical and info == 0 and content == 0:
        return _out("weak", ["تذكر الموضوع لكن لا معلومة فيها عن المحور المطلوب"], [], [], sg)

    if strong:
        if market_dep and tgt == 0:
            label, why = "supporting", "عن المنتج نفسه لكنها لا تخص السوق المستهدف"
        else:
            label, why = "direct", "عن المنتج نفسه" + (" في السوق المستهدف" if tgt else "")
    elif topical:
        if market_dep and tgt == 0 and f not in GLOBAL_OK:
            label, why = "weak", "عن فئة المنتج في سوق غير محدد، والمحور يحتاج السوق المستهدف"
        else:
            label, why = "supporting", "عن فئة المنتج" + (" في السوق المستهدف" if tgt else "") + " دون ذكره بالاسم"
    else:  # supporting topic only (packaging, shipping, food rules, retail)
        if tgt == 0 and fgn and topic.country:
            return _out("irrelevant", [f"لا تخص المنتج، وهي عن سوق آخر ({where})"], [], [], sg)
        if market_dep and tgt == 0 and f not in GLOBAL_OK:
            return _out("irrelevant", ["لا تخص المنتج ولا السوق المستهدف"], [], [], sg)
        if f in NUMERIC and tgt == 0 and topic.country:
            # Dollar swings and food prices with no country named: no figure in it can be a cost in the target market.
            return _out("weak", ["لا تخص المنتج ولا تذكر السوق المستهدف، فأرقامها لا تُنسب إليه"], [], [], sg)
        else:
            label, why = "supporting", "موضوع يحتاجه المحور (" + (facet or "الدراسة") + ") دون ذكر المنتج"
    reasons.append(why)
    return _finish(label, reasons, usable, unproven, sg, f, content, published, topic, figures, tables, hay)


def _facet_figures(f, figures, tables, hay: str) -> int:
    rx = SUPPORT_RX.get(f)
    if rx is None:
        return 0
    n = 0
    for x in list(figures or []) + [str(t) for t in tables or []]:
        if not isinstance(x, str):
            continue
        fx = norm(x)
        i = hay.find(fx[:60]) if fx else -1
        ctx = hay[max(0, i - 150): i + len(fx) + 150] if i >= 0 else fx
        n += bool(rx.search(ctx))
    return n


def _finish(label, reasons, usable, unproven, sg, f, content, published, topic, figures=(), tables=(), hay="") -> dict:
    """Checks that apply to every relevant page: does its text prove figures, and is it fresh enough."""
    if f in NUMERIC and content and not (sg["offers"] and f == "prices"):
        # Only figures about this facet count: price offers are not demand, a café menu's prices are not demand,
        # the world coffee harvest is not a Saudi cost. A figure counts when it, or the text around it, names the facet.
        own = _facet_figures(f, figures, tables, hay)
        sg["facet_figures"] = own
        if own == 0:
            return _out("insufficient", reasons + ["أرقامها ليست عن هذا المحور"], [],
                        unproven + ["لا رقم في الصفحة عن المحور المطلوب"], sg)
    if sg["figures"] or sg["offers"]:
        usable.append(f"أرقام في نص الصفحة: {sg['figures']}، عروض أسعار منظمة: {sg['offers']}")
    if sg["tables"]:
        usable.append(f"جداول: {sg['tables']}")

    for n in sg["title_unproven"]:
        unproven.append(f"الرقم «{n}» في العنوان غير موجود في نص الصفحة")
    numeric = (f in NUMERIC) if f else False
    if numeric and content == 0:
        unproven.append("لا رقم في نص الصفحة يثبت المعلومة المطلوبة")
        reasons.append("ذات صلة لكنها لا تحتوي أرقامًا لهذا المحور")
        label = "insufficient"
    elif numeric and sg["title_unproven"] and sg["figures"] == 0 and sg["offers"] == 0:
        reasons.append("الرقم في العنوان فقط")
        label = "insufficient"

    y = _year(published)
    if y and (f in FRESH if f else False):
        age = topic.today.year - y
        if age > MAX_AGE:
            reasons.append(f"قديمة ({y}، قبل {age} سنوات) والمعلومة متغيرة")
            unproven.append(f"لا تثبت القيمة الحالية: بيانات {y}")
            if label == "direct":
                label = "supporting"
            if f == "prices" and age > 2 * MAX_AGE and label in USABLE:
                label = "insufficient"
    return _out(label, reasons, usable, unproven, sg)


def _out(label, reasons, usable, unproven, sg) -> dict:
    return {"label": label, "label_ar": LABEL_AR[label], "reasons": reasons, "usable": usable, "unproven": unproven,
            "signals": sg}


def best(per_facet: dict) -> str:
    return max((v["label"] for v in per_facet.values()), key=lambda x: RANK[x], default="irrelevant")


def summary(readings) -> dict:
    """Counts by label (best label per reading) for stats and the quality gate."""
    out = {k: 0 for k in LABEL_AR}
    seen = set()
    for r in readings:
        if r.get("id") and r["id"] in seen:  # the same document stored at two addresses counts once
            continue
        seen.add(r.get("id"))
        rel = r.get("relevance")
        if rel:
            out[best(rel)] += 1
    return out
