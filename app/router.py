"""Smart routing: the first decision the orchestrator makes about a request, before any model is called.

Three routes, one deterministic rule set (no model, no network, microseconds):

    ai      the request needs intelligence: building, designing, writing, planning, a complex analysis. The
            orchestrator plans, spawns specialist agents, verifies every output and assembles one answer.
    tools   the request is a lookup or a direct tool job: a quick search, reading a page, an exact calculation,
            running a code snippet. The tools answer it directly (the "Tools" world of the UI); no model is spent.
    hybrid  both: live data must be gathered first, then reasoned over (e.g. "read this page and analyse it",
            "research the current market and write a plan"). The run goes to the orchestrator with the route
            recorded, and the planner is held to a research-first plan (orchestrator.research_first): researcher
            tasks with the real tools run first and every other task depends on their output.

The user can override the automatic choice (setting "routing": auto | ai | tools). An override is honoured and
recorded as such, so the decision shown to the user is always the one that ran.

The tool plan of the `tools` route names tools of the same registry agents use (app/tool_registry.py): the Tools
world and the agent team share one set of tools, one gate, one audit log.
"""
from __future__ import annotations

import re

ROUTES = ("ai", "tools", "hybrid")
MODES = ("auto", "ai", "tools")

# ------------------------------------------------------------------ signals
_DIACRITICS = re.compile(r"[\u064B-\u0652\u0640]")  # harakat + tatweel


def normalize(text: str) -> str:
    t = _DIACRITICS.sub("", text or "")
    t = re.sub(r"[إأآا]", "ا", t).replace("ى", "ي").replace("ة", "ه")
    return " ".join(t.split())


_URL = re.compile(r"https?://[^\s<>\"')\]]+", re.I)
_FENCE = re.compile(r"```(?:python|py)?\s*\n(.*?)```", re.S | re.I)
_CODE_LINE = re.compile(r"^\s*(?:import \w|from \w+ import|def \w+\(|print\(|for \w+ in |class \w+[:(])", re.M)
_ARITH_ONLY = re.compile(r"^[\d\s.,+\-*/×÷%()^]+$")

# words are matched on normalize()d text (alef/yaa/taa-marbuta folded, no diacritics); an Arabic word may carry
# an attached conjunction, preposition or article ("وحلله", "فاكتب", "بالسوق", "للتقرير")
_P = r"\b(?:و|ف|ب|ل|ال|وال|فال|بال|لل)?"
_AI = re.compile(
    _P + r"(?:ابن|ابني|انشئ|اصنع|صمم|طور|برمج|اكتب|صغ|حرر|خطط|خطه|استراتيجيه|حلل|تحليل|دراسه|ادرس|"
    r"اقترح|لخص|تلخيص|ترجم|راجع|حسن|صحح|اشرح|قارن|مقارنه|جدول|تقرير|عرض تقديمي|ميزانيه|دراسه جدوي|"
    r"خطه عمل|نموذج عمل|سيناريو|توقع|تنبا|استشر|استشاره|نصيحه|مقال|محتوي تسويقي|قصه|سيره ذاتيه|"
    r"build|design|develop|create|write|draft|plan|strategy|analy[sz]e|analysis|evaluate|propose|summari[sz]e|"
    r"translate|review|improve|refactor|explain|compare|report|forecast|business plan|feasibility|essay|article)\w*", re.I)
_RESEARCH = re.compile(
    _P + r"(?:ابحث|بحث|دور علي|فتش|تحري|تحر|استقص|استقصاء|اعثر|جد لي|ابحث عن|اخبار|سعر|اسعار|مصادر|مصدر|"
    r"احصاءات|احصائيات|search|find|look ?up|google|news|price|prices|sources|statistics)\w*",
    re.I)
_FRESH = re.compile(_P + r"(?:احدث|اخر|حالي|الحاليه|اليوم|الان|هذا العام|هذه السنه|السوق|202\d|latest|current|today|now|"
                    r"this year|market)\w*", re.I)
_QUESTION = re.compile(r"^\s*(?:ما هو|ما هي|ما معني|من هو|من هي|متي|اين|كم عدد|كم سعر|كم يبلغ|ما عاصمه|ما تعريف|عرف|"
                       r"what is|what are|who is|who are|when|where|how many|how much|define)\b", re.I)
_FETCH = re.compile(_P + r"(?:افتح|اجلب|اقرا|اعرض محتوي|محتوي الصفحه|fetch|open|read|get)\w*", re.I)
_RUN = re.compile(_P + r"(?:شغل|نفذ|run|execute|eval)\w*", re.I)
_CALC = re.compile(r"^\s*(?:احسب|كم يساوي|كم ناتج|ما ناتج|ناتج|calculate|compute|calc|what is)\s*[:：]?\s*", re.I)


def _calc_program(norm: str) -> str | None:
    """'احسب 12 * (3 + 4)' or a bare '12*7%' -> the expression for the exact calculator; None when not pure
    arithmetic (a word problem is reasoning, not arithmetic)."""
    body = _CALC.sub("", norm, count=1).strip().rstrip("؟?=").strip()
    if not body or not re.search(r"\d", body) or not re.search(r"[+\-*/×÷%^]", body):
        return None
    if not _ARITH_ONLY.match(body):
        return None
    return body.replace("^", "**")


def _code(text: str) -> str | None:
    m = _FENCE.search(text or "")
    if m and m.group(1).strip():
        return m.group(1).strip()
    if _CODE_LINE.search(text or "") and len((text or "").splitlines()) >= 2:
        lines = (text or "").splitlines()
        start = next((i for i, ln in enumerate(lines) if _CODE_LINE.match(ln)), 0)
        return "\n".join(lines[start:]).strip()
    return None


def signals(text: str) -> dict:
    norm = normalize(text)
    words = len(norm.split())
    return {
        "words": words,
        "lines": len([ln for ln in (text or "").splitlines() if ln.strip()]),
        "urls": _URL.findall(text or "")[:5],
        "code": _code(text),
        "calc": _calc_program(norm),
        "ai": sorted({m.group(0).lower() for m in _AI.finditer(norm)})[:8],
        "research": sorted({m.group(0).lower() for m in _RESEARCH.finditer(norm)})[:8],
        "fresh": bool(_FRESH.search(norm)),
        "question": bool(_QUESTION.search(norm) or norm.endswith(("?", "؟"))),
        "fetch": bool(_FETCH.search(norm)),
        "run": bool(_RUN.search(norm)),
    }


# ------------------------------------------------------------------ decision
def _decision(route: str, reason: str, sig: dict, plan: list | None = None, mode: str = "auto",
              overridden: bool = False, confidence: float = 0.8) -> dict:
    return {"route": route, "reason": reason, "mode": mode, "overridden": overridden,
            "confidence": round(confidence, 2), "tool_plan": plan or [],
            "signals": {k: v for k, v in sig.items() if k != "code"} | {"code": bool(sig.get("code"))}}


def _search(text: str) -> list[dict]:
    return [{"tool": "agos_search", "args": {"query": " ".join((text or "").split())[:400]}}]


def _auto(text: str, sig: dict) -> dict:
    ai, research, urls = sig["ai"], sig["research"], sig["urls"]
    stripped = _URL.sub("", text or "").strip()
    if sig["code"] and not ai:
        return _decision("tools", "مقطع كود للتشغيل: يكفي تشغيله بأداة run_python دون تخطيط.", sig,
                         [{"tool": "run_python", "args": {"code": sig["code"]}}], confidence=0.9)
    if sig["code"] and ai:
        return _decision("ai", "كود مع طلب شرح أو إصلاح أو تطوير: يحتاج وكيل مبرمج ومدققًا.", sig, confidence=0.85)
    if sig["calc"]:
        return _decision("tools", "عملية حسابية مباشرة: الحاسبة الدقيقة تجيب فورًا دون نموذج.", sig,
                         [{"tool": "calculate", "args": {"program": sig["calc"]}}], confidence=0.95)
    if urls and (ai or len(normalize(stripped).split()) > 8):
        return _decision("hybrid", "رابط مع طلب تحليل أو تلخيص: الأدوات تقرأ الصفحة، ثم يحللها فريق الوكلاء.", sig,
                         [{"tool": "fetch_url", "args": {"url": urls[0]}}], confidence=0.85)
    if urls:
        return _decision("tools", "رابط للقراءة: أداة fetch_url تجلب نص الصفحة مباشرة.", sig,
                         [{"tool": "fetch_url", "args": {"url": u}} for u in urls[:3]], confidence=0.9)
    if ai and (research or sig["fresh"]):
        return _decision("hybrid", "يحتاج بيانات حية ثم تفكيرًا: بحث بالأدوات أولًا، ثم تحليل وتخطيط بالوكلاء.", sig,
                         _search(text), confidence=0.8)
    if ai:
        conf = 0.9 if sig["words"] > 6 else 0.7
        return _decision("ai", "طلب إبداعي أو تخطيطي أو تحليلي: المنسق يخطط ويوزع العمل على وكلاء متخصصين.", sig,
                         confidence=conf)
    if research or sig["question"]:
        if sig["words"] <= 40 and sig["lines"] <= 3:
            return _decision("tools", "بحث أو سؤال عن معلومة: محرك بحث AGOS يجيب من صفحات مقروءة دون نموذج.", sig,
                             _search(text), confidence=0.85)
        return _decision("hybrid", "سؤال بحثي طويل: الأدوات تجمع المصادر، ثم يصوغ الوكلاء جوابًا متحققًا منه.", sig,
                         _search(text), confidence=0.7)
    if sig["words"] <= 8 and sig["lines"] <= 1:
        return _decision("tools", "موضوع قصير بلا مهمة محددة: بحث سريع يكفي، ويمكن تحويله لفريق الوكلاء بنقرة.", sig,
                         _search(text), confidence=0.6)
    return _decision("ai", "طلب مركب أو طويل: يحتاج تخطيطًا وتقسيمًا إلى مهام.", sig, confidence=0.65)


def decide(text: str, mode: str | None = "auto") -> dict:
    """The route for one request. mode: auto (the rules above) | ai | tools (the user's explicit override)."""
    mode = (mode or "auto").lower()
    if mode not in MODES:
        mode = "auto"
    sig = signals(text)
    auto = _auto(text, sig)
    if mode == "auto":
        return auto
    if mode == "ai":
        if auto["route"] in ("ai", "hybrid"):
            return {**auto, "mode": "ai"}
        return _decision("ai", "اخترت فريق الوكلاء يدويًا: المنسق يخطط وينفذ ويتحقق.", sig, mode="ai",
                         overridden=True, confidence=1.0)
    plan = auto["tool_plan"] or _search(text)
    if auto["route"] == "tools":
        return {**auto, "mode": "tools"}
    return _decision("tools", "اخترت الأدوات يدويًا: تُشغَّل مباشرة دون نموذج.", sig, plan, mode="tools",
                     overridden=True, confidence=1.0)
