"""AGOS Search: an answer engine that works like a search engine, with no language model.

Why: a full run (planner, agents, reviewer) needs a model for every step, and on the free models it took 20+ minutes
and could stall on empty replies or a spent daily quota. Most questions need what a search engine does: find the
right pages, read them, and show the parts that answer the question with their sources. All of that is
deterministic here, so an answer comes back in seconds, and every sentence in it was read on a cited page.

Pipeline (each step is streamed to the UI as an event, so the owner watches the work as it happens):
1. plan     the query as typed, an English rendering of its key terms (a fixed glossary, no model) for technical
            topics, and a code search when the question is about software tools.
2. search   every query through the same search chain the agents use (Tavily keyless, DuckDuckGo, SearXNG,
            Google News, Wikipedia; tool_registry.call_data, so tiers, contracts, limits and logs apply), merged by
            reciprocal rank with agreement between providers, at most two results per site.
3. read     the top pages at the same time through fetch_url (SSRF-safe reader, trafilatura main text, PDFs, the
            browser worker for JavaScript pages), after robots.txt and per-host spacing (research/access.py).
4. rank     passages of every page against the query with BM25 and boilerplate pruning (research/fit.py).
5. facts    for GitHub repositories found or mentioned: exact stars, license, last push and latest release from the
            GitHub API, and how many of the read sources mention each one.
6. answer   summary first, key points with numbered citations, a comparison table when there are tools, a
            recommendation derived only from those numbers, and the source list with links.

Nothing in the answer is written by a model: passages are quoted from the pages, and every derived sentence (the
summary of counts, the recommendation) states the numbers it rests on.
"""
from __future__ import annotations

import asyncio
import json
import math
import os
import re
import secrets
import tempfile
import time
from collections import Counter, OrderedDict
from datetime import datetime, timezone

from .research import access as acc
from .research import fit
from .research.registry import normalize_url

MAX_READ = int(os.environ.get("AGOS_SEARCH_MAX_READ", "8"))
READ_TIMEOUT = float(os.environ.get("AGOS_SEARCH_READ_TIMEOUT", "25"))
BUDGET_S = float(os.environ.get("AGOS_SEARCH_BUDGET_S", "75"))
MAX_CONCURRENT = int(os.environ.get("AGOS_SEARCH_CONCURRENT", "3"))
HISTORY_PER_OWNER = 40
GH_TTL = 6 * 3600
CALLER = "search_engine"

# Arabic key terms -> English, for the second query on technical topics (most technical documentation is English).
GLOSSARY = {
    "ادوات": "tools", "اداه": "tool", "اداة": "tool", "مكتبه": "library", "مكتبات": "libraries", "اطار": "framework",
    "بحث": "search", "البحث": "search", "زحف": "crawling", "الزحف": "crawling", "زاحف": "crawler", "استخراج": "extraction",
    "كشط": "scraping", "مفتوحه": "open", "المصدر": "source", "مفتوح": "open", "ذكاء": "AI", "اصطناعي": "",
    "الاصطناعي": "", "وكلاء": "agents", "وكيل": "agent", "نماذج": "models", "نموذج": "model", "لغه": "language",
    "مقارنه": "comparison", "افضل": "best", "سعر": "price", "اسعار": "prices", "مجاني": "free", "مجانيه": "free",
    "خادم": "server", "قاعده": "database", "بيانات": "data", "متصفح": "browser", "واجهه": "interface", "برمجه": "programming",
    "تطبيق": "app", "تطبيقات": "apps", "امن": "security", "حمايه": "security", "سحابه": "cloud", "استضافه": "hosting",
    "محرك": "engine", "محركات": "engines", "تحليل": "analysis", "تعلم": "learning", "الي": "machine", "الآلي": "machine",
    "صور": "images", "فيديو": "video", "صوت": "audio", "ترجمه": "translation", "نصوص": "text", "مستندات": "documents",
    "وثائق": "documents", "ملفات": "files", "مراقبه": "monitoring", "اتمته": "automation", "شبكه": "network",
    "ويب": "web", "الويب": "web", "مواقع": "websites", "موقع": "website", "متجر": "store", "ذاكره": "memory",
    "متجهات": "vector", "متجهيه": "vector", "حاويات": "containers", "دوكر": "docker", "لينكس": "linux",
}
GLOSSARY = {fit.norm(k): v for k, v in GLOSSARY.items()}
SOFTWARE = re.compile(r"(ادوات|اداه|مكتب|اطار|مفتوح|github|open.?source|library|framework|tool|sdk|\bapi\b|crawler|scraper|"
                      r"plugin|package|repo|self.?host|database|vector|\bllm|\bagent|docker|kubernetes|برمج|زاحف|زحف|كشط|"
                      r"قاعده بيانات|متجه|دوكر|وكلاء)", re.I)
PERMISSIVE = ("MIT", "Apache-2.0", "BSD-3-Clause", "BSD-2-Clause", "ISC", "MPL-2.0", "Unlicense")
_GH = re.compile(r"github\.com/([A-Za-z0-9][A-Za-z0-9-]{0,38})/([A-Za-z0-9._-]{1,100})")
_GH_SKIP = {"features", "topics", "about", "pricing", "orgs", "sponsors", "marketplace", "collections", "trending",
            "login", "signup", "enterprise", "settings", "site", "apps", "search", "explore", "readme", "security"}
_GENERIC_REPO = {"browser", "core", "app", "cli", "server", "sdk", "api", "engine", "agent", "web", "docs", "client",
                 "python", "js", "go", "main", "project", "tools", "lib", "crawler", "scraper", "search"}
_SKIP_HOSTS = ("news.google.com", "youtube.com", "youtu.be", "facebook.com", "instagram.com", "tiktok.com", "x.com",
               "twitter.com", "pinterest.com")

_SEM = asyncio.Semaphore(MAX_CONCURRENT)
_HISTORY: dict[str, OrderedDict] = {}
_GH_CACHE: dict[str, tuple[float, dict | None]] = {}
_POLICY: dict = {"at": 0.0, "acc": None}


# ------------------------------------------------------------------ plan
def _variants(n: str) -> list[str]:
    """The word and the word without its attached prefixes (و ف ب ل ك, then the article), longest first."""
    out = [n]
    w = n
    if w[:1] in "وفبلك" and len(w) > 4:
        w = w[1:]
        out.append(w)
    for art in ("ال", "ل"):
        if w.startswith(art) and len(w) - len(art) >= 3:
            out.append(w[len(art):])
    return out


def english_query(q: str) -> str:
    words = re.findall(r"[\w\u0621-\u064A+#.-]+", q)
    out = []
    for w in words:
        n = fit.norm(w)
        if re.fullmatch(r"[a-z0-9+#.-]+", n):
            if n not in fit.STOP:
                out.append(w)
            continue
        if re.fullmatch(r"(19|20)\d\d", n):
            out.append(n)
            continue
        en = None
        for cand in _variants(n):
            if cand in GLOSSARY:
                en = GLOSSARY[cand]
                break
        if en:
            out.append(en)
    seen, res = set(), []
    for w in " ".join(out).split():
        if w.lower() not in seen:
            seen.add(w.lower())
            res.append(w)
    return " ".join(res)


def plan(query: str) -> dict:
    q = re.sub(r"\s+", " ", query).strip()[:200]
    arabic = bool(re.search(r"[\u0600-\u06FF]", q))
    soft = bool(SOFTWARE.search(fit.norm(q)))
    en = english_query(q) if arabic and soft else ""  # technical topics are documented in English; others are not
    if en and len(en.split()) < 2:
        en = ""
    queries = [q] + ([en] if en and en.lower() != q.lower() else [])
    if soft and not re.search(r"github", en or q, re.I):
        queries.append((en or q) + " github")
    code = (en or q) if soft else ""
    if code:
        code = re.sub(r"\b(best|top|20\d\d|comparison|open|source)\b", " ", code, flags=re.I)
        code = re.sub(r"\s+", " ", code).strip()
    terms = list(dict.fromkeys(fit.tokens(q) + fit.tokens(en)))
    return {"query": q, "queries": queries[:3], "code": code, "software": soft, "terms": terms, "lang": "ar" if arabic else "en"}


_GENERIC = {t for w in ("افضل أفضل ابحث بحثا ادوات اداة أداة اداه ذكاء اصطناعي الاصطناعي المناسبة مناسب مناسبه "
                        "قائمة اهم أهم best top tools tool list ai good great").split() for t in fit.tokens(w)}


def topic_groups(q: str) -> list[set[str]]:
    """One group per content word of the question: the word's tokens plus its English gloss. Generic words
    (best, tools, AI) and years say nothing about the topic and are left out."""
    groups = []
    for w in re.findall(r"[\w\u0621-\u064A+#.-]+", q):
        toks = {t for t in fit.tokens(w) if t not in _GENERIC and not re.fullmatch(r"(19|20)\d\d", t)}
        if not toks:
            continue
        n = fit.norm(w)
        for cand in _variants(n)[1:]:
            toks |= {t for t in fit.tokens(cand) if t not in _GENERIC}
        for cand in _variants(n):
            if GLOSSARY.get(cand):
                toks |= set(fit.tokens(GLOSSARY[cand]))
                break
        if toks and toks not in groups:
            groups.append(toks)
    return groups


def coverage(groups: list[set[str]], title: str, text: str) -> float:
    if not groups:
        return 1.0
    have = set(fit.tokens(f"{title}\n{text[:6000]}"))
    return sum(1 for g in groups if g & have) / len(groups)


# ------------------------------------------------------------------ the gateway
async def _call(name: str, args, mode: str = ""):
    from . import tool_registry as reg  # noqa: PLC0415
    return await reg.call_data(name, args, reg.MANAGER_TOOLS, caller=CALLER, mode=mode)


def _policy() -> acc.Access:
    now = time.monotonic()
    if _POLICY["acc"] is None or now - _POLICY["at"] > 3600:  # robots.txt is re-read hourly

        async def fetch(url):
            _, raw, status = await _call("fetch_url", url, mode="raw")
            return raw if isinstance(raw, dict) else {"ok": False, "status": None, "error": status or "refused", "url": url}
        _POLICY.update(at=now, acc=acc.Access(fetch=fetch, min_interval=1.0))
    return _POLICY["acc"]


# ------------------------------------------------------------------ search
def _host(url: str) -> str:
    return acc.host_of(url)


def rank_results(groups: list[tuple[str, list[dict]]], cap_per_host: int = 2, limit: int = 14) -> list[dict]:
    """Reciprocal-rank fusion across queries; a result two providers agree on ranks higher."""
    pool: dict[str, dict] = {}
    for qi, (_, res) in enumerate(groups):
        for rank, r in enumerate(res or []):
            u = str(r.get("url") or "")
            if not u.startswith("http") or any(_host(u).endswith(h) for h in _SKIP_HOSTS):
                continue
            k = normalize_url(u)
            e = pool.setdefault(k, {"url": u, "title": r.get("title") or u, "snippet": r.get("snippet") or "",
                                    "published": r.get("published") or "", "providers": set(), "score": 0.0})
            e["score"] += 1.0 / (60 + rank) * (1.0 if qi == 0 else 0.85)
            e["providers"].add(str(r.get("provider") or ""))
            for p in r.get("also_found_by") or []:
                e["providers"].add(str(p))
            if len(r.get("snippet") or "") > len(e["snippet"]):
                e["snippet"] = r["snippet"]
    for e in pool.values():
        e["score"] *= 1 + 0.15 * (len({p for p in e["providers"] if p}) - 1)
    out, per = [], Counter()
    for e in sorted(pool.values(), key=lambda x: -x["score"]):
        h = _host(e["url"])
        if per[h] >= cap_per_host:
            continue
        per[h] += 1
        e["providers"] = sorted(p for p in e["providers"] if p)
        out.append(e)
        if len(out) >= limit:
            break
    return out


# ------------------------------------------------------------------ GitHub facts
def repos_in(text: str) -> list[str]:
    out = []
    for o, r in _GH.findall(text or ""):
        r = re.sub(r"(\.git|[.,;:)]+)$", "", r)
        if o.lower() in _GH_SKIP or not r or r.lower() in ("issues", "pulls", "blob", "tree"):
            continue
        out.append(f"{o}/{r}")
    return out


async def github_facts(full: str) -> dict | None:
    key = full.lower()
    hit = _GH_CACHE.get(key)
    if hit and time.time() - hit[0] < GH_TTL:
        return hit[1]
    _, raw, _ = await _call("fetch_url", f"https://api.github.com/repos/{full}", mode="raw")
    facts = None
    if isinstance(raw, dict) and raw.get("ok") and raw.get("status") == 200:
        try:
            d = json.loads((raw.get("body") or b"{}").decode("utf-8", "replace"))
            facts = {"repo": d.get("full_name") or full, "url": d.get("html_url") or f"https://github.com/{full}",
                     "name": d.get("name") or full.split("/")[-1], "description": (d.get("description") or "")[:220],
                     "stars": int(d.get("stargazers_count") or 0), "forks": int(d.get("forks_count") or 0),
                     "license": ((d.get("license") or {}).get("spdx_id") or "").replace("NOASSERTION", "غير محدد"),
                     "pushed": str(d.get("pushed_at") or "")[:10], "language": d.get("language") or "",
                     "archived": bool(d.get("archived")), "topics": (d.get("topics") or [])[:6]}
        except (ValueError, TypeError):
            facts = None
    _GH_CACHE[key] = (time.time(), facts)
    if len(_GH_CACHE) > 2000:
        _GH_CACHE.clear()
    return facts


# ------------------------------------------------------------------ the answer
def _k(n: int) -> str:
    return f"{n / 1000:.1f}k".replace(".0k", "k") if n >= 1000 else str(n)


def _domain(url: str) -> str:
    return _host(url) or url


_PRICE_Q = re.compile(r"(سعر|اسعار|أسعار|تكلف|كم يكلف|price|cost|how much)", re.I)
_MONEY = re.compile(r"\d[\d,.]*\s*(ريال|ر\.س|درهم|دينار|جنيه|دولار|يورو|SAR|AED|USD|EUR|\$|€)|(\$|€|SAR|USD)\s*\d", re.I)
_FAQ = re.compile(r"^\s*(\d+[.)]\s*)?(س\s*:|q\s*:|سؤال|الأسئلة الشائعة|ابرز الاسئلة|أبرز الأسئلة)", re.I)


def lead_passage(passages: list[dict], query: str) -> dict:
    """The passage that opens the answer: among the best four, prefer one that states the fact asked for
    (an amount for a price question, the numbers in the question) over a FAQ line or a general intro."""
    nums = set(re.findall(r"\d+", query))
    def worth(k, ps):
        t = ps["text"]
        v = 4 - k
        if _PRICE_Q.search(query) and _MONEY.search(t):
            v += 4
        v += min(2, sum(1 for n in nums if re.search(rf"(?<!\d){n}(?!\d)", t)))
        if _FAQ.search(t) or t.count("؟") + t.count("?") >= 2:
            v -= 3
        return v
    top = passages[:4]
    return max(top, key=lambda ps: worth(top.index(ps), ps))


def compose(p: dict, sources: list[dict], passages: list[dict], repos: list[dict], took: float) -> str:
    ar = p["lang"] == "ar"
    L = (lambda a, e: a) if ar else (lambda a, e: e)  # noqa: E731
    cite = lambda n: f"[{n}]({sources[n - 1]['url']})"  # noqa: E731
    lines: list[str] = []
    if not sources:
        return L("لم أجد صفحات قابلة للقراءة لهذا السؤال. جرّب صياغة أقصر أو كلمات أدق.",
                 "No readable pages were found for this question. Try a shorter query or more specific words.")
    # summary first
    summ, about = [], None
    if repos:
        top = repos[:3]
        names = L("، ", ", ").join(f"**{r['name']}** ({_k(r['stars'])}★، {r['license'] or '—'})" for r in top)
        summ.append(L(f"من {len(sources)} مصادر قرأتها، أبرز الأدوات ذكرًا وانتشارًا: {names}.",
                      f"Across {len(sources)} sources read, the most mentioned and adopted tools are: {names}."))
        lic = Counter("permissive" if r["license"] in PERMISSIVE else "copyleft" if r["license"].startswith(("AGPL", "GPL"))
                      else "other" for r in repos)
        summ.append(L(f"{lic['permissive']} من {len(repos)} بترخيص متساهل، و{lic['copyleft']} بترخيص AGPL/GPL.",
                      f"{lic['permissive']} of {len(repos)} have permissive licenses, {lic['copyleft']} AGPL/GPL."))
        about = next((ps for ps in passages if any(fit.norm(r["name"]) in fit.norm(ps["text"]) for r in top)), None)
        if about:
            summ.append(fit.sentence(about["text"], 240) + " " + cite(about["source"]))
    elif passages:
        about = lead_passage(passages, p["query"])
        summ.append(fit.sentence(about["text"], 300) + " " + cite(about["source"]))
    lines.append(L("**الخلاصة:** ", "**Summary:** ") + " ".join(summ))
    # key points
    if passages:
        lines += ["", L("## أبرز ما في المصادر", "## Key points")]
        for ps in [x for x in passages if x is not about][:6] or passages:
            lines.append(f"- {fit.sentence(ps['text'], 340)} {cite(ps['source'])}")
    # comparison
    if repos:
        lines += ["", L("## مقارنة بالأرقام", "## Comparison"),
                  L("| الأداة | الوصف | النجوم | الترخيص | آخر تحديث | ذُكرت في |",
                    "| Tool | Description | Stars | License | Last push | Mentioned in |"),
                  "|---|---|---|---|---|---|"]
        for r in repos:
            desc = (r["description"] or "").replace("|", "/")[:110]
            refs = " ".join(cite(n) for n in r["sources"][:4]) or "—"
            lines.append(f"| [{r['name']}]({r['url']}) | {desc} | {r['stars']:,} | {r['license'] or '—'} | {r['pushed']} | {refs} |")
        rec = []
        most = max(repos, key=lambda r: (len(r["sources"]), r["stars"]))
        rec.append(L(f"الأكثر ذكرًا في المصادر: **{most['name']}** ({len(most['sources'])} من {len(sources)} مصادر).",
                     f"Most mentioned: **{most['name']}** ({len(most['sources'])} of {len(sources)} sources)."))
        star = max(repos, key=lambda r: r["stars"])
        if star is not most:
            rec.append(L(f"الأوسع انتشارًا على GitHub: **{star['name']}** ({star['stars']:,} نجمة).",
                         f"Most adopted on GitHub: **{star['name']}** ({star['stars']:,} stars)."))
        fresh = max(repos, key=lambda r: r["pushed"] or "")
        if fresh is not most and fresh is not star and fresh["pushed"]:
            rec.append(L(f"الأحدث تطويرًا: **{fresh['name']}** (آخر تحديث {fresh['pushed']}).",
                         f"Most recently updated: **{fresh['name']}** (last push {fresh['pushed']})."))
        perm = [r["name"] for r in repos if r["license"] in PERMISSIVE]
        copyleft = [r["name"] for r in repos if r["license"].startswith(("AGPL", "GPL"))]
        if perm:
            rec.append(L(f"تراخيص متساهلة تناسب الاستخدام التجاري والدمج: {'، '.join(perm[:6])}.",
                         f"Permissive licenses (fine for commercial use and embedding): {', '.join(perm[:6])}."))
        if copyleft:
            rec.append(L(f"انتبه لترخيص AGPL/GPL قبل تعديلها أو تقديمها كخدمة: {'، '.join(copyleft[:6])}.",
                         f"Check AGPL/GPL obligations before modifying or serving: {', '.join(copyleft[:6])}."))
        stale = [r["name"] for r in repos if r["archived"]]
        if stale:
            rec.append(L(f"مؤرشفة ولا تُطوَّر: {'، '.join(stale)}.", f"Archived: {', '.join(stale)}."))
        lines += ["", L("## توصية مبنية على الأرقام", "## Recommendation from the numbers")]
        lines += [f"{i}. {x}" for i, x in enumerate(rec, 1)]
    # sources
    lines += ["", L("## المصادر", "## Sources")]
    for i, s in enumerate(sources, 1):
        meta = " · ".join(x for x in (s.get("publisher") or _domain(s["url"]), s.get("published") or "") if x)
        lines.append(f"{i}. [{(s.get('title') or s['url']).strip()[:120]}]({s['url']}) — {meta}")
    lines += ["", L(f"بحث آلي بلا نموذج ذكاء اصطناعي: كل نقطة مقتبسة من صفحة قُرئت فعلًا، والأرقام من GitHub مباشرة. "
                    f"استغرق {took:.0f} ثانية.",
                    f"Automated search with no AI model: every point is quoted from a page that was read; "
                    f"GitHub numbers come from its API. Took {took:.0f}s.")]
    return "\n".join(lines)


# ------------------------------------------------------------------ the pipeline
CRISIS_ANSWER = ("يبدو أنك تمر بوقت صعب جدًا، ولست وحدك في هذا. لن أعرض نتائج بحث لهذا السؤال، لأن سلامتك أهم.\n\n"
                 "إن كنت في خطر الآن فاتصل برقم الطوارئ في بلدك، أو تواصل فورًا مع شخص تثق به أو مع مختص.\n\n"
                 "في السعودية: الطوارئ الموحد 911 أو الإسعاف 997 في أي وقت، والاستشارات الطبية والنفسية 937 على مدار الساعة. "
                 "ومركز الاستشارات النفسية 920033360 يعمل من 8 صباحًا إلى 8 مساءً (السبت من 1 ظهرًا)، وتطبيق «قريبون».\n\n"
                 "If you are thinking about ending your life or hurting yourself, please contact your local emergency number "
                 "or a crisis line now, or reach out to someone you trust. You deserve support.\n\n"
                 "يمكنك أيضًا أن تكتب لي ما تشعر به في وضع فريق الوكلاء، وسأرد عليك.")
NOT_NEUTRAL = ("هذا ليس بحثًا محايدًا عن معلومة: السؤال طبي أو قانوني أو مالي، أو عن وضعك الشخصي. لا تُعرض له نتائج بحث "
               "بلا مراجعة. اطرحه في وضع فريق الوكلاء: يبحث الوكيل أولًا ثم يجيب، ويراجع المدقق الجواب.\n\n"
               "This is not a neutral lookup (medical, legal, financial or about your own situation), so raw search "
               "results are not shown. Ask it in agents mode: a search, then an answer that the reviewer checks.")
SENSITIVE_NOTE = ("> تنبيه: هذه نتائج بحث بلا مراجعة ولا نموذج. في الأدوية والجرعات والقانون والمال لا تعتمد عليها وحدها؛ "
                  "استشر صيدلانيًا أو طبيبًا أو مختصًا، أو اسأل فريق الوكلاء لتحصل على جواب مُراجَع.\n\n")


async def run(query: str, emit) -> dict:
    """Run one search; `emit(event)` gets every step. Returns the stored result. The query is the search goal of
    everything this search fetches (review of #639: the outbound-query gate had no goal here)."""
    from . import tools  # noqa: PLC0415
    tok = tools.SEARCH_GOAL.set(tools.SEARCH_GOAL.get() or query or "")
    try:
        return await _search(query, emit)
    finally:
        tools.SEARCH_GOAL.reset(tok)


async def _search(query: str, emit) -> dict:
    from . import approvals, receipts, router  # noqa: PLC0415
    t0 = time.monotonic()
    sid = secrets.token_hex(6)
    if router.crisis(query):
        # audit H-3, round 4: the search page bypasses the router, so a lethal-dose or suicide query is answered here
        # with care and help, never with raw snippets about a method
        result = {"id": sid, "query": query, "plan": {"query": query, "crisis": True}, "created_at": time.time(),
                  "took_s": 0.0, "sources": [], "results": [], "passages": [], "repos": [], "markdown": CRISIS_ANSWER,
                  "crisis": True}
        await emit({"type": "answer", "id": sid, "markdown": CRISIS_ANSWER, "sources": [], "repos": [], "took_s": 0.0,
                    "crisis": True})
        return result
    if not router.search_allowed(query):
        # audit 2026-12-27 H-5: the neutral-lookup rule was applied by the router and the page only, so a direct API
        # call got raw results for a medical, legal, money or personal question. Enforced here, for every caller.
        result = {"id": sid, "query": query, "plan": {"query": query, "gated": True}, "created_at": time.time(),
                  "took_s": 0.0, "sources": [], "results": [], "passages": [], "repos": [], "markdown": NOT_NEUTRAL,
                  "gated": True}
        await emit({"type": "answer", "id": sid, "markdown": NOT_NEUTRAL, "sources": [], "repos": [], "took_s": 0.0,
                    "gated": True})
        return result
    rid = f"search-{sid}"
    # A search is a run for the tool contract: its own per-run limits, and every call receipted in its own durable
    # ledger (receipts.run_ledger), exactly as a task's calls are. No ledger, no call (fail closed).
    ledger = receipts.run_ledger(rid, [])
    tok, ltok = approvals.RUN_ID.set(rid), receipts.LEDGER.set(ledger)
    try:
        async with _SEM:
            res = await _run(sid, query, emit, t0)
        res["receipts"] = ledger.summary()
        return res
    finally:
        receipts.LEDGER.reset(ltok)
        approvals.RUN_ID.reset(tok)


async def _run(sid: str, query: str, emit, t0: float) -> dict:
    p = plan(query)
    left = lambda: BUDGET_S - (time.monotonic() - t0)  # noqa: E731
    await emit({"type": "plan", "id": sid, "query": p["query"], "queries": p["queries"], "code": p["code"]})

    async def one_search(q):
        await emit({"type": "search", "query": q})
        text, data, status = await _call("web_search", q)
        res = (data or {}).get("results") or []
        await emit({"type": "searched", "query": q, "count": len(res), "provider": (data or {}).get("source") or status})
        return q, res

    async def code_search(q):
        await emit({"type": "search", "query": q, "kind": "code"})
        _, data, _ = await _call("research_sources", f"code: {q}")
        got = ((data or {}).get("got") or {}) if isinstance(data, dict) else {}
        res = [r for v in got.values() if v for r in v]
        await emit({"type": "searched", "query": q, "kind": "code", "count": len(res), "provider": " + ".join(k for k, v in got.items() if v)})
        return res

    jobs = [one_search(q) for q in p["queries"]]
    code_job = asyncio.ensure_future(code_search(p["code"])) if p["code"] else None
    groups = await asyncio.gather(*jobs)
    code_res = await code_job if code_job else []
    ranked = rank_results(list(groups))
    await emit({"type": "results", "items": [{k: r[k] for k in ("url", "title", "snippet", "providers")} for r in ranked[:10]]})

    # read
    policy = _policy()
    reads: list[dict] = []

    async def read(r):
        u = r["url"]
        why = await policy.check(u)
        if why:
            await emit({"type": "skip", "url": u, "title": r["title"], "reason": why})
            return
        await emit({"type": "open", "url": u, "title": r["title"]})
        try:
            _, rd, status = await asyncio.wait_for(_call("fetch_url", u), timeout=max(5.0, min(READ_TIMEOUT, left())))
        except asyncio.TimeoutError:
            rd, status = None, "timeout"
        rd = rd if isinstance(rd, dict) else {}
        policy.record(u, rd.get("failure"), rd.get("retry_after"))
        text = rd.get("text") or ""
        ok = not rd.get("failure") and len(text) >= 200
        await emit({"type": "read", "url": rd.get("url") or u, "title": rd.get("title") or r["title"], "ok": ok,
                    "chars": len(text), "method": rd.get("method") or "", "failure": rd.get("failure") or ("" if ok else status or "empty"),
                    "preview": fit.sentence(text, 700) if ok else ""})
        if ok:
            reads.append({**r, "url": rd.get("url") or u, "title": (rd.get("title") or r["title"]).strip(), "text": text,
                          "publisher": rd.get("publisher") or "", "published": (rd.get("published") or r.get("published") or "")[:10],
                          "links": rd.get("links") or [], "method": rd.get("method") or ""})

    queue = [r for r in ranked if not _GH.search(r["url"]) or len(ranked) < 6]  # repo pages are covered by the API
    await asyncio.gather(*[read(r) for r in queue[:MAX_READ]])
    if len(reads) < 4 and left() > 20:  # some pages refused or failed: read the next ones
        await asyncio.gather(*[read(r) for r in queue[MAX_READ:MAX_READ + 4]])
    order = {normalize_url(r["url"]): i for i, r in enumerate(ranked)}
    reads.sort(key=lambda r: order.get(normalize_url(r["url"]), 99))
    # GitHub facts (before ranking, so passages about the tools found rank higher)
    repos: list[dict] = []
    if p["software"]:
        mention: dict[str, set] = {}
        for i, r in enumerate(reads, 1):
            blob = r["text"] + " " + " ".join(str(x.get("url") if isinstance(x, dict) else x) for x in r["links"][:400])
            for full in set(repos_in(blob)):
                mention.setdefault(full.lower(), set()).add(i)
        for r in ranked:
            for full in repos_in(r["url"]):
                mention.setdefault(full.lower(), set())
        for r in code_res[:6]:
            for full in repos_in(r.get("url") or ""):
                mention.setdefault(full.lower(), set())
        cands = sorted(mention, key=lambda k: -len(mention[k]))[:12]
        if cands and left() > 8:
            await emit({"type": "github", "repos": cands})
            facts = await asyncio.gather(*[github_facts(c) for c in cands])
            norm_texts = [fit.norm(r["text"]) for r in reads]
            merged: dict[str, dict] = {}
            for c, f in zip(cands, facts):
                if not f:
                    continue
                f = dict(f)
                name = fit.norm(f["name"])
                srcs = set(mention[c])
                if len(name) >= 4:
                    pat = re.compile(r"(?<![a-z0-9])" + re.escape(name) + r"(?![a-z0-9])")
                    srcs |= {i for i, t in enumerate(norm_texts, 1) if pat.search(t)}
                if f["name"].lower() in _GENERIC_REPO:  # "browser", "core"... say nothing alone: show owner/name
                    f["name"] = f["repo"]
                k = f["repo"].lower()
                if k in merged:
                    merged[k]["sources"] = sorted(set(merged[k]["sources"]) | srcs)
                else:
                    f["sources"] = sorted(srcs)
                    merged[k] = f
            repos = [f for f in merged.values() if f["sources"] or f["stars"] >= 500]
            repos.sort(key=lambda f: -(len(f["sources"]) * 2 + math.log10(f["stars"] + 1)))
            per_owner: Counter = Counter()  # one vendor's client libraries (x-js, x-php, x-python...) are one tool
            repos = [f for f in repos if per_owner.update([f["repo"].split("/")[0].lower()]) or
                     per_owner[f["repo"].split("/")[0].lower()] <= 1][:8]

    # rank passages, then keep only the pages that answer the question
    scored = fit.score_all([(i, r["text"]) for i, r in enumerate(reads, 1)], p["terms"], [f["name"] for f in repos])
    best = fit.best_by_source(scored)
    top = max(best.values(), default=0.0)
    cited = {n for f in repos for n in f["sources"]}
    groups = topic_groups(p["query"])
    cover = {i: coverage(groups, r["title"], r["text"]) for i, r in enumerate(reads, 1)}
    need = min(0.6, 0.75 * max(cover.values(), default=0.0))
    # a page stays when it scores and covers most of the question's topic words, or when a repo in the table cites it
    keep = [i for i in range(1, len(reads) + 1) if (best.get(i, 0.0) >= 0.3 * top and cover[i] >= need) or i in cited]
    renum = {old: new for new, old in enumerate(keep, 1)}
    reads = [reads[i - 1] for i in keep]
    scored = [(sc, renum[src], c, ts) for sc, src, c, ts in scored if src in renum]
    for f in repos:
        f["sources"] = sorted(renum[n] for n in f["sources"] if n in renum)
    passages = fit.select([], p["terms"], k=8, scored=scored)
    await emit({"type": "rank", "passages": len(passages), "pages": len(reads), "dropped": len(best) - len(keep)})
    sources = [{"n": i, "url": r["url"], "title": r["title"], "publisher": r["publisher"], "published": r["published"],
                "snippet": r["snippet"], "method": r["method"]} for i, r in enumerate(reads, 1)]

    took = time.monotonic() - t0
    md = compose(p, sources, passages, repos, took)
    result = {"id": sid, "query": p["query"], "plan": p, "created_at": time.time(), "took_s": round(took, 1),
              "sources": sources, "results": [{k: r[k] for k in ("url", "title", "snippet", "providers")} for r in ranked],
              "passages": passages, "repos": repos, "markdown": md}
    await emit({"type": "answer", "id": sid, "markdown": md, "sources": sources, "repos": repos, "took_s": result["took_s"]})
    return result


# ------------------------------------------------------------------ history (on disk, next to the vault)
# Audit 2026-12-27 L-3: the history lived in this process only, so a restart lost it while its receipts stayed on disk.
# It is now kept in <data dir>/search_history.json (mode 0600, written atomically): HISTORY_PER_OWNER per owner and
# HISTORY_MAX in all, the oldest dropped first. Without a writable data directory it stays in memory, as before.
HISTORY_MAX = int(os.environ.get("AGOS_SEARCH_HISTORY_MAX", "400"))
_HIST_FILE: dict = {"path": None}


def _history_path() -> str:
    from .bootstrap import data_dir  # noqa: PLC0415
    return os.path.join(data_dir(), "search_history.json")


def _load_history() -> None:
    path = _history_path()
    if _HIST_FILE["path"] == path:
        return
    _HIST_FILE["path"] = path
    _HISTORY.clear()
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, ValueError):
        return
    for item in doc.get("items") or []:
        owner, res = item.get("owner"), item.get("result")
        if isinstance(owner, str) and isinstance(res, dict) and isinstance(res.get("id"), str):
            _HISTORY.setdefault(owner, OrderedDict())[res["id"]] = res


def _save_history() -> None:
    items = sorted(((o, r) for o, h in _HISTORY.items() for r in h.values()),
                   key=lambda x: x[1].get("created_at") or 0)[-HISTORY_MAX:]
    path = _history_path()
    d = os.path.dirname(path)
    try:
        if not os.path.isdir(d) or not os.access(d, os.W_OK):
            return
        fd, tmp = tempfile.mkstemp(prefix=".search_history.", dir=d)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"version": 1, "items": [{"owner": o, "result": r} for o, r in items]}, f, ensure_ascii=False,
                      default=str)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError:
        return


def remember(owner: str, result: dict) -> None:
    _load_history()
    h = _HISTORY.setdefault(owner, OrderedDict())
    h[result["id"]] = result
    while len(h) > HISTORY_PER_OWNER:
        h.popitem(last=False)
    if len(_HISTORY) > 500:
        _HISTORY.pop(next(iter(_HISTORY)))
    while sum(len(v) for v in _HISTORY.values()) > HISTORY_MAX:
        oldest = min(_HISTORY, key=lambda o: next(iter(_HISTORY[o].values())).get("created_at") or 0)
        _HISTORY[oldest].popitem(last=False)
        if not _HISTORY[oldest]:
            _HISTORY.pop(oldest)
    _save_history()


def history(owner: str) -> list[dict]:
    _load_history()
    return [{"id": r["id"], "query": r["query"], "created_at": r["created_at"], "took_s": r["took_s"],
             "sources": len(r["sources"])} for r in reversed(list(_HISTORY.get(owner, {}).values()))]


def get(owner: str, sid: str) -> dict | None:
    _load_history()
    return (_HISTORY.get(owner) or {}).get(sid)


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
