"""Query-focused passage selection for read pages: BM25 ranking plus boilerplate pruning, with no model.

The approach follows Crawl4AI's content filters (https://github.com/unclecode/crawl4ai, Apache-2.0:
crawl4ai/content_filter_strategy.py, BM25ContentFilter and PruningContentFilter). It is rewritten here in pure
Python for AGOS's own reader output (trafilatura main text, PDF text), not imported: Crawl4AI works on an HTML DOM
and pulls in a browser stack, while AGOS already has the page text and needs Arabic as well as English.

- `chunks()` splits a page into passages of a readable size, keeping headings with the paragraph that follows.
- `prune()` drops what a page repeats on every screen: navigation, cookie and subscription bars, share buttons,
  link lists, very short fragments (the PruningContentFilter idea: text density, link density, known boilerplate).
- `BM25` scores passages against the query over the whole set of pages read for one search, so a term that every
  page repeats counts less than one only the relevant passages contain (k1=1.5, b=0.75, as Crawl4AI uses).
- `select()` returns the best passages with a cap per source and near-duplicate removal.

Arabic is normalized first (alef forms, taa marbuta, alef maqsura, diacritics, tatweel; the article «ال» and the
common attached prefixes on longer words), so «الأدوات» and «أدوات» match.
"""
from __future__ import annotations

import math
import re
from collections import Counter

_DIAC = re.compile(r"[\u064B-\u065F\u0670\u0640]")
_TOKEN = re.compile(r"[a-z0-9][a-z0-9+#.\-]*[a-z0-9+#]|[a-z0-9]|[\u0621-\u064A]+")
STOP = frozenset("""
the a an and or of to in on for with by from at as is are was were be been it its this that these those which who
what how why when where than then there their they them we you your our not no do does did can could should would
will about into over under more most best top vs via using use used also new other such any all each per
في من على إلى الى عن مع او أو و ثم ما ماذا كيف لماذا متى أين هل هذا هذه ذلك تلك التي الذي الذين هو هي هم كان كانت
يكون تكون بين عند كل أي اي بعد قبل حتى لكن لقد قد لا لم لن إن ان أن كما أفضل افضل ابحث اعرض قدم اكتب وضح
""".split())
BOILER = re.compile(
    r"(cookie|cookies|subscribe|newsletter|sign ?in|sign ?up|log ?in|privacy policy|terms of (use|service)|all rights"
    r" reserved|share (on|this)|follow us|skip to|table of contents|read more|advertis|copyright|©|"
    r"ملفات تعريف الارتباط|اشترك|سجّل الدخول|تسجيل الدخول|سياسة الخصوصية|جميع الحقوق|شارك|تابعنا|اقرأ أيضا)", re.I)


def norm(text: str) -> str:  # noqa: D103
    t = _DIAC.sub("", str(text or "").lower())
    return t.translate(str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ة": "ه", "ى": "ي", "ؤ": "و", "ئ": "ي"}))


def _stem(w: str) -> str:
    if re.match(r"[\u0621-\u064A]", w):
        for p in ("وال", "بال", "كال", "فال", "لل", "ال"):
            if w.startswith(p) and len(w) - len(p) >= 3:
                w = w[len(p):]
                break
        for s in ("ات", "ون", "ين", "ها", "ه"):
            if w.endswith(s) and len(w) - len(s) >= 4:
                return w[: -len(s)]
        return w
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"
    if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
        return w[:-1]
    return w


_NSTOP: set = set()


def tokens(text: str) -> list[str]:
    if not _NSTOP:
        _NSTOP.update(norm(w) for w in STOP)
    return [_stem(w) for w in _TOKEN.findall(norm(text)) if w not in _NSTOP and len(w) > 1]


def chunks(text: str, lo: int = 120, hi: int = 900) -> list[str]:
    """Passages of a readable size. A paragraph (blank-line separated) of lo/2 characters or more is its own passage;
    shorter fragments and headings are joined to what follows; a long paragraph is cut at sentence ends near hi."""
    out, cur = [], ""
    paras = [p for p in re.split(r"\n\s*\n", str(text or "")) if p.strip()]
    if len(paras) <= 1:  # text without blank lines (some extractors): every line is a paragraph
        paras = [p for p in str(text or "").split("\n") if p.strip()]
    for para in paras:
        para = "\n".join(re.sub(r"[ \t]+", " ", ln).strip() for ln in para.split("\n") if ln.strip())
        cur = f"{cur}\n{para}" if cur else para
        while len(cur) > hi:
            cut = max(cur.rfind(". ", 0, hi), cur.rfind("؟ ", 0, hi), cur.rfind("? ", 0, hi), cur.rfind("\n", 0, hi))
            cut = cut + 1 if cut > lo else hi
            out.append(cur[:cut].strip())
            cur = cur[cut:].strip()
        heading = len(para) < 90 and not re.search(r"[.!؟?:،,]$", para) and len(para.split()) <= 12
        if len(para) >= lo // 2 and not heading:
            out.append(cur)
            cur = ""
    if cur:
        out.append(cur)
    return out


def prune(passage: str) -> bool:
    """True when a passage is worth keeping."""
    p = passage.strip()
    if len(p) < 60:
        return False
    words = p.split()
    if len(words) < 8:
        return False
    if len(BOILER.findall(p)) >= 2 or (len(p) < 200 and BOILER.search(p)):
        return False
    urls = len(re.findall(r"https?://", p))
    if urls and urls * 12 > len(words):  # a link list
        return False
    lines = [x for x in p.split("\n") if x.strip()]
    if len(lines) >= 4 and sum(len(x) for x in lines) / len(lines) < 28:  # menu-like column of short items
        return False
    letters = len(re.findall(r"[A-Za-z\u0621-\u064A]", p))
    return letters >= 0.5 * len(p)


class BM25:
    def __init__(self, docs: list[list[str]], k1: float = 1.5, b: float = 0.75):
        self.docs, self.k1, self.b = docs, k1, b
        self.n = len(docs)
        self.avg = sum(len(d) for d in docs) / max(self.n, 1)
        df: Counter = Counter()
        for d in docs:
            df.update(set(d))
        self.idf = {t: math.log(1 + (self.n - f + 0.5) / (f + 0.5)) for t, f in df.items()}
        self.tf = [Counter(d) for d in docs]

    def score(self, q: list[str], i: int) -> float:
        tf, dl, s = self.tf[i], len(self.docs[i]), 0.0
        for t in set(q):
            f = tf.get(t)
            if f:
                s += self.idf.get(t, 0.0) * f * (self.k1 + 1) / (f + self.k1 * (1 - self.b + self.b * dl / max(self.avg, 1)))
        return s


def _jaccard(a: set, b: set) -> float:
    return len(a & b) / max(len(a | b), 1)


def clean(passage: str) -> str:
    """Bullets, heading marks and runs of spaces removed from each line."""
    lines = [re.sub(r"^[\s\-–•*#>|]+", "", ln).strip() for ln in passage.split("\n")]
    return "\n".join(ln for ln in lines if ln)


def _codey(p: str) -> bool:
    return len(re.findall(r"[{}();=<>\[\]]|//|::|=>", p)) > 0.03 * len(p)


def _question_only(p: str) -> bool:
    sents = [x for x in re.split(r"(?<=[.!؟?])\s+", p.strip()) if x]
    return sum(1 for x in sents if x.rstrip().endswith(("?", "؟"))) * 2 >= len(sents)


def score_all(pages: list[tuple[int, str]], query_terms: list[str], boost: list[str] | None = None):
    """Every kept passage scored: [(score, source, text, tokens)], best first."""
    items = []
    for src, text in pages:
        for c in chunks(text):
            c = clean(c)
            if prune(c) and not _codey(c) and not _question_only(c):
                items.append((src, c))
    if not items or not query_terms:
        return []
    toks = [tokens(c) for _, c in items]
    bm = BM25(toks)
    q = [_stem(t) for t in query_terms]
    names = [norm(b) for b in boost or [] if len(b) >= 4]
    out = []
    for i, (src, c) in enumerate(items):
        s = bm.score(q, i)
        if re.search(r"\d", c):
            s *= 1.12  # figures (stars, prices, dates, versions) are what readers look for
        if names:
            low = norm(c)
            hits = sum(1 for n in names if n in low)
            s *= 1 + 0.25 * min(hits, 3)  # a passage about the tools found says more than a generic one
        cover = len(set(q) & set(toks[i])) / max(len(set(q)), 1)
        out.append((s * (0.6 + cover), src, c, set(toks[i])))
    out.sort(key=lambda x: -x[0])
    return out


def best_by_source(scored) -> dict[int, float]:
    best: dict[int, float] = {}
    for s, src, _, _ in scored:
        best[src] = max(best.get(src, 0.0), s)
    return best


def select(pages: list[tuple[int, str]], query_terms: list[str], k: int = 8, per_source: int = 2,
           min_score: float = 0.8, boost: list[str] | None = None, scored=None) -> list[dict]:
    """pages: (source number, text). The k best passages as {"source", "text", "score"}, best first."""
    scored = scored if scored is not None else score_all(pages, query_terms, boost)
    out, per, seen = [], Counter(), []
    for s, src, c, ts in scored:
        if s < min_score or len(out) >= k:
            break
        if per[src] >= per_source:
            continue
        if any(_jaccard(ts, x) > 0.6 for x in seen):
            continue
        seen.append(ts)
        per[src] += 1
        out.append({"source": src, "text": c, "score": round(s, 3)})
    return out


def sentence(text: str, limit: int = 320) -> str:
    """The passage cut at a sentence end near `limit` characters."""
    t = re.sub(r"\s+", " ", text).strip()
    if len(t) <= limit:
        return t
    cut = max(t.rfind(". ", 0, limit), t.rfind("؟ ", 0, limit), t.rfind("? ", 0, limit), t.rfind("! ", 0, limit))
    return (t[: cut + 1] if cut > limit // 3 else t[:limit].rsplit(" ", 1)[0] + "…").strip()
