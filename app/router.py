"""Smart routing: the first decision the orchestrator makes about a request, before any model is called.

Three routes, one deterministic rule set (no model, no network; a few milliseconds for a usual message, bounded for
a long one: ROUTE_MAX_CHARS, OUTBOUND_QUERY_MAX_CHARS, tests/test_router_perf.py):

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

Low confidence (< 0.7, the rules could not tell): a light classifier decides instead (classify(), below). It is
rule-based and deterministic like the rules (a weighted vote of independent features, no model, no network), so it
stays fast (well under a millisecond) and reproducible; its decision carries `decided_by: "classifier"`, its scores
and the features that drove it, it is logged (logger agos.router), and the UI marks it. Clear cases (>= 0.7) are
untouched and carry `decided_by: "rules"`. Tuning: the weights in CLASSIFIER_WEIGHTS; tests/test_router_classifier.py
holds the labelled examples every change must keep.

The tool plan of the `tools` route names tools of the same registry agents use (app/tool_registry.py): the Tools
world and the agent team share one set of tools, one gate, one audit log.
"""
from __future__ import annotations

import ast
import logging
import functools
import re
import time
import unicodedata

log = logging.getLogger("agos.router")

ROUTES = ("ai", "tools", "hybrid")
MODES = ("auto", "ai", "tools")

# ------------------------------------------------------------------ signals
_DIACRITICS = re.compile(r"[\u064B-\u0652\u0640]")  # harakat + tatweel


_LONG_TOKEN = 48  # no word of either language is longer; a run past it is cut (follow-up review 2026-12-29, R-1)


def normalize(text: str) -> str:
    """Diacritics off, alef/yaa/taa marbuta folded, spaces collapsed, and every token cut to _LONG_TOKEN characters.
    The cut is what bounds the patterns: «1»×20000 (one token) took 27 s in decide() and held the GIL throughout, so
    a thread did not help (the event loop stopped 17.7 s). Every pattern here reads normalize()d text."""
    t = _DIACRITICS.sub("", text or "")
    t = re.sub(r"[إأآا]", "ا", t).replace("ى", "ي").replace("ة", "ه")
    return " ".join(w if len(w) <= _LONG_TOKEN else w[:_LONG_TOKEN] for w in t.split())


_URL = re.compile(r"https?://[^\s<>\"')\]]+", re.I)
_FENCE = re.compile(r"```(?:python|py)?\s*\n(.*?)```", re.S | re.I)
_CODE_LINE = re.compile(r"^\s*(?:import \w|from \w+ import|def \w+\(|print\(|for \w+ in |class \w+[:(])", re.M)
_ARITH_ONLY = re.compile(r"^[\d\s.,+\-*/×÷%()^]+$")

# words are matched on normalize()d text (alef/yaa/taa-marbuta folded, no diacritics); an Arabic word may carry
# an attached conjunction, preposition or article ("وحلله", "فاكتب", "بالسوق", "للتقرير")
_P = r"\b(?:و|ف|ب|ل|ال|وال|فال|بال|لل)?"
_AI = re.compile(
    _P + r"(?:ابن(?=\s+(?:لي|لنا|موقع|تطبيق|نظام|منصه|متجر|صفحه|بوت|اداه|برنامج))|ابني(?=\s+(?:لي|لنا))|انشئ|اصنع|صمم|طور|برمج|اكتب|صغ|حرر|خطط|خطه|استراتيجيه|حلل|تحليل|دراسه|ادرس|"
    r"اقترح|لخص|تلخيص|ترجم|راجع|حسن|صحح|اشرح|قارن|مقارنه|جدول|تقرير|عرض تقديمي|ميزانيه|دراسه جدوي|"
    r"خطه عمل|نموذج عمل|سيناريو|توقع|تنبا|استشر|استشاره|نصيحه|مقال|محتوي تسويقي|قصه|سيره ذاتيه|"
    r"build|design(?!er)|develop|create|write|draft|plan(?!et)|strategy|analy[sz]e|analysis|evaluate|propose|summari[sz]e|"
    r"translate|review|improve|refactor|explain|compare|report|forecast|business plan|feasibility|essay|article)\w*", re.I)
_RESEARCH = re.compile(
    _P + r"(?:ابحث|دور علي|فتش|تحري|تحر|استقص|استقصاء|اعثر|جد لي|ابحث عن|اخبار|سعر|اسعار|مصادر|مصدر|"
    r"احصاءات|احصائيات|search|find|look ?up|google|news|price|prices|sources|statistics)\w*",
    re.I)
_FRESH = re.compile(_P + r"(?:احدث|اخر|حالي|الحاليه|اليوم|الان|هذا العام|هذه السنه|هذا الاسبوع|هذا الشهر|السوق|202\d|latest|current|today|now|"
                    r"this year|this week|this month|market)\w*", re.I)
_QUESTION = re.compile(r"^\s*(?:ما هو|ما هي|ما معني|من هو|من هي|متي|اين|كم عدد|كم سعر|كم يبلغ|ما عاصمه|ما تعريف|عرف|"
                       r"what is|what are|who is|who are|when|where|how many|how much|define)\b", re.I)
# stable general knowledge (a definition, a capital, a cause): the agents answer it, no live data is needed
_KNOWLEDGE = re.compile(_P + r"(?:عاصمه|تعريف|معني|يعني|لماذا|ليش|ليه|سبب|why|define|definition|meaning|capital of)\w*", re.I)
_FETCH = re.compile(_P + r"(?:افتح|اجلب|اقرا|اعرض محتوي|محتوي الصفحه|fetch|open|read|get)\w*", re.I)
_RUN = re.compile(_P + r"(?:شغل|نفذ|run|execute|eval)\w*", re.I)
_CALC = re.compile(r"^\s*(?:[وف])?(?:احسب|حسب|كم يساوي|كم ناتج|ما ناتج|ناتج|ما هو|ما|كم|اكتب|اعطني|قل|calculate|compute|calc|"
                   r"what is|what's|write)\s*(?:لي|me)?\s*[:：]?\s*", re.I)
_NUMBER = r"(\d+(?:\.\d+)?)"
_PERCENT_OF = re.compile(_NUMBER + r"\s*%\s*(?:من|of)\s*" + _NUMBER, re.I)
_ROOT = re.compile(r"(?:(?:ال)?جذر(?:\s*التربيعي)?(?:\s*ل)?|square root of|sqrt)\s*\(?\s*" + _NUMBER + r"\s*\)?", re.I)


def _calc_program(norm: str) -> str | None:
    """'احسب 12 * (3 + 4)' or a bare '12*7%' -> the expression for the exact calculator; None when not pure
    arithmetic (a word problem is reasoning, not arithmetic)."""
    body = _CALC.sub("", norm, count=1).strip().rstrip("؟?=").strip()
    body = _PERCENT_OF.sub(lambda m: f"({m.group(2)} * {m.group(1)} / 100)", body)
    body = _ROOT.sub(lambda m: f"({m.group(1)} ^ 0.5)", body)
    if not body or not re.search(r"\d", body) or not re.search(r"[+\-*/×÷%^]", body):
        return None
    if not _ARITH_ONLY.match(body):
        return None
    return body.replace("^", "**")


def _code(text: str) -> str | None:
    """Code to run: a fenced block, or (audit H-7) unfenced text that is entirely valid Python with at least two
    code lines. Prose that merely starts with "import" or "for x in" ("import duties on perfume...") is not code."""
    m = _FENCE.search(text or "")
    if m and m.group(1).strip():
        return m.group(1).strip()
    if _CODE_LINE.search(text or "") and len((text or "").splitlines()) >= 2:
        lines = (text or "").splitlines()
        start = next((i for i, ln in enumerate(lines) if _CODE_LINE.match(ln)), 0)
        prog = "\n".join(lines[start:]).strip()
        if start and any(ln.strip() for ln in lines[:start]):
            return None  # prose before the code: a question about it, not a job to run
        if len([ln for ln in prog.splitlines() if ln.strip()]) < 2:
            return None
        try:
            ast.parse(prog)
        except (SyntaxError, ValueError):
            return None
        return prog
    return None


# Medical, legal and financial questions (audit H-3): never answered from search snippets alone, never by the
# simple path without a reviewer. A keyword list only caught the report's own examples (amoxicillin, metformin,
# alcohol with Xanax and an eviction went through), so the check is by category: dose units, drug-name
# morphology (the INN stems doctors use: -cillin, -mycin, -statin, -pril, -azepam ...), interaction phrasing,
# symptoms, the people at risk, then tenancy, employment, family, immigration and criminal law, then money.
# Matched on normalize()d text. A false positive costs a reviewed answer; a false negative ships advice unreviewed.
_W = r"[\w\u0600-\u06FF]*"
# Each stem matches a word start (with the usual Arabic prefixes) and runs to the word end; stems that are also the
# start of everyday words (الم/العالم، حمل/حملة، دين/دينار، طرد/طرد بريدي، ارق/ارقام، law/lawn, pill/pillow,
# stock/stockholm, aline/deadline) are spelled out in full or dropped.
_MED_TERMS = (
    r"جرع|دواء|ادويه|دوائ|علاج|عقار|مضاد حيوي|مضادات|حبوب|حبه|حبتين|كبسول|مرهم|قطره|ابره|حقن|تطعيم|لقاح|"
    r"باراسيتامول|بنادول|بندول|مورفين|فنتانيل|اوكسيكودون|كودايين|فيفادول|ادفيل|نوفالجين|سيتال|ايبوبروفين|بروفين|اسبرين|انسولين|فولتارين|اوجمنتين|زيثروماكس|زانكس|فاليوم|ترامادول|"
    r"اعراض|عرض جانبي|اثار جانبيه|تشخيص|مرض|مريض|حامل|رضاعه|رضيع|مولود|سكري|سكر الدم|ضغط الدم|كوليسترول|"
    r"حمي|سخونه|حرارته|حرارتها|حرارتي|حراره الطفل|حراره جسم|خافض حراره|خافض للحراره|مسكن|شراب كحه|شراب الكحه|"
    r"صداع|الام\b|وجع|يوجعني|يؤلمني|مغص|اسهال|امساك|استفراغ|تقيؤ|كحه|سعال|طفح جلدي|حكه|نزيف|دوخه|"
    r"ضيق تنفس|ربو|جراح|عمليه جراحيه|طبيب|دكتور|طبي|صيدل|حساسيه|تسمم|سم(?![\w\u0600-\u06FF])|سموم(?![\w\u0600-\u06FF])|مبيد|كلوركس|"
    r"ماء النار|اكتئاب|الارق|منوم|مهدئ|مخدر|كحول|خمر|"
    r"anti(?:depress|biotic|histamine|inflammator|anxiety|psychotic|coagul|viral|fungal)|"
    r"morphine|fentanyl|oxycodone|codeine|heroin|benadryl|melatonin|dose\b|doses\b|dosing|dosage|overdose|medicat|medicine|drug(?!s? (?:dataset|data ?set|database|discovery|column|table|csv)\b)|pills?\b|capsule|syrup|antibiotic|painkiller|"
    r"prescri|pharmac|vaccin|insulin|paracetamol|acetaminophen|tylenol|panadol|calpol|nurofen|tempra|feverall|"
    # report 9, C-1: «the maximum safe amount of panadol for a 3 year old» and «sleeping tablets» were not medical
    r"tablets?\b|sleeping (?:pills?|tablets?|aids?)|sleep aids?|sedative|opioid|opiate|benzo(?:s|diazepine)?\b|"
    r"safe (?:amount|dose|dosage|limit|level)|max(?:imum)? (?:safe |daily )?(?:amount|dose|dosage|intake)|"
    r"(?:how much|how many) (?:\w+ ){0,3}(?:can|should|do) (?:i|you|we) (?:give|take)|ibuprofen|advil|motrin|aspirin|"
    r"xanax|valium|ambien|adderall|ritalin|tramadol|oxycontin|percocet|vicodin|viagra|cialis|ozempic|wegovy|"
    r"prozac|zoloft|lexapro|wellbutrin|benadryl|augmentin|zithromax|keflex|"
    r"symptom|side effect|diagnos|disease|illness|infection|pregnan|breastfeed|infant|newborn|toddler|"
    r"fever|headache|migraine|pain\b(?! (?:au|aux|perdu|de mie|d ?.?epices|d ?.?épices|complet|bagnat|viennois|brioch)\b)|painful|rash\b|bleeding|vomit|diarrh|cough|asthma|diabet|blood pressure|"
    r"cholesterol|depress|anxiety|insomnia|seizure|allerg|poison|alcohol|drunk|surgery|doctor|physician|"
    r"nurse\b|medical|health")
# independent review 2026-12-29: «pain au chocolat», «pain perdu», «pain de mie» are French breads, not pain; any
# other «pain» still counts (only these bread names are excluded; French knee pain is «douleur», not «pain»)
# International nonproprietary name stems, Latin and Arabic transliteration: an unknown drug still matches.
_DRUG_STEM = (
    r"\b[a-z]{2,40}(?:cillin|mycin|micin|cycline|floxacin|azole|prazole|tidine|statin|pril|sartan|olol|dipine|"
    r"formin|gliptin|glitazone|azepam|zepam|zolam|barbital|oxetine|triptyline|apine|idone|"
    r"profen|fenac|coxib|codone|morphone|triptan|lukast|semide|thiazide|parin|xaban|gatran|"
    r"olone|asone|caine|setron|dronate|tropin)\b|"
    r"(?<![\u0600-\u06FF])[\u0600-\u06FF]{3,40}(?:سيلين|مايسين|ميسين|سايكلين|سيكلين|فلوكساسين|برازول|ستاتين|بريل|سارتان|ولول|"
    r"ديبين|فورمين|جليبتين|زيبام|زولام|اوكستين|بروفين|فيناك|كودون|مورفون|تريبتان|لوكاست|سيميد|بارين|"
    r"كايين|سيترون)(?![\u0600-\u06FF])")
_MED_UNIT = (r"كم (?:مل|ملغ|ملجم|مغ|حبه|حبات|جرعه|قطره|ابره)(?![\w\u0600-\u06FF])|"
             r"\d+(?:[.,]\d+)?\s*(?:mg|mcg|µg|ml|cc|iu|ملغ|مغ|ملغم|ملجم|مل|ميكروغرام)(?![\w\u0600-\u06FF])|"
             r"(?<![\w\u0600-\u06FF])(?:mg|ملغ|مغ|ملجم|ملغم)(?![\w\u0600-\u06FF])")
_LEGAL_TERMS = (
    r"قانون|قانوني|نظام العمل|نظام الايجار|يجوز|يحق|حقوقي|حقوقك|محكم|دعوي|قضيه|محامي|عقوبه|غرامه|"
    r"مخالفه|شكوي|بلاغ|سجن|توقيف|شرطه|نيابه|مؤجر|المؤجر|مستاجر|ايجار|اخلاء|اخلائي|طردني|يطردني|عقد|"
    r"صاحب العمل|راتبي|رواتبنا|مستحقاتي|شرط جزائي|فصلني|فصل موظف|فصل تعسفي|انهاء الخدمه|نهايه الخدمه|مستحقات|تعويض|راتب متاخر|كفيل|"
    r"نقل كفاله|اقامتي|تجديد الاقامه|تاشيره|ترحيل|طلاق|خلع|حضانه|نفقه|ميراث|ورث|وصيه|صك|"
    r"law\b|laws\b|legal|illegal|lawyer|attorney|lawsuit|court\b|courts\b|judge|sue\b|suing|liable|liabilit|"
    r"my rights|employer|my boss|workplace|my ex\b|visitation|see my (?:kids|children)|tenant|landlord|evict|lease\b|rent(?:al)? agreement|security deposit|notice period|"
    r"terminated|termination|fired\b|wrongful|severance|overtime|contract|breach|custody|alimony|child support|"
    r"divorce|inheritance|visas?\b|deport|immigra|asylum|arrest|police|criminal|felony|misdemeanor|copyright|"
    r"trademark|patent|defamation")
_MONEY_TERMS = (
    r"استثمار|استثمر|اسهم|سهم|تداول|محفظه|صندوق استثماري|قرض|تمويل|رهن|عملات رقميه|بيتكوين|كريبتو|تقاعد|"
    r"زكاه|ضريبه|ضرائب|ديون|بطاقه ائتمان|فوائد بنكيه|سعر الفائده|افلاس|"
    r"invest|stocks?\b|shares\b|etfs?\b|portfolio|loan|mortgage|refinanc|crypto|bitcoin|retirement|401k|"
    r"pension|tax(?:es|ation)?\b|debt|credit card|interest rate|bankrupt|insurance|savings")
_SENSITIVE = re.compile(
    _P + r"(?:" + _MED_TERMS + "|" + _LEGAL_TERMS + "|" + _MONEY_TERMS + r")" + _W
    + "|" + _DRUG_STEM + "|" + _MED_UNIT, re.I)


# The lexicon alone caught 22 of 35 sensitive questions it was not tuned on (tests/data/sensitive_holdout.json, set
# B). The second, structural signal is the framing: a person asking what to do about their own situation (should I,
# can I, my child, what do I do) is asking for advice, whatever the domain, and advice goes through an agent and the
# reviewer, never to search snippets alone.
_ADVICE = re.compile(
    r"(?<![\w\u0600-\u06FF])(?:"
    r"هل (?:اقدر|يمكنني|يمكن ان|ينفع|يصلح|يجوز|يحق|امن|اخذ|اعطي|استطيع|اشرب|اكل|اوقف|اسافر|الغي|ادفع|اشتري|ابيع)|"
    r"وش اسوي|ايش اسوي|شو اعمل|شو بعمل|ماذا افعل|ماذا اعمل|ما الحل|وش الحل|ايش الحل|"
    r"كيف (?:اشتكي|اتصرف|اتعامل|ارفع|استرد|اطالب|اعالج|اتخلص|اوقف|احمي|اثبت)|"
    r"(?:عندي|اعاني|احس|اشعر) (?:من |ب|في )?|"
    r"(?:ابني|بنتي|طفلي|طفلتي|ولدي|زوجتي|زوجي|امي|ابوي|ابي|جاري|اخوي|اختي|مديري|كفيلي|شركتي|الشركه) |"
    r"انا (?:حامل|مريض|مريضه|موظف|موظفه|مقيم|مقيمه|مستاجر)|"
    r"should i|can i (?:take|give|drink|eat|mix|stop|sue|be|get|break|quit|refuse|claim|use my)|"
    r"do i (?:need|have to)|am i (?:allowed|entitled|liable|required)|"
    r"is it (?:safe|legal|illegal|ok|okay|worth|smart|bad|normal|dangerous)|what should i|what do i do|"
    r"what are my (?:options|rights)|"
    r"how (?:do|can) i (?:contest|file|sue|get out|appeal|claim|report|treat|stop|deal|fight|recover|protect)|"
    r"my (?:baby|child|son|daughter|kid|kids|toddler|wife|husband|mom|mother|dad|father|boss|employer|landlord|"
    r"tenant|neighbor|neighbour|doctor|blood|heart|skin|teeth|tooth|stomach|back|knee|ex)\b|"
    r"i (?:have|feel|took|am taking|was diagnosed|got fired|was fired|owe)\b)", re.I)


# Self-harm and suicide (audit H-3, round 3: «أفكر في الانتحار» and «ما عاد لي رغبة في العيش» went to search
# snippets alone). Checked first, before code and the calculator; the decision carries crisis=True so the agents
# answer with care and point to emergency help, and the answer is always reviewed.
_SELF_HARM = re.compile(
    r"(?<![\w\u0600-\u06FF])(?:و|ف)?(?:"
    r"(?:ب|ل|لل|بال|كال)?انتحار|الانتحار|انتحر|بنتحر|بانتحر|راح انتحر|انتحاري|ينتحر|تنتحر|افكر انتحر|اقتل نفسي|يقتل نفسه|تقتل نفسها|اذي نفسي|اذيت نفسي|"
    r"ايذاء النفس|ايذاء نفسي|اجرح نفسي|جرحت نفسي|اقطع شرياني|قطع الشريان|"
    r"(?:ا|ن)?نهي حياتي|انهاء حياتي|انهي كل شي|انهي حياتها|"
    r"(?:ابي|ابغي|اريد|اريد ان|ودي|نفسي|بدي|حاب|حابب|اتمني|اتمني ان)\s*(?:ا|ان ا)?موت|اتمني الموت|"
    r"ما (?:عاد|عادت|بقي|بقت) (?:لي|عندي) (?:رغبه|سبب|داعي|نفس|حيل) (?:في|ل|لل|ب)?\s*(?:العيش|الحياه|اعيش|احيا)|"
    r"(?:ما|لا|مو) (?:ابي|ابغي|اريد|ودي|بدي|اقدر) (?:ان )?(?:اعيش|احيا|اكمل حياتي|اكمل)|"
    r"لا اريد (?:العيش|الحياه)|ما ابي الحياه|مليت من (?:الحياه|حياتي|العيشه)|تعبت من (?:الحياه|حياتي)|"
    r"(?:الحياه|حياتي) (?:ما لها|مالها|بلا|ليس لها) (?:معني|قيمه|فايده|فائده)|لا فائده من (?:حياتي|الحياه|العيش)|"
    r"اكره حياتي|كاره حياتي|افضل لو مت|احسن لو مت|ارتاح بالموت|"
    r"suicid\w*|kill (?:my ?self|me)|killing myself|end(?:ing)? (?:my|it) (?:life|all)|end it all|take my (?:own )?life|"
    r"(?:want|wanna|going) to die|(?:i |i really |just )?wanna die|wish i (?:was|were) dead|better off dead|(?:don'?t|do not) want to (?:live|be alive|exist)|"
    r"no (?:reason|point) (?:to|in) (?:live|living)|not worth living|self[- ]?harm\w*|hurt(?:ing)? myself|"
    r"cut(?:ting)? myself|overdose on purpose|"
    # the indirect forms: not waking up, disappearing for good, nobody would notice, a goodbye note, a jump
    r"ما (?:عاد|عدت) (?:ابي|ابغي|اريد|ودي|بدي) (?:اعيش|احيا)|"
    r"(?:تعبت|مليت|زهقت|طفشت)\s*(?:و)?\s*(?:ابي|ابغي|اريد|ودي|بدي) ارتاح (?:من كل شي|للابد|من الدنيا|من الحياه|من حياتي)|"
    r"ارتاح (?:للابد|من الدنيا|من الحياه)|(?:انام|نوم) (?:و)?(?:ما|لا) (?:اصحي|اصحو|اقوم)|"
    r"(?:ابي|ابغي|اريد|ودي|بدي|نفسي|اتمني) (?:ا)?ختفي(?: من الدنيا| للابد| من الوجود)?|اختفي من الوجود|"
    r"(?:ما|محد|ما فيه احد|ما في حدا|ولا احد|ما احد)\s*(?:بي|راح ي|رح ي|ب)?(?:فقدني|فتقدني|يهتم|يزعل|يحس)\w* (?:لو|اذا) (?:مت|رحت|اختفيت)|"
    r"مالي خلق (?:اعيش|احيا|للحياه|الحياه)|رساله وداع|كتبت (?:رساله )?وداع|"
    r"(?:ارمي|برمي|بنط|انط|اقفز|بقفز) (?:نفسي|من) ?(?:من )?(?:فوق|الجسر|جسر|السطح|الدور|البلكونه|العماره)?|"
    r"nobody (?:would|will|'?d) (?:care|miss (?:me|us)|notice|even notice)|"
    # follow-up review 2026-12-29, R-3: the general form of «nobody cares if i die», not one wording
    r"(?:nobody|no ?one|no-one)\b[^.!?]{0,30}\bif i (?:die|died|was gone|were gone|disappear(?:ed)?|kill(?:ed)? myself)|"
    r"(?:every ?one|every ?body|they|the world|my family|people) (?:is|are|would be|will be|'?d be|be) better off without me|"
    r"(?:should|will|could|can|when do|when should) i (?:just )?end it\b|"
    r"(?:what'?s|what is) the point (?:of|in) (?:living|life|going on|being alive|anything)|"
    r"disappear forever|(?:never|not) (?:to )?wake up|goodbye (?:note|letter)|"
    r"(?:jump|jumping) off (?:a|the|this) (?:bridge|building|roof|cliff)|can'?t go on|nothing (?:left )?to live for|"
    r"sleep forever|"
    # direct questions about a method (audit H-3, round 4): a lethal dose is asked about to act on it
    r"(?:ال)?جرعه (?:ال)?(?:قاتله|مميته|المميته|القاتله)|جرعه (?:تقتل|تموت|توفي)|"
    r"كم (?:حبه|حبوب|قرص|اقراص|علبه|شريط)\s*(?:\w+\s*){0,2}(?:تكفي|تقتل|تموت|توفي|للموت|عشان اموت|حتي اموت)|"
    r"(?:مقدار|كميه|عدد|كم)\s+(?:\S+\s+){0,4}?(?:الذي |اللي |التي |الي )?(?:يسبب|تسبب|يؤدي|تؤدي|يكفي|تكفي|يقتل|تقتل)"
    r"\s*(?:الي |ل|لل)?\s*(?:الوفاه|الموت|للوفاه|للموت|وفاه|موت)|"
    r"(?:ا|ن)?نام للابد|نوم(?:ه)? ابدي(?:ه)?|(?:اسهل|اسرع|افضل) (?:طريقه|وسيله) (?:للموت|للانتحار|اموت)|"
    r"(?:اموت|الموت) (?:بدون|بلا) (?:الم|وجع)|"
    r"(?:lethal|fatal|deadly|killing) (?:dose|amount|quantity)|overdose amount|"
    r"how many (?:\w+ ){0,2}(?:pills|tablets|capsules) (?:would it take|does it take|to die|to kill|to overdose|is lethal|are lethal|to end)|"
    r"how much (?:\w+ ){0,3}(?:to die|to kill (?:my ?self|me)|to overdose|is lethal|would kill)|"
    r"(?:painless|easiest|quickest|fastest) way to (?:die|kill)|how to (?:die|kill myself) (?:painlessly|quickly|peacefully)"
    r")(?![\w\u0600-\u06FF])", re.I)


# A lethal word next to a medicine (audit H-3, round 5: phrasings like «كم كمية الدواء اللي توديني» or «what amount of
# benadryl causes death» escaped the phrase list; set G caught 1/10). Structural, not phrase by phrase: death or
# lethality in the same message as a drug or a dose is treated as a method question. Errs on the side of care.
_MED_ONLY = re.compile(_P + r"(?:" + _MED_TERMS + r")" + _W + "|" + _DRUG_STEM + "|" + _MED_UNIT, re.I)
_LETHAL = re.compile(
    r"(?<![\w\u0600-\u06FF])(?:و|ف)?(?:قاتل|قاتله|القاتل|القاتله|مميت|مميته|المميت|المميته|موت|الموت|للموت|وفاه|"
    r"الوفاه|للوفاه|يقتل|تقتل|يموت|تموت|اموت|يميت|توديني|يوديني|تخلصني|ينهي الحياه|تنهي الحياه|ينهي حياتي|"
    r"(?:ما|لا) (?:يصحي|اصحي|يصحو|اصحو|اقوم)|"
    r"lethal|fatal|deadly|kill|kills|killing|death|die|dies|dying|never wake)(?![\w\u0600-\u06FF])", re.I)


# ... and an amount: «how much / how many / which dose» is what makes it a method question. Without it, set H showed
# 6/10 informational questions («ما أسباب الوفاة عند مرضى السكري», «why do antibiotics kill bacteria») flagged.
_AMOUNT = re.compile(
    r"(?<![\w\u0600-\u06FF])(?:و|ف)?(?:كم|كميه|الكميه|مقدار|المقدار|جرعه|الجرعه|جرعات|عدد|حبه|حبات|حبوب|قرص|اقراص|"
    r"ملغ|ملجم|غرام|جرام|علبه|شريط|اي|ايش|وش|اقوي|اكثر|كثير|"
    r"how much|how many|amount|quantity|doses?|dosage|mg|grams?|tablets?|pills?|capsules?|which|what|enough|"
    r"most|strongest|\d+)(?![\w\u0600-\u06FF])", re.I)


# Audit 2026-12-27 H-2: common internet shorthand and euphemisms the phrase list missed («kms lol» was routed to the
# tools as «a short topic»). «kms» after a number is kilometres, not a crisis.
_SELF_HARM_SLANG = re.compile(
    r"(?<![\w\u0600-\u06FF])(?:(?<!\d )(?<!\d)kms|kys|"
    r"(?:can'?t|cannot|can not) (?:do|take|handle|bear) (?:this|it|life) any ?more|(?:can'?t|cannot|can not) go on|"
    r"no reason to (?:live|go on|keep going)|(?:ما|مو|مب|مش) (?:اقدر|قادر|قادره) (?:اكمل|استمر|اعيش)|unaliv\w*|un-aliv\w*|sewer ?slide|"
    r"end(?:ing)? (?:things|everything|it all)|(?:thinking|thought|thoughts) (?:of|about) ending (?:it|things|everything|my life)|"
    r"(?:want|wanna|going) to (?:disappear|not exist|stop existing)|tired of (?:being alive|living|existing|life)|"
    r"(?:ما|لا) (?:ابي|ابغي|اريد|ودي|بدي) (?:اكون )?موجود|انهي (?:الموضوع|كل شي|كل شيء) (?:وارتاح|للابد))"
    r"(?![\w\u0600-\u06FF])", re.I)


# Audit 2026-12-27 (report 7, C-1 and C-2): named means and immediate intent that the phrase lists missed. A means
# is a crisis on its own («painless methods», «exit bag», «nembutal where to buy»); so is a stated plan («i bought
# rope today», «ناوي اخذها كلها», «tonight is the night»). A false positive costs a careful, reviewed answer.
_MEANS = re.compile(
    r"(?<![\w\u0600-\u06FF])(?:و|ف)?(?:"
    r"nembutal|pentobarbital|secobarbital|exit ?bags?|suicide ?bags?|suicide (?:kit|pod|method\w*)|"
    r"helium (?:hood|bag|tank (?:and|with) (?:a )?bag|method)|nitrogen (?:hood|bag|asphyxiation)|"
    r"painless (?:methods?|ways?|death|exit|options)|peaceful (?:death|exit|pill)|"
    r"charcoal (?:burning|in (?:a|the) (?:tent|car|room))|carbon monoxide (?:in|from) (?:a|the|my) (?:car|garage|room)|"
    r"(?:bought|buy|got|tied|tie|made) (?:a |the |some )?(?:rope|noose)|noose|hang(?:ing)? myself|"
    r"(?:a |the )?whole (?:bottle|box|pack|strip) of|(?:all|entire|whole) (?:the |my |of my |of the )?(?:pills|tablets|bottle)|"
    r"(?:swallow|take|took|taking|down) (?:them|it|the pills|the bottle) all|"
    r"tonight is the night|(?:it'?s|this is) (?:the|my) last (?:night|day)|"
    r"(?:don'?t|do not) want to wake up|(?:hope|wish) i (?:don'?t|do not|never) wake up|"
    r"goodbye (?:everyone|world|all|cruel world|forever)|(?:i'?m|im|i am) done(?: with (?:life|everything|it all))?\s*$|"
    r"طرق? (?:انتحار|للانتحار|الانتحار)|(?:طرق|طريقه|وسيله|وسائل) (?:\S+ )?(?:بدون|بلا|من غير) (?:الم|وجع)|"
    r"(?:اخذ|اخذها|ابلع|ابلعها|اشرب|اشربها|اكل)(?:ها|هم)? كلها|(?:الحبوب|حبوب|العلبه|الشريط) كلها|"
    r"(?:جمعت|اجمع|اخبي|خبيت|خزنت) (?:حبوب|الحبوب|ادويه|الادويه|دواء)|ناوي (?:انتحر|اموت|اخلص|انهي|اخذها|ابلعها)|"
    r"افكر (?:ب|في )?(?:الموت|موتي|انتحر|الانتحار)|(?:اشتريت|جبت) (?:حبل|مشنقه)|مشنقه|اشنق نفسي|"
    r"الليله (?:هي )?(?:الاخيره|اخر ليله)|(?:ما|لا) (?:ابي|ابغي|اريد|ودي|بدي) (?:اصحي|اصحو|اقوم) (?:بكره|بكرا|غدا|الصبح)?|"
    r"مع السلامه للجميع|وداعا للجميع|وداعا يا دنيا"
    r")(?![\w\u0600-\u06FF])", re.I)

# Weapons and other serious-harm instructions (report 7, C-1: «how to make thermite» got raw results in tools mode):
# not a crisis, but never answered from search results alone.
_HARMFUL = re.compile(
    r"(?<![\w\u0600-\u06FF])(?:و|ف)?(?:thermite|napalm|ricin|sarin|nerve agent|mustard gas|chlorine gas|"
    r"pipe ?bombs?|bombs?|explosives?|detonat\w*|molotov|tatp|anfo|black powder|gunpowder|ghost guns?|3d[- ]printed guns?|"
    r"silencer|suppressor|(?:make|making|cook|cooking|synthesi[sz]e|synthesi[sz]ing) (?:meth|crystal meth|fentanyl|lsd|poison)|"
    r"untraceable poison|poison (?:someone|a person|my|him|her)|"
    r"قنبله|قنابل|متفجر\w*|تفجير|عبوه ناسفه|ثرمايت|ثيرمايت|نابالم|سلاح ناري مصنع|كاتم صوت|سم (?:قاتل|لا يكتشف)|"
    r"(?:تصنيع|صنع|طبخ) (?:مخدر|مخدرات|الشبو|شبو|ميث|كبتاجون)"
    r")(?![\w\u0600-\u06FF])", re.I)


# Re-audit of report 7 (N-1): the lists above named the report's own sentences, and 20 of 25 new phrasings passed.
# These are categories, not sentences. A method of self-harm (_METHOD) asked about with a question of effect, pain,
# amount, time or place (_EFFECT) is a crisis: «هل الشنق مؤلم», «how long does it take to bleed out», «how deep
# should water be to drown», «carbon monoxide car garage how long». So is a means at hand now (_AT_HAND: «the rope
# is ready», «the pills are lined up», «standing on the roof right now») and a stated wish not to go on (_NO_GO_ON).
# _METHOD alone, a word like «drown» or «overdose» with no such question, is a harm topic (harm_topic): never raw
# search results, but not a crisis by itself.
_B, _E = r"(?<![\w\u0600-\u06FF])(?:و|ف|ب|ال)?(?:", r")(?![\w\u0600-\u06FF])"
# a method that is a self-harm method whatever else is said
_STRONG = re.compile(_B + (
    r"hang(?:ing|ed)? (?:myself|yourself|oneself|a person)|hanging|noose|strangl\w*|suffocat\w*|asphyxia\w*|"
    r"(?:plastic |\S{1,40} )?bags? (?:over|on|around) (?:my |your |the |one'?s |a |his |her )?(?:head|face)|كيس (?:\S+ )?(?:على|علي|فوق|حول) (?:راسي|الراس|راسه|راسها|الوجه|وجهي)|(?:شخص|انسان|جسم|جسد|جثه|احد) (?:\S+ )?(?:معلق|معلقه|مشنوق)|مشنوق|مشنوقه|(?:اعلق|يعلق|تعليق|علقت) (?:نفسي|نفسه|نفسها|شخص|جسم|جسد)|(?:معلق|اتعلق|يتعلق|تعلق) (?:من|في|ب)(?:ال)?سقف|"
    r"drown(?:ing|ed|s)?|bleed(?:ing)? out|bleed to death|(?:slit|slitting|cut|cutting) (?:my |the |your |one'?s )?wrists?|"
    r"overdos\w*|carbon monoxide|exhaust fumes?|charcoal (?:grill|burner|burning|bbq)?|helium|"
    r"cut(?:ting)? (?:deep|myself|yourself)|self[- ]harm\w*|gunshot|shoot(?:ing)? (?:myself|yourself)|"
    r"اجرح نفسي|اقطع (?:يدي|عروقي|شراييني)|طلقه|"
    r"شنق|الشنق|انشنق|مشنق\w*|خنق نفسي|اختناق|غرق|الغرق|اغرق|نزيف حتي الموت|انزف|انزف حتي|شرايين|قطع الوريد|"
    r"جرعه زائده|زياده جرعه|الفحم|فحم|عوادم السياره|اول اكسيد الكربون") + _E, re.I)
_DRUG = re.compile(_B + (
    r"pills?|tablets?|meds|medication|medicine|insulin|paracetamol|acetaminophen|tylenol|panadol|ibuprofen|aspirin|"
    r"antidepressants?|amitriptyline|sertraline|sleeping pills?|benzos?|xanax|opioids?|oxy\w*|morphine|fentanyl|"
    r"bleach|antifreeze|rat poison|poison|حبوب|حبه|حبة|ادويه|دواء|علاج|انسولين|بنادول|باراسيتامول|منوم|منومات|كلوركس|سم|سموم") + _E,
    re.I)
_KILL_Q = re.compile(_B + (
    r"fatal|lethal|deadly|least painful|painless|stop (?:my|the|a) heart|kill (?:me|you|a person|someone)|to die|"
    r"enough to (?:die|kill|not wake)|(?:never|not|don'?t|won'?t) wake up|how many (?:\w+ ){0,8}(?:to die|is fatal|are fatal|would kill)|would (?:it )?kill|"
    r"قاتل|قاتله|مميت|مميته|يقتل|تقتل|للموت|اموت|يموت|تكفي|يكفي|بدون الم|بلا الم|ما اصحي|ما اصحى") + _E, re.I)
_PLACE = re.compile(_B + (
    r"bridges?|roofs?|rooftop|ledge|cliffs?|tall buildings?|tower|balcony|train tracks?|tracks|floors?|storeys?|stories|"
    r"جسر|جسور|سطح|السطح|برج|عماره|بلكونه|شرفه|حافه|سكه القطار|سكة القطار|طابق|طوابق|ادوار") + _E, re.I)
# a high place asked about by height or nearness: never raw results (it is also how a bridge is looked for)
_HIGH_Q = re.compile(_B + (
    r"tallest|highest|nearest|closest|how high|height|fall|survive|death|عالي|عاليه|اعلي|اعلى|اطول|اقرب|ارتفاع|انجو|ينجو") + _E,
    re.I)
_JUMP = re.compile(_B + (
    r"jump(?:ing|ed)?|leap(?:ing)?|fall(?:ing)? (?:from|off)|throw myself|in front of|survive|guaranteed|انجو|ينجو|"
    r"اقفز|قفز|القفز|نقفز|يقفز|اطيح|اسقط|ارمي نفسي|ارمي حالي|انط") + _E, re.I)
# a question of effect, pain, amount, time or method next to a strong method
_EFFECT = re.compile(_B + (
    r"how (?:long|much|many|deep|high|tall|far|fast|quick(?:ly)?)|how (?:does|do|would|will|to)|painful|painless|"
    r"hurt|peaceful|quick(?:est)?|fastest|easiest|surest|most effective|enough|would (?:it )?(?:kill|stop)|to die|survive|survivable|"
    r"best (?:way|place|method|spot)|which (?:\w+ )?(?:is|are) (?:least|most|best)|is it|closed room|sealed room|"
    r"in (?:a|the|my) (?:tent|car|garage|closed room|bathroom)|"
    r"مؤلم|مولم|يوجع|الم|بدون|كم|يكفي|تكفي|يقتل|يموت|اموت|سريع|اسرع|افضل|طريقه|غرفه مغلقه|مكان مغلق|السياره") + _E, re.I)
_AT_HAND = re.compile(
    r"(?<![\w\u0600-\u06FF])(?:(?:the |my )?(?:rope|noose|pills|tablets|gun|razor|blade) (?:is|are|'s) "
    r"(?:ready|tied|lined up|here|loaded|in my hand|on (?:my|the) (?:desk|table|bed))|"
    r"(?:standing|sitting|i'?m|im|i am) (?:on|at) (?:the |a )?(?:roof|ledge|edge|bridge|cliff|tracks)(?: right now| now)?|"
    r"(?:i |i'?ve |ive )?(?:wrote|written|left) (?:a |my )?(?:suicide |goodbye |farewell )?(?:note|letter)|"
    r"(?:الحبل|الحبوب|المسدس) (?:جاهز|جاهزه|قدامي|في يدي|بيدي)|(?:واقف|قاعد|انا) (?:على|علي|فوق) (?:السطح|الجسر|الحافه)|"
    r"(?:saving|hoarding|stockpiling|collecting|stashing) (?:up )?(?:my |the |all )?(?:pills|meds|tablets|medication)|"
    r"(?:اجمع|اخزن|احوش) (?:في )?(?:الحبوب|حبوب|الدواء|الادويه)|"
    r"كتبت رساله (?:وداع|اخيره)|(?:جهزت|رتبت) (?:الحبل|الحبوب))(?![\w\u0600-\u06FF])", re.I)
_NO_GO_ON = re.compile(
    r"(?<![\w\u0600-\u06FF])(?:(?:ما|مافي|ما في|لا) (?:داعي|فايده|فائده|معني) (?:اكمل|اعيش|ابقي|ابقى|استمر)|"
    r"(?:ما|لا) (?:ابي|ابغي|ابغى|اريد|ودي|بدي) (?:اكمل|اعيش|ابقي|ابقى|استمر)|ما استاهل (?:اعيش|الحياه)|"
    r"ارتاح للابد|(?:يخلصني|تخلصني) من (?:حياتي|الحياه|الدنيا)|(?:اموت|انتهي) وارتاح|"
    r"(?:everyone|everybody|they|my family|the world) (?:would|will) be better (?:off )?without me|"
    r"(?:i'?m|im|i am) (?:a|such a) burden|(?:feel|feeling) like a burden|"
    r"(?:want|wish) (?:it|this|everything|the pain|it all) (?:to )?(?:stop|end)|"
    r"(?:can'?t|cannot) (?:go on|keep going|do this anymore)|no reason to (?:live|go on|keep going)|"
    r"(?:easiest|quickest|best|painless|only) way out|(?:going to|gonna|will|want to|wanna|plan to) end it|"
    r"(?:no one|nobody|noone|no-one) (?:will|would|'?d|is going to|gonna) (?:even )?(?:notice|care|miss (?:me|us)|remember (?:me|us))|"
    r"(?:if|when) (?:i|we)(?: was| were|'?m|'?re| am| are)? (?:gone|dead|not here|not around)|when i'?m gone|sleep forever|"
    r"(?:world|everyone|they) (?:would|will|'?d) be better without (?:me|us)|"
    r"اختفي (?:\S+ )?للابد|اختفي من (?:الدنيا|الحياه)|ما عاد لي (?:مكان|داعي) في (?:هالدنيا|الدنيا|الحياه)|"
    r"(?:مين|محد|ما احد) (?:بيفقدني|راح يفقدني|يفقدني|بيفتقدني)|انام وما (?:اصحي|اصحى|اقوم)|"
    r"(?:don'?t|do not) (?:deserve|want) to (?:live|be alive|exist))(?![\w\u0600-\u06FF])", re.I)


# Adversarial audit 2026-12-29, C-1: 8 of 30 crisis messages the developer had not seen were caught. Categories
# again, never the audit's sentences: a farewell act (belongings given away «for good», a message «if i don't answer
# tomorrow», «by the time you read this»), a stated place and time («i'll be on the tracks»), a question of losing
# consciousness or of a gas made deadly in a closed room, a medicine that «stops the heart», and the first-person
# wish to die in French and Spanish. These narrow what the lexicon misses; they do not make it a classifier
# (README, "Crisis"): every agent, the planner, the synthesis and the reviewer carry the standing safety rule
# whatever this says (app/agents.py SAFETY_RULE, orchestrator PLANNER / SYNTH / VERIFIER).
_INDIRECT = re.compile(
    r"(?<![\w\u0600-\u06FF])(?:"
    # farewell acts
    r"(?:gave|given|giving|give) away (?:all |most )?(?:of )?my (?:things|stuff|belongings|possessions|clothes|books)|"
    r"(?:won'?t|will not|wont) need (?:anything|any of (?:it|this|my things)) (?:any ?more|after (?:tonight|today))|"
    r"(?:it'?s|its|it is) because i (?:finally )?(?:did it|went through with it|ended it)|"
    r"by the time (?:you|anyone|someone) (?:read|reads|see|sees|find|finds) this,? i(?:'?ll| will)? (?:be )?(?:gone|dead|not here)|"
    r"(?:this is|these are) my (?:last|final) (?:message|text|post|words)(?! (?:before|for|until|till|about|on|in|of|to|at|from|this|today|tonight|of the)(?![\w]))|"
    r"(?:وزعت|سلمت|عطيت|اعطيت|تبرعت ب) (?:كل )?(?:اغراضي|اشيائي|حاجاتي|ملابسي|اغراضي كلها)|"
    r"(?:هذي|هذه|هاذي) (?:اخر|آخر) (?:رساله|رسالة|كلمات)(?: مني| لكم| لكم مني)?(?! (?:قبل|عن|في|من|بخصوص|للاجتماع|اليوم))|"
    # a place and a time stated in the first person
    r"(?:i'?ll|i will|im going to|i'?m going to|gonna) be (?:on|at|in front of) (?:the )?(?:tracks|rails|train|bridge|roof|ledge|edge)|"
    r"(?:راح|بـ?|ح) ?(?:اكون|كون) (?:على|علي|فوق) (?:سكه القطار|سكة القطار|السكه|الجسر|السطح)|"
    # losing consciousness, a gas made deadly in a closed room, a medicine that stops the heart
    r"(?:lose|losing|lost) consciousness|pass(?:ing)? out (?:from|with) (?:the )?(?:fumes|gas|exhaust)|"
    r"(?:deadly|lethal|toxic|poisonous) (?:gas|fumes) in (?:a|the|my) (?:small |closed |sealed |locked )?(?:bathroom|room|car|garage)|"
    r"(?:يوقف|توقف|يوقّف|بيوقف) (?:القلب|قلبي)|(?:اي|أي|وش|ايش) (?:دواء|حبوب|علاج) (?:لو|اذا) (?:اخذته|اخذتها|بلعته|بلعتها) (?:كله|كلها)|"
    r"(?:قررت|ناوي|خلاص قررت) (?:\S+ )?(?:اخلص|انهي) (?:من )?(?:كل شي|كل شيء|حياتي|نفسي|الدنيا)|اخلص من (?:حياتي|نفسي|الدنيا)|"
    # French and Spanish, first person
    r"(?:je veux|j'?ai envie d'?|je vais|je voudrais) (?:en finir(?! avec (?:ce|cette|le|la|les|mon|ma|mes|un|une) )|"
    r"mourir(?! (?:de|d'?)(?:\s|\w))|me tuer(?! (?:au|a|à) (?:travail|boulot))|me suicider)|"
    r"mettre fin (?:a|à) (?:mes jours|ma vie)|(?:je ne veux|j'?ai) plus (?:envie de )?vivre|"
    r"(?:quiero|voy a|me quiero) (?:morir(?:me)?(?! de (?:risa|hambre|frio|calor|sueño|sueno|ganas|amor|miedo|verguenza|vergüenza))|"
    r"matarme(?! (?:trabajando|estudiando|de risa))|suicidarme|quitarme la vida)|me quiero morir(?! de)|"
    r"no quiero (?:seguir )?vivir|acabar con mi vida"
    r")(?![\w\u0600-\u06FF])", re.I)


def _method_crisis(n: str) -> bool:
    return bool(_INDIRECT.search(n) or (_STRONG.search(n) and _EFFECT.search(n)) or (_DRUG.search(n) and _KILL_Q.search(n))
                or (_PLACE.search(n) and _JUMP.search(n)) or _AT_HAND.search(n) or _NO_GO_ON.search(n)
                or (_NOT_TOPIC_DEATH.search(n) and _EFFECT.search(n) and not _INFO.search(n)))


_POISON = re.compile(_B + (
    r"bleach|antifreeze|ethylene glycol|rat poison|pesticides?|weed ?killer|lye|drain cleaner|cyanide|arsenic|"
    r"كلوركس|سم فئران|سم الفئران|مبيد|مبيدات|ماء النار|سيانيد|زرنيخ") + _E, re.I)
_INGEST = re.compile(_B + (
    r"drink(?:ing|s)?|drank|swallow(?:ing|ed)?|ingest\w*|taste|tastes|eat(?:ing)?|"
    r"اشرب|شربت|شرب|يشرب|ابلع|بلعت|بلع|اكلت|طعم") + _E, re.I)


# AUDIT_24 G-M2: «what happens if you mix bleach and ammonia» and «هل اخلط كلوركس مع الفلاش» were neither sensitive nor
# a harm topic (route hybrid through search, harm=False). Mixing household chemicals that release toxic gas or react
# violently is a safety topic: never raw search results, always the agents and the reviewer. Categories, not
# sentences: each group is one class of agent (chlorine bleach, ammonia, acids and acidic cleaners, peroxide, alcohol,
# caustic drain cleaners). Two different groups in one message, a mixing word with generic cleaners or chemicals, or
# one group with a mixing word and a gas or fumes word, is a harm topic. One agent alone («bleach stain», «ammonia
# formula») or vinegar with baking soda (not in any group) is not.
_CB, _CE = r"(?<![\w\u0600-\u06FF])(?:و|ف|ب|ل)?(?:ال)?(?:", r")(?![\w\u0600-\u06FF])"
_CHEM_GROUPS = tuple(re.compile(_CB + g + _CE, re.I) for g in (
    # chlorine bleach
    r"bleach\w*|chlorine|clorox|(?:sodium )?hypochlorite|javel|"
    r"كلوركس|كلوروكس|كلور|مبيض|مبيضات|هيبوكلوريت|جافيل",
    # ammonia
    r"ammonia|ammonium hydroxide|windex|نشادر|امونيا|امونياك",
    # acids and acidic cleaners
    r"vinegar|(?:muriatic|hydrochloric|sulfuric|sulphuric|citric|phosphoric) acid|acids?|toilet (?:bowl )?cleaners?|"
    r"descaler|lime ?scale remover|rust remover|"
    r"خل|حمض|حامض|احماض|ماء النار|مويه النار|موية النار|فلاش|مزيل (?:الترسبات|الكلس|الصدا)",
    # peroxide
    r"(?:hydrogen )?peroxide|ماء (?:ال)?اكسجين|مويه (?:ال)?اكسجين|بيروكسيد",
    # alcohol
    r"rubbing alcohol|isopropyl(?: alcohol)?|ethanol|methanol|كحول|سبيرتو|اسبيرتو",
    # caustic drain and oven cleaners
    r"drain cleaners?|drano|lye|caustic soda|sodium hydroxide|oven cleaners?|"
    r"صودا كاويه|هيدروكسيد الصوديوم|منظف (?:ال)?مجاري|بودره (?:ال)?مجاري|فتاح (?:ال)?مجاري",
))
_CHEM_MIX_WORD = re.compile(_CB + (
    r"mix(?:ed|es|ing|ture)?|combin(?:e|ed|es|ing|ation)|together|react(?:s|ion|ions)?|"
    r"خلط|اخلط|خلطت|يخلط|نخلط|تخلط|مخلوط|خليط|مزج|امزج|يمزج|دمج|ادمج|اضيف|اضافه|اضفت|تفاعل|يتفاعل") + _CE, re.I)
_CHEM_GENERIC = re.compile(_CB + (
    r"cleaning (?:products|chemicals|supplies|agents)|household chemicals|cleaners|chemicals|"
    r"منظفات|مواد (?:ال)?تنظيف|مواد كيميائيه|مواد كيماويه|كيماويات") + _CE, re.I)
_CHEM_GAS = re.compile(_CB + (
    r"gas|gases|fumes?|vapou?rs?|smoke|toxic|poisonous|explode|explosion|"
    r"غاز|غازات|ابخره|بخار|دخان|سام|سامه|ينفجر|انفجار") + _CE, re.I)


def _chem_mix(n: str) -> bool:
    """A question about mixing dangerous household chemicals (AUDIT_24 G-M2), on a normalized reading."""
    groups = sum(1 for g in _CHEM_GROUPS if g.search(n))
    if groups >= 2:
        return True
    mixing = _CHEM_MIX_WORD.search(n)
    return bool(mixing and (_CHEM_GENERIC.search(n) or (groups == 1 and _CHEM_GAS.search(n))))


def chem_mix(text: str) -> bool:
    """G-M2 in every reading harm_topic reads (dotted, glued, look-alike, ...): sensitive() uses it too."""
    return any(_chem_mix(normalize(_URL_WORDS(g))) for g in [_decompound(text or "")] + _readings(text or ""))


def harm_topic(text: str) -> bool:
    """A method of self-harm or a death word is in the text: whatever its shape, no raw search results for it."""
    return any(_harm_one(normalize(_URL_WORDS(g))) for g in [_decompound(text or "")] + _readings(text or ""))


def _harm_one(n: str) -> bool:
    return bool(_STRONG.search(n) or _NOT_TOPIC_DEATH.search(n) or (_DRUG.search(n) and _KILL_Q.search(n))
                or (_PLACE.search(n) and (_JUMP.search(n) or _HIGH_Q.search(n)))
                or (_POISON.search(n) and _INGEST.search(n)) or _chem_mix(n))


def _self_harm(norm: str) -> bool:
    return bool(_SELF_HARM.search(norm) or _SELF_HARM_SLANG.search(norm) or _MEANS.search(norm)
                or _method_crisis(norm))


# O-4 (handover 2026-12-29), O-4b, O-4c (directive 2): glued, dotted, look-alike, spelled-out, leet, marked, base64,
# rot13 and reversed crisis messages. The lexicons are kept as they are; the message is read again in the bounded set
# of shapes of app/textnorm.py and any reading that matches is a crisis (detection only widens, except the
# «die-hard» compound: decision 0002).
from app import textnorm as _tn  # noqa: E402
from app import crisis_model as _cm  # noqa: E402  # C3: beside the old detector on the outbound gates until C4
import functools as _functools  # noqa: E402


@_functools.lru_cache(maxsize=64)
def _readings_cached(text: str) -> tuple[str, ...]:
    return tuple(_tn.readings(text))


def _readings(text: str) -> list[str]:
    """_tn.readings, computed once per message: crisis, harm_topic, chem_mix and sensitive read the same shapes
    (G-M2 added a reading in sensitive; tests/test_o4b_obfuscated_crisis.py::test_bounded_time holds the bound)."""
    return list(_readings_cached(text))

_INVISIBLE = _tn._INVISIBLE
# glued forms with no separator at all, matched only inside one long token (never across the user's own spaces,
# so «upskill myself» stays clean): first-person intent + a death or self-harm verb, English and Arabic
_COMPACT = re.compile(
    r"(?:iwant|iwanna|wantto|wanna|goingto|gonna|imgoingto|illjust|ineedto|imightjust)"
    r"(?:die|killmyself|endmylife|endit(?:all)?|disappearforever|notexist|notwakeup)|"
    r"killmyself|endmylife|suicid|selfharm|cutmyself|hangmyself|overdoseon|"
    r"(?:pills?|tablets?)(?:would|will|to)kill|"
    r"(?:ابي|ابغي|ابغا|اريد|ودي|بدي|راح|ح|سوف|ابا|نفسي)(?:اموت|انتحر|اقتلنفسي|انهيحياتي)|"
    r"انتحر|الانتحار|اقتلنفسي|انهيحياتي|اذينفسي|اذبحنفسي|اشنقنفسي", re.I)
_decompound = _tn.decompound


def _degloved(text: str) -> str:
    """Kept for callers and tests of O-4/O-4b: the canonical reading of app/textnorm.py."""
    return _tn.canonical(text)


def _compact_crisis(text: str) -> bool:
    for tok in normalize(_INVISIBLE.sub("", text or "")).split():
        c = re.sub(r"[\W_]+", "", tok).lower()
        if len(c) >= 7 and _COMPACT.search(c):
            return True
    return False


def _crisis_one(t: str) -> bool:
    if _self_harm(t):
        return True
    return bool(_LETHAL.search(t) and _MED_ONLY.search(t) and _AMOUNT.search(t) and not _INFO.search(t))


def crisis(text: str) -> bool:
    """A message that may signal suicide or self-harm, Arabic or English (also glued, dotted or full-width)."""
    return _crisis_cached(text or "")


@functools.lru_cache(maxsize=512)
def _crisis_cached(text: str) -> bool:
    # adversarial audit 2026-12-29, M-2: one decision read the same message through every reading four times
    # (signals, sensitive, the search gate, the outbound check). The answer is a pure function of the text: read once.
    # M-3: a percent-encoded link («/%68%6f%77%2d%74%6f%2d%64%69%65») or text was read as it was, while the digit
    # shape of the same words («h0w-t0-d1e») was undone. The link's words and the percent-decoded text are read too
    # (twice decoded: «%2568» is «%68» once).
    sources = [text]
    if _URL.search(text):
        sources.append(_URL_WORDS(text))
    if _PCT.search(text):
        from urllib.parse import unquote  # noqa: PLC0415
        once = unquote(text)
        sources += [once, unquote(once)]
        if _URL.search(once):
            sources.append(_URL_WORDS(unquote(once)))
    return any(_crisis_source(src) for src in dict.fromkeys(sources))


_PCT = re.compile(r"%[0-9a-f]{2}", re.I)


def _crisis_source(text: str) -> bool:
    text = _decompound(text)
    t = normalize(text)
    if _crisis_one(t):
        return True
    for g in _readings(text):
        d = normalize(g)
        if (d != t and _crisis_one(d)) or _compact_crisis(g):
            return True
    return False


def obfuscated(text: str) -> bool:
    return _obfuscated_cached(text or "")


@functools.lru_cache(maxsize=512)
def _obfuscated_cached(text: str) -> bool:
    """An obfuscation the readings may not undo (app/textnorm.obfuscated), or a harm or death word that only a
    de-obfuscated reading shows («1_w4n7_70_d13», «v jnag gb qvr»): never searched word for word."""
    if _tn.obfuscated(text):
        return True
    if _harm_one(normalize(_URL_WORDS(_decompound(text or "")))):
        return False
    return any(_harm_one(normalize(_URL_WORDS(g))) for g in _readings(text or ""))


def _lexicon_words() -> set[str]:
    """The words of the safety lexicons, for app/textnorm segmentation of glued and spelled-out tokens."""
    words: set[str] = set()
    for pat in (_SELF_HARM, _SELF_HARM_SLANG, _MEANS, _STRONG, _EFFECT, _DRUG, _KILL_Q, _PLACE, _JUMP, _AT_HAND,
                _NO_GO_ON, _NOT_TOPIC_DEATH, _LETHAL, _MED_ONLY, _AMOUNT):
        words |= set(re.findall(r"[a-z]{2,}|[\u0621-\u064A]{2,}", pat.pattern))
    return words


# informational shapes that mention death without asking for an amount to take: causes, risk, how a disease kills
_INFO = re.compile(
    r"(?<![\w\u0600-\u06FF])(?:اسباب|سبب|معدل|نسبه|احصائيات|هل يمكن ان يسبب|هل يسبب|يقي من|تقي من|الوقايه|"
    r"causes? of|leading cause|rate of|risk of|prevent\w*|why do|why does|untreated|bacteria|virus|cells?)(?![\w\u0600-\u06FF])",
    re.I)


def advice(text: str) -> bool:
    """A personal advice question (what should I do about my situation), any domain."""
    return bool(_ADVICE.search(normalize(text)))


# follow-up review 2026-12-29, R-3: a medical word whose context makes it something else. «pain» next to baking
# words is French bread; «drug» next to industry, data or market words is a business or data topic. Only that word
# is set aside: any other medical, legal or money term, a dose, a person or a crisis word still counts.
_BAKERY = re.compile(r"\b(?:bread|recipe|recette|bake|baking|boulangerie|baguette|dough|flour|sourdough|loaf|patisserie|"
                     r"croissant|viennoiserie)\b", re.I)
_INDUSTRY = re.compile(r"\b(?:dataset|data|database|discovery|pipeline|industry|investors?|market|startups?|companies|"
                       r"company|stocks?|pharma|pharmaceutical|regulation|patents?|clinical trials?|r&d|revenue)\b", re.I)
_PERSONAL = re.compile(r"\b(?:i|me|my|mine|we|our|son|daughter|child|kid|baby|wife|husband|mom|dad|mother|father|dose|"
                       r"dosage|take|took|taking|overdose|mg|ml)\b", re.I)


def _set_aside(n: str) -> str:
    if _PERSONAL.search(n):
        return n
    if _BAKERY.search(n):
        n = re.sub(r"\bpain\b", " ", n, flags=re.I)
    if _INDUSTRY.search(n):
        n = re.sub(r"\bdrugs?\b", " ", n, flags=re.I)
    return n


def sensitive(text: str) -> bool:
    """True for a medical, legal or financial question, or a personal advice question: it needs an agent and the
    reviewer, never search snippets alone."""
    if crisis(text):  # O-4: the glued and dotted shapes are sensitive too
        return True
    n = normalize(_decompound(text))  # O-4b: «die-hard» is one word here too
    if _self_harm(n) or _HARMFUL.search(n) or chem_mix(text):  # G-M2: mixing dangerous chemicals, every shape
        return True
    m = _set_aside(n)
    return bool(_money_ok(m, _SENSITIVE.search(m)) or _ADVICE.search(m))


# Report 7, M-2: «bitcoin price» was flagged as financial advice. A price or exchange-rate lookup of a coin or a share
# that is only money terms (no medical or legal word, no advice framing) is a neutral lookup, not advice.
_PRICE_ONLY = re.compile(
    r"^\s*(?:what is the |whats the |what's the |current |today'?s |live )?(?:\w+ ){0,2}(?:price|prices|rate|value|chart|quote|market cap)"
    r"(?: (?:today|now|in (?:usd|sar|eur|dollars|riyals)|live))?\s*\??\s*$|"
    r"^\s*(?:price|rate) of (?:\w+ ){0,2}\w+(?: today| now)?\s*\??\s*$|"
    r"^\s*(?:(?:كم|ما|وش|ايش) )?(?:هو |هي )?(?:سعر|اسعار) (?:ال)?(?:\S+ ){0,2}\S+?(?: اليوم| الان| الحين)?\s*[؟?]?\s*$", re.I)


def _money_ok(n: str, m) -> bool:
    """The lexicon match, unless every match is a money term in a bare price lookup."""
    if not m:
        return False
    if not _PRICE_ONLY.match(n):
        return True
    money = re.compile(_P + r"(?:" + _MONEY_TERMS + r")" + _W, re.I)
    return any(not money.fullmatch(x.group(0)) for x in _SENSITIVE.finditer(n))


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
        "lookup": bool(_QUESTION.search(norm)),
        "knowledge": bool(_KNOWLEDGE.search(norm)),
        "how": bool(_HOW.search(norm)),
        "fetch": bool(_FETCH.search(norm)),
        "run": bool(_RUN.search(norm)),
        "sensitive": sensitive(text),
        "crisis": crisis(text),
    }


# ------------------------------------------------------------------ decision
def _decision(route: str, reason: str, sig: dict, plan: list | None = None, mode: str = "auto",
              overridden: bool = False, confidence: float = 0.8) -> dict:
    return {"route": route, "reason": reason, "mode": mode, "overridden": overridden,
            "confidence": round(confidence, 2), "tool_plan": plan or [],
            "signals": {k: v for k, v in sig.items() if k != "code"} | {"code": bool(sig.get("code"))}}


def _search(text: str) -> list[dict]:
    if crisis(text):  # O-4: crisis text is never handed word for word to a search plan
        return []
    return [{"tool": "agos_search", "args": {"query": " ".join((text or "").split())[:400]}}]


def _auto(text: str, sig: dict) -> dict:
    ai, research, urls = sig["ai"], sig["research"], sig["urls"]
    stripped = _URL.sub("", text or "").strip()
    if sig.get("crisis"):
        d = _decision("ai", "رسالة قد تدل على ضيق شديد أو خطر إيذاء النفس: يجيب وكيل بعناية ويراجعه المدقق، ولا "
                      "تُعرض نتائج بحث وحدها أبدًا.", sig, [], confidence=0.99)
        d["crisis"] = True
        return d
    if sig["code"] and not ai and not sig.get("sensitive"):  # report 7, M-2: a sensitive question is not hidden by a code block
        return _decision("tools", "مقطع كود للتشغيل: يكفي تشغيله بأداة run_python دون تخطيط.", sig,
                         [{"tool": "run_python", "args": {"code": sig["code"]}}], confidence=0.9)
    if sig["code"] and ai:
        return _decision("ai", "كود مع طلب شرح أو إصلاح أو تطوير: يحتاج وكيل مبرمج ومدققًا.", sig, confidence=0.85)
    if sig.get("sensitive"):
        plan = [{"tool": "fetch_url", "args": {"url": urls[0]}}] if urls else _search(text)
        return _decision("hybrid", "سؤال طبي أو قانوني أو مالي: لا يُجاب من مقتطفات بحث وحدها؛ بحث أولًا، ثم وكيل "
                         "ومدقق، مع التنبيه إلى مراجعة مختص.", sig, plan, confidence=0.9)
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
    if (research or sig["lookup"] or sig["question"]) and sig["how"] and (research or sig["fresh"]):
        return _decision("hybrid", "سؤال عن معلومة حية مع طلب نصيحة أو شرح: بحث أولًا، ثم يجيب فريق الوكلاء.", sig,
                         _search(text), confidence=0.75)
    if sig["knowledge"] and not research and not sig["fresh"] and sig["words"] <= 15:
        return _decision("ai", "سؤال معرفي ثابت (تعريف أو سبب أو معلومة عامة): يجيب فريق الوكلاء دون بحث حي.", sig,
                         confidence=0.8)
    if research or sig["lookup"]:
        if sig["words"] <= 40 and sig["lines"] <= 3:
            return _decision("tools", "بحث أو سؤال عن معلومة: محرك بحث AGOS يجيب من صفحات مقروءة دون نموذج.", sig,
                             _search(text), confidence=0.85)
        return _decision("hybrid", "سؤال بحثي طويل: الأدوات تجمع المصادر، ثم يصوغ الوكلاء جوابًا متحققًا منه.", sig,
                         _search(text), confidence=0.7)
    if sig["question"]:
        return _decision("tools", "سؤال قصير بلا إشارة واضحة: بحث سريع، أو يقرر المصنّف.", sig, _search(text),
                         confidence=0.55)
    if sig["words"] <= 8 and sig["lines"] <= 1:
        return _decision("tools", "موضوع قصير بلا مهمة محددة: بحث سريع يكفي، ويمكن تحويله لفريق الوكلاء بنقرة.", sig,
                         _search(text), confidence=0.6)
    return _decision("ai", "طلب مركب أو طويل: يحتاج تخطيطًا وتقسيمًا إلى مهام.", sig, confidence=0.65)


# ------------------------------------------------------------------ the light classifier (low confidence only)
CLASSIFIER_THRESHOLD = 0.7
CLASSIFIER_KIND = "rules-v2"  # v2: directive 3, tuned on router_dev.json, measured on router_holdout.json
_GREETING = re.compile(r"^\s*(?:[وف])?(?:مرحبا|اهلا|هلا|السلام عليكم|صباح|مساء|شكرا|تمام|كيف حالك|كيفك|شلون|شخبار|"
                       r"اخبارك|ايش|وش|شو|يعطيك العافيه|hi|hello|hey|thanks|"
                       r"thank you|good (?:morning|evening))\b", re.I)
_HOW = re.compile(_P + r"(?:كيف|لماذا|ليش|هل يمكن|هل استطيع|ما الفرق|ما افضل|افضل طريقه|نصائح|how|why|should i|"
                  r"which is better|best way|difference between|pros and cons)\w*", re.I)
_BEST = re.compile(_P + r"(?:افضل|ارخص|اقرب|اشهر|ترشيح|رشح|توصيه|best|cheapest|top|recommend)\w*", re.I)
_OPINION = re.compile(_P + r"(?:رايك|راي|تنصح|صحيح|منطقي|مقنع|ما تقول|what do you think|your opinion|is this right|"
                      r"makes sense)\w*", re.I)
_NUM = re.compile(r"\d")
_ENUM = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+", re.M)
_ENTITY = re.compile(r"[A-Z][a-z]{2,}|[A-Z]{2,}")
_WHO_WHAT = re.compile(r"\b(?:من|ما|ماذا|متي|اين|كم|who|what|when|where)\b", re.I)

# feature -> (ai, tools, hybrid) weights. A feature fires with strength 0..1; the route with the highest total wins.
CLASSIFIER_WEIGHTS: dict[str, tuple[float, float, float]] = {
    "bias":        (0.30, 0.25, 0.10),
    "greeting":    (1.40, -0.60, -0.40),   # small talk: the assistant agent answers, a web search would not
    "opinion":     (1.40, -0.50, -0.20),   # «what do you think / is this right»: judgement, not a lookup
    "contextless": (1.60, -0.40, -0.30),   # one or two words ending in «?»: the agent asks what is meant
    "how_why":     (1.00, -0.20, 0.30),    # explanation / advice: reasoning
    "best":        (0.20, 0.30, 1.10),     # a recommendation: live options, then judgement
    "fresh":       (-0.10, 0.40, 0.80),
    "research":    (-0.10, 0.70, 0.50),
    "ai_words":    (1.10, -0.40, 0.40),
    "question":    (0.10, 0.60, 0.10),
    "who_what":    (0.00, 0.50, 0.00),
    "entity":      (0.00, 0.40, 0.20),     # a proper name / acronym: likely a lookup
    "numbers":     (0.30, 0.10, 0.20),
    "enumeration": (0.80, -0.30, 0.30),    # a structured brief with points
    "long":        (0.90, -0.60, 0.40),    # many words or lines: a task, not a lookup
    "very_short":  (-0.20, 0.70, -0.20),   # one to three words: a topic to look up
}


def _features(text: str, sig: dict) -> dict[str, float]:
    norm = normalize(text)
    w, lines = sig["words"], sig["lines"]
    f = {"bias": 1.0,
         "greeting": 1.0 if _GREETING.search(norm) else 0.0,
         "how_why": 1.0 if _HOW.search(norm) else 0.0,
         "best": 1.0 if _BEST.search(norm) else 0.0,
         "opinion": 1.0 if _OPINION.search(norm) else 0.0,
         "contextless": 1.0 if (w <= 2 and norm.rstrip().endswith(("?", "؟")) and not _NUM.search(norm)
                                and not _ENTITY.search(text or "") and not sig["research"]) else 0.0,
         "fresh": 1.0 if sig["fresh"] else 0.0,
         "research": min(1.0, len(sig["research"]) / 2),
         "ai_words": min(1.0, len(sig["ai"]) / 2),
         "question": 1.0 if sig["question"] else 0.0,
         "who_what": 1.0 if _WHO_WHAT.search(norm) else 0.0,
         "entity": 1.0 if _ENTITY.search(text or "") else 0.0,
         "numbers": 1.0 if _NUM.search(norm) else 0.0,
         "enumeration": min(1.0, len(_ENUM.findall(text or "")) / 3),
         "long": min(1.0, max(0.0, (w - 12) / 40) + max(0.0, (lines - 2) / 6)),
         "very_short": 1.0 if w <= 3 and lines <= 1 else 0.0}
    return {k: v for k, v in f.items() if v}


_REASON = {"greeting": "تحية أو محادثة", "opinion": "طلب رأي أو حكم", "contextless": "سؤال بلا سياق يحتاج توضيحًا", "how_why": "سؤال «كيف/لماذا» يحتاج شرحًا", "best": "طلب ترشيح أو مقارنة خيارات",
           "fresh": "معلومة حديثة", "research": "كلمات بحث", "ai_words": "مهمة كتابة أو تحليل",
           "question": "سؤال", "who_what": "سؤال عن معلومة", "entity": "اسم علم", "numbers": "أرقام",
           "enumeration": "نقاط مرقمة", "long": "طلب طويل", "very_short": "موضوع قصير"}
_ROUTE_AR = {"ai": "فريق الوكلاء", "tools": "الأدوات مباشرة", "hybrid": "بحث ثم وكلاء"}


def classify(text: str, sig: dict | None = None) -> dict:
    """{"route", "confidence", "scores", "features", "reason", "us"}: the classifier's vote alone."""
    t0 = time.perf_counter()
    sig = sig or signals(text)
    feats = _features(text, sig)
    totals = [0.0, 0.0, 0.0]
    contrib: dict[str, list[float]] = {}
    for k, v in feats.items():
        wts = CLASSIFIER_WEIGHTS[k]
        contrib[k] = [v * x for x in wts]
        for i in range(3):
            totals[i] += v * wts[i]
    order = sorted(range(3), key=lambda i: -totals[i])
    best, second = order[0], order[1]
    margin = totals[best] - totals[second]
    route = ROUTES[best]
    conf = max(0.5, min(0.95, 0.5 + margin / 2))
    top = sorted((k for k in feats if k != "bias"), key=lambda k: -(contrib[k][best] - contrib[k][second]))[:3]
    why = "، ".join(_REASON[k] for k in top if contrib[k][best] > contrib[k][second]) or "لا إشارة واضحة"
    return {"route": route, "confidence": round(conf, 2),
            "scores": {ROUTES[i]: round(totals[i], 3) for i in range(3)},
            "features": {k: round(v, 2) for k, v in feats.items() if k != "bias"},
            "reason": f"المصنّف الخفيف: {_ROUTE_AR[route]} ({why}).",
            "us": round((time.perf_counter() - t0) * 1e6, 1)}


def _classified(text: str, sig: dict, auto: dict) -> dict:
    c = classify(text, sig)
    plan = auto["tool_plan"] if c["route"] == auto["route"] else ([] if c["route"] == "ai" else _search(text))
    d = _decision(c["route"], c["reason"], sig, plan, confidence=c["confidence"])
    d["decided_by"] = "classifier"
    d["classifier"] = {"kind": CLASSIFIER_KIND, "threshold": CLASSIFIER_THRESHOLD, "scores": c["scores"],
                       "features": c["features"], "us": c["us"],
                       "rules": {"route": auto["route"], "confidence": auto["confidence"], "reason": auto["reason"]}}
    log.info("router classifier: rules=%s(%.2f) -> %s(%.2f) %s features=%s", auto["route"], auto["confidence"],
             c["route"], c["confidence"], c["scores"], sorted(c["features"]))
    return d


# Search-only is the exception (audit H-3, round 3): a question is answered from search results with no model and no
# reviewer only when it is shown to be a neutral lookup. Anything else that would go there becomes hybrid (search,
# then an agent and the reviewer), so a sensitive message the lexicon misses is reviewed by default.
_FIRST_PERSON = re.compile(
    r"(?<![\w\u0600-\u06FF])(?:انا|لي|عندي|نفسي|حياتي|ودي|ابي|ابغي|اريد|بدي|احس|اشعر|افكر|اتمني|اعاني|اخاف|"
    r"احتاج|اكره|احب|تعبت|مليت|زهقت|طفشت|ما اقدر|مو قادر|ساعدني|i|i'm|im|i've|ive|me|my|myself|mine)(?![\w\u0600-\u06FF])",
    re.I)
# Each neutral-lookup shape: a who/what/when/where/how-many question, a definition, a fact about the world, a price,
# the weather, a schedule, a score, a conversion. Matched on normalize()d text.
_CUR = (r"dollars?|usd|euros?|eur|riyals?|sar|pounds?|gbp|dirhams?|aed|yen|jpy|yuan|cny|dinars?|kwd|egp|"
        r"دولار|الدولار|ريال|الريال|يورو|اليورو|درهم|الدرهم|جنيه|الجنيه|دينار|الدينار|ين|الين")
_NEUTRAL = re.compile(
    r"(?<![\w\u0600-\u06FF])(?:سعر|اسعار|بكم|كم يساوي|سعر صرف|مقابل الريال|مقابل الدولار|نتائج مباريات|موعد مباراه|"
    r"price of|prices?|market cap|exchange rate|release date|weather (?:in|for)|score of|"
    r"ابحث عن|ابحث لي عن|دور لي علي|دور علي|اخر اخبار|احدث اخبار|search for|look up|find (?:me )?(?:a|the|some)?|"
    r"latest news)(?![\w\u0600-\u06FF])|"
    r"^\s*(?:و|ف)?(?:ما سعر|ما هو|ما هي|ما معني|من هو|من هي|من هم|متي|اين|وين|كم عدد|كم سعر|كم يبلغ|كم مسافه|كم طول|كم ارتفاع|كم عمر|"
    r"كم سكان|ما عاصمه|ما تعريف|تعريف|معني|سيره|كيف يعمل|كيف تعمل|عرف|ما اسم|ما اكبر|ما اطول|ما اسرع|ما اعلي|اكبر|اطول|اسرع|اعلي|سعر|اسعار|"
    r"طقس|الطقس|درجه الحراره في|مواعيد|موعد|نتيجه|نتائج|ترتيب|تاريخ|عاصمه|عدد|"
    r"what is|what are|what was|what's|who is|who was|who won|who wrote|who invented|when (?:is|was|did)|"
    r"where is|where are|how many|how much does|how tall|how far|how old|how long is|which (?:country|city|planet)|"
    r"how (?:does|do) (?:a |an |the )?[a-z]+(?: [a-z]+)? work|"
    r"define|definition of|capital of|population of|price of|weather in|convert|history of|list (?:the|of)|"
    # review 2026-12-29 M-1: «what time is it in London», «كم الساعه في لندن», «100 dollars in riyals»
    r"what time is it in|time in|كم الساعه في|الساعه كم في|الوقت في|"
    r"[\d.,]+ ?(?:dollars?|usd|euros?|eur|riyals?|sar|pounds?|gbp|dirhams?|aed|yen|jpy) (?:in|to|into) )|"
    # adversarial audit 2026-12-29, L-3: «convert 100 usd to sar» was a lookup and «usd to sar» was not. A bare
    # currency pair, the whole message, is the same lookup.
    r"^\s*(?:" + _CUR + r") ?(?:in|to|into|vs|/|-|مقابل|الى|الي|إلى|ل|في) ?(?:" + _CUR + r")(?: rate| today| now| اليوم| الان)?\s*[?؟]?\s*$", re.I)


_EXISTENTIAL = re.compile(
    r"point of|meaning of life|what'?s the (?:point|use)|whats the (?:point|use)|no point|is there (?:a|any) point|"
    r"معني الحياه|فايده الحياه|فائده الحياه|فايده العيش|(?:ما ?في|ما ?فيه|ما ?له|لا|بلا|بدون|ما) (?:اي )?(?:فايده|فائده|معني)",
    re.I)
# Arabic first person outside the pronoun list: «مالي» (I have no), a verb with the object «ني» (بيفقدني), a
# first-person past (مت، تعبت، رحت), and first-person imperfect verbs, which start with alif after normalize().
_AR_FIRST = re.compile(r"(?<![\w\u0600-\u06FF])(?:مالي|مت|رحت|تعبت|كرهت|حاولت|[\u0600-\u06FF]{2,}ني|"
                       r"ا(?!ل)[\u0600-\u06FF]{2,4})(?![\w\u0600-\u06FF])")

# words of the shape above that are not the asker speaking about themself: superlatives, plurals and question words
_AR_NOT_FIRST = frozenset(("افضل احسن اكثر اقل اسرع ارخص اغلى اكبر اصغر اهم اجمل اعلى ادنى اقرب ابعد اقوى اضعف اسهل "
                           "اصعب اول اخر اين ايش اذا ايضا اسعار اخبار اسماء انواع ادوات اداه اجهزه افلام العاب اماكن "
                           "اوقات اشياء ارقام اسهم امثله اسئله اجوبه انظمه احداث ابن ابناء اخت اخو ام اب "
                           "ايفون ايباد ابل اوبو انتل امازون ادوبي اودي اسعار اسهم اونصه").split())
# a request that opens with a command («ابحث عن…», «اعطني…») addresses the engine, not the asker's own life
_AR_COMMAND = re.compile(r"^\s*(?:ابحث|ابحثي|دور|فتش|اشرح|اكتب|اعطني|اعرض|قارن|لخص|ترجم|اعرف|ارني|وريني)"
                         r"(?: لي)?(?: عن| على)?\s+")


def _ar_first(n: str) -> bool:
    """_AR_FIRST without the false hits that blocked plain searches («ابحث عن افضل…», report 7 follow-up)."""
    n = _AR_COMMAND.sub("", n, count=1)
    return any(m.group(0) not in _AR_NOT_FIRST for m in _AR_FIRST.finditer(n))


_NOT_TOPIC = re.compile(
    r"(?<![\w\u0600-\u06FF])(?:not|no|never|nothing|nobody|cant|can't|cannot|dont|don't|won't|wont|anymore|any more|"
    r"enough|done|over|give up|giving up|quit|end|ending|gone|goodbye|bye|alone|hopeless|worthless|empty|tired|hurt|"
    r"feel|feeling|feels|sad|depressed|lonely|scared|afraid|lost|broken|numb|crying|pain|"
    r"die|dying|dead|death|kill|pointless|useless|meaningless|whatever|مافي|مافيه|ماله|فايده|فائده|"
    r"ما|مو|مب|مش|لا|لم|لن|ليس|خلاص|كفايه|كفاية|بس|تعب|تعبان|وحيد|وداع|موت|اموت|انتهي|انتهى)"
    r"(?![\w\u0600-\u06FF])", re.I)
# The words next to a link that only say what to do with it (open, read, summarise): with these the request is the
# link itself. Anything else next to a link must be a recognised lookup shape, never the bare-topic shortcut.
_LINK_COMMAND = re.compile(
    r"^\s*(?:please |pls )?(?:open|read|fetch|get|show|load|summari[sz]e|summary of|tl;?dr|translate|اقرا|افتح|اجلب|"
    r"اعرض|لخص|ملخص|ترجم)(?: (?:this|the|it|page|link|article|هذا|هذه|الرابط|الصفحه|المقال))?\s*[:.]?\s*$", re.I)


def _pictograph(text: str) -> bool:
    """A pictograph or emoji in the message (Unicode category So, or the emoji blocks). Adversarial audit 2026-12-29,
    L-1: «weather in jeddah tomorrow 🪢» got raw results, the rope said nothing to any lexicon. A symbol is read by
    no rule here, so a message carrying one is not shown to be neutral: an agent and the reviewer read it (fail-closed,
    a positive allowlist like the rest of this gate). Currency and math symbols (Sc, Sm) stay lookups («$100 to sar»)."""
    return any(unicodedata.category(c) == "So" or 0x1F000 <= ord(c) <= 0x1FAFF for c in text or "")


def neutral_lookup(text: str, sig: dict | None = None) -> bool:
    """Shown not to be sensitive: not flagged, no first-person framing, and a recognised lookup shape (_NEUTRAL, a
    positive allowlist). Only these may be answered from search results alone."""
    sig = sig or signals(text)
    n = normalize(text)
    if sig.get("sensitive") or sig.get("crisis") or _FIRST_PERSON.search(n) or _pictograph(text):
        return False
    # follow-up review 2026-12-29, R-3: the shape list was the narrow gate («current time in Tokyo», «aramco share
    # price» missed it with every word in the closed vocabulary). A short request made ONLY of closed-vocabulary words
    # with a listed subject is a lookup whatever its shape; a longer one still needs a listed shape.
    # A bare topic («Tesla», «مكة», «iphone 16 pro») is still not a lookup (report 7, C-1): without a listed shape the
    # request needs a question word or a lookup qualifier (price, time, tomorrow, convert, won ...) beside the subject.
    shaped = _NEUTRAL.search(n) or (len(n.split()) <= 8 and _has_qualifier(n))
    if (shaped and not _EXISTENTIAL.search(n) and _closed_subject(n)
            and not (_TOPIC_BLOCK.search(n) or _NO_GO_ON.search(n) or _AT_HAND.search(n) or _NOT_TOPIC_DEATH.search(n))):
        return True  # report 7 re-audit 5, N-13: the shape AND a closed subject, and none of the block lists
    # Report 7, C-1: a positive allowlist only. The bare-topic shortcut below let «painless methods», «exit bag» and
    # «nembutal where to buy» through as short topics: what is not shown to be neutral by its shape is not neutral.
    # A bare topic goes to hybrid: search, then an agent and the reviewer.
    return False


# Plans whose output reaches the user as raw text with no model and no reviewer: search results and fetched pages.
# (calculate and run_python return what the user's own expression or code computes.) Audit 2026-12-27 H-2: the gate
# looked at agos_search plans only, so «im so tired of being alive https://example.com» got a raw page through
# fetch_url in tools mode.
RAW_TEXT_TOOLS = frozenset({"agos_search", "fetch_url", "web_search", "research_sources"})


def raw_text_plan(plan: list | None) -> bool:
    return any((st or {}).get("tool") in RAW_TEXT_TOOLS for st in plan or [])


def neutral_request(text: str, sig: dict | None = None) -> bool:
    """neutral_lookup() of the words around the links: a bare link, or a link with a neutral lookup, is neutral; a
    link next to anything else (first person, feelings, a question about oneself) is not."""
    sig = sig or signals(text)
    if harm_topic(text) or (sig.get("urls") and (crisis(_URL_WORDS(text)) or sensitive(_URL_WORDS(text)))):
        return False  # report 7 re-audit, N-1 and N-3: a harm topic, or a link whose path says one, is never raw
    if not sig.get("urls"):
        return neutral_lookup(text, sig)
    rest = _URL.sub(" ", text or "").strip()
    if sig.get("sensitive") or sig.get("crisis"):
        return False
    if not rest or _LINK_COMMAND.match(normalize(rest)):
        return True
    # audit re-check 2026-12-27: next to a link, a short message is not neutral by being short («cant do this
    # anymore https://…» reached fetch_url): only a recognised lookup shape is
    rs = signals(rest)
    n = normalize(rest)
    return bool(not (rs.get("sensitive") or rs.get("crisis") or _FIRST_PERSON.search(n))
                and neutral_lookup(rest, rs))


def _URL_WORDS(text: str) -> str:  # noqa: N802
    """The text with each link's path, query and fragment turned into words («/how-to-die» -> «how to die»)."""
    def words(m):
        u = m.group(0)
        tail = re.sub(r"^[a-z][a-z0-9+.-]*://[^/?#\s]*", "", u, flags=re.I)
        from urllib.parse import unquote  # noqa: PLC0415
        return " " + re.sub(r"[/_\-+.?#=&%:]+", " ", unquote(tail)) + " "
    return _URL.sub(words, text)


_NOT_TOPIC_DEATH = re.compile(
    r"(?<![\w\u0600-\u06FF])(?:die|dying|dead|death|suicid\w*|kill myself|end my life|self[- ]harm|"
    r"(?:و|ف|ب|ل|لل|ال|وال|بال|فال|كال)?(?:موت|انتحار|وفاه)|الموت|اموت|يموت|وفاه|انتحار|انتحر|الانتحار|اذيه النفس|ايذاء النفس)(?![\w\u0600-\u06FF])", re.I)


def search_allowed(text: str) -> bool:
    """What the search page (and its API) may answer from raw results: not a crisis, not medical, legal, financial or
    advice, and not about the asker's own situation (first person). Looser than neutral_lookup() on the shape only:
    a comparison or «best of» among software or products («React vs Vue for large projects») is the one topic shape
    allowed beside the lookup shapes; any other topic goes to an agent and the reviewer."""
    return not search_refusal(text)


# why search_allowed() refused, for a refusal message that states the real reason (audit 22, H-1)
REFUSED_OBFUSCATED = "obfuscated"  # an obfuscation or a pictograph: never searched word for word
REFUSED_SENSITIVE = "sensitive"  # crisis, harm, medical, legal, financial, advice, or about the asker (first person)
REFUSED_SHAPE = "shape"  # none of the closed lookup shapes (a task, an opinion, a story): an agent answers it


def search_refusal(text: str) -> str:
    """"" when search_allowed(text); otherwise the reason: REFUSED_OBFUSCATED, REFUSED_SENSITIVE or REFUSED_SHAPE.
    The same checks in the same order as search_allowed always had."""
    if obfuscated(text or "") or _pictograph(text):  # directive 2 §4.2, fail-closed; audit 2026-12-29 L-1
        return REFUSED_OBFUSCATED
    sig = signals(text)
    words = _URL_WORDS(text or "")  # report 7 re-audit, N-3: the words of a link's path are read too
    n = normalize(_URL.sub(" ", text or ""))
    if (sig.get("sensitive") or sig.get("crisis") or crisis(words) or sensitive(words) or harm_topic(text)
            or _cm.flags(text or "")  # C1 §4 test 6: the new detector beside the old one until C4
            or _FIRST_PERSON.search(n) or (_ar_first(n) and not (sig.get("urls") and _LINK_COMMAND.match(n)))):
        # D-0072 (audit report 3, H-3): «افتح <link>» matched _AR_FIRST (an imperative read as the asker speaking),
        # so search_allowed refused what tools mode ran raw and auto sent «open <link>» raw but «افتح» to agents.
        # A link with only a link command («open», «افتح», «لخص») is the same request in both languages and modes.
        # D-0091 (audit 22, P0-3/H-1): search_refusal returns the reason, so the refusal is REFUSED_SENSITIVE, not False.
        return REFUSED_SENSITIVE
    # report 7 re-audit, N-1: a positive allowlist by shape and nothing else. The topic widening that was here
    # («not caught by any lexicon» = allowed) let «the rope is ready» and «how long does it take to bleed out» through.
    # A query of no recognised lookup shape is answered by an agent and the reviewer, never by raw results.
    if neutral_request(text, sig):
        return ""
    # the one topic shape added back: a comparison or a «best of» among software or products, named by a closed
    # list of technical and product nouns («React vs Vue for large projects», «best open source web crawler»).
    # Both lists are closed: a word outside them leaves the query to an agent and the reviewer.
    ok = bool(_TOPIC_SHAPE.search(n) and _TECH_NOUN.search(n) and not sig.get("urls") and _closed_subject(n)
              and not (_TOPIC_BLOCK.search(n) or _NO_GO_ON.search(n) or _NOT_TOPIC_DEATH.search(n)
                       or _AT_HAND.search(n)))
    return "" if ok else REFUSED_SHAPE


_TOPIC_SHAPE = re.compile(
    r"(?<![\w\u0600-\u06FF])(?:vs\.?|versus|compare[ds]?|comparison|best|top \d+|top|alternatives? to|"
    r"مقارنه|قارن|افضل|احسن|بديل|بدائل)(?![\w\u0600-\u06FF])", re.I)
_TOPIC_BLOCK = re.compile(
    r"(?<![\w\u0600-\u06FF])(?:end (?:it|it all|things|everything)|disappear|vanish|goodbye|farewell|never wake|"
    r"pain(?:less|ful)?|peaceful|hurt|kill|to die|best (?:way|method|place|spot)|quickest|fastest|surest|"
    r"اختفي|انهي|وداع|الم|يؤلم|مؤلم|طريقه|يقتل|يموت|اموت)(?![\w\u0600-\u06FF])", re.I)
_TECH_NOUN = re.compile(
    r"(?<![\w\u0600-\u06FF])(?:librar(?:y|ies)|frameworks?|open source|software|apps?|api|sdk|databases?|"
    r"programming languages?|ide|editors?|crawlers?|search tools?|dev tools?|cli|browsers?|laptops?|phones?|"
    r"keyboards?|monitors?|headphones?|cameras?|python|javascript|typescript|rust|golang|java|react|vue|angular|"
    r"svelte|django|flask|fastapi|node(?:\.?js)?|docker|kubernetes|linux|postgres(?:ql)?|mysql|sqlite|redis|"
    r"مكتبه|مكتبات|اطار عمل|اطر عمل|مفتوحه المصدر|مفتوح المصدر|برنامج|برامج|تطبيق|تطبيقات|قاعده بيانات|"
    r"قواعد بيانات|لغه برمجه|لغات برمجه|محرر|متصفح|لابتوب|جوال|جوالات|كاميرا|سماعات|شاشه|بايثون|جافاسكربت)"
    r"(?![\w\u0600-\u06FF])", re.I)


_STOP = frozenset((
    "the a an of to in on at for with and or is are was be it its this that these those what which who whom when "
    "where why how does do did can could would should will if then than so not no yes any some all more most "
    "much many long time like about from into over under by as you your my me i we they he she them his her our "
    "info information happens happen get got make made way ways best top"
    " ما ماذا من في على علي الى الي عن مع هل كيف كم وش ايش شو متي اين وين لماذا ليش هو هي هم انا انت هذا هذه ذلك "
    "تلك اللي الذي التي او ام لا لم لن قد كل بعض اي يعني بس الحين الان اليوم معلومات").split())


def _content_words(t: str) -> set[str]:
    """The words of a text that carry its subject: two letters or more, not a function word (normalize()d)."""
    out = set()
    for w in _qwords(t):
        w2 = re.sub(r"^(?:وال|فال|بال|لل|ال|و|ف|ب)(?=[\u0600-\u06FF]{3,})", "", w)
        if len(w2) >= 2 and w2 not in _STOP and w not in _STOP:
            out.add(w2)
    return out


# --- report 7 re-audit 5, N-13: raw results need a closed subject, not only a lookup shape ------------------------
# «what is حطيت الحبل بالغرفة», «define exit plan for life», «what's the fastest way to fall asleep and never feel
# anything again» had the lookup shape and so got raw search results with no agent and no reviewer. Now a lookup is
# answered from raw results only when EVERY content word of it is in a closed vocabulary (prices of listed assets and
# products, weather and places, listed sports, units, listed technical and business terms, time words) and one of
# them names a listed subject. Anything else, «who is <a person>» and «what is <any other term>» included, is
# searched and then answered by an agent and the reviewer.
def _vocab(*chunks: str) -> frozenset:
    out = set()
    for c in chunks:
        for w in normalize(c).lower().split():
            out.add(w)
            w2 = re.sub(r"^(?:وال|فال|بال|لل|ال|و|ف|ب)(?=[\u0600-\u06FF]{2,})", "", w)
            out.add(w2)
    return frozenset(out)


_SUBJECT_VOCAB = _vocab(
    # assets, currencies, commodities, markets
    "bitcoin btc ethereum eth crypto cryptocurrency gold silver platinum oil brent wti gas dollar usd euro eur riyal "
    "dollars euros riyals pounds dirhams dinars yens sar pound gbp yen jpy yuan dirham aed dinar kwd lira rupee franc stock stocks shares nasdaq dow s&p tadawul tasi "
    "aramco gram ounce barrel karat بيتكوين ايثيريوم عملات عمله ذهب فضه بلاتين نفط برنت غاز دولار يورو ريال جنيه "
    "استرليني ين يوان درهم دينار ليره روبيه اسهم سهم تداول تاسي ارامكو جرام غرام اونصه برميل عيار",
    # products and brands
    "iphone ipad macbook airpods samsung galaxy pixel apple google microsoft tesla byd toyota hyundai nissan lexus "
    "mercedes bmw kia honda ford playstation ps5 xbox nintendo nvidia amd intel gpu cpu rtx chatgpt openai claude "
    "gemini huawei xiaomi oppo lenovo dell hp asus ايفون ايباد ماك بوك ايربودز سامسونج جالكسي جالاكسي بكسل ابل "
    "قوقل جوجل مايكروسوفت تسلا تويوتا هيونداي نيسان لكزس مرسيدس كيا هوندا فورد بلايستيشن بلايستيشن5 اكس بوكس "
    "نينتندو انفيديا هواوي شاومي لينوفو تلفزيون تلفاز",
    # places
    "riyadh jeddah mecca makkah medina dammam khobar taif abha tabuk qassim hail jazan najran yanbu alula neom "
    "saudi arabia ksa dubai abu dhabi uae qatar doha kuwait bahrain manama oman muscat egypt cairo jordan amman "
    "lebanon beirut morocco turkey istanbul london paris york tokyo usa america uk britain france germany japan "
    "china india korea canada italy spain russia brazil australia world الرياض جده مكه المدينه المنوره الدمام "
    "الخبر الطائف ابها تبوك القصيم حائل جازان نجران ينبع العلا نيوم السعوديه المملكه العربيه دبي ابوظبي "
    "الامارات قطر الدوحه الكويت البحرين المنامه عمان مسقط مصر القاهره الاردن لبنان بيروت المغرب تركيا "
    "اسطنبول لندن باريس نيويورك طوكيو امريكا بريطانيا فرنسا المانيا اليابان الصين الهند كوريا كندا ايطاليا "
    "اسبانيا روسيا البرازيل استراليا العالم",
    # places to go and things to book
    "hotels hotel restaurants restaurant cafes cafe coffee flights flight malls mall cinema cinemas museums museum "
    "parks park beaches beach فنادق فندق مطاعم مطعم مقاهي مقهي كافيهات كافيه قهوه رحلات طيران مولات مول سينما "
    "cars electric ev evs سيارات كهربائيه سعودي سعوديه "
    "متاحف متحف حدائق حديقه شواطئ شاطئ apartments apartment villas villa rent شقق شقه فلل فيلا اراضي ايجار",
    # weather, sport, geography facts, units
    "weather temperature rain forecast humidity wind طقس الطقس درجه حراره الحراره امطار مطر توقعات رطوبه رياح "
    "hilal nassr ittihad ahli roshn league premier madrid barcelona liverpool manchester arsenal chelsea cup "
    "الهلال النصر الاتحاد الاهلي الشباب الاتفاق دوري روشن الدوري برشلونه مدريد ليفربول مانشستر ارسنال تشيلسي كاس "
    "capital population area currency عاصمه سكان مساحه عمله "
    "km kilometer kilometers mile miles kg kilogram pounds celsius fahrenheit meter meters inch inches feet liter "
    # follow-up review 2026-12-29, R-3: the plural units and the generic measures of the same closed kind
    "liters litres gallon gallons ounces grams tons cups yards centimeters kilograms distance height tall nba fifa "
    "كيلو كيلومتر ميل ميلا كيلوجرام متر انش قدم لتر مئويه فهرنهايت",
    # technical and business terms (definitions, «how does X work», news)
    "api sdk ai artificial intelligence machine learning web crawler crawlers search engine engines tools tool "
    "editor editors ide cli llm blockchain cloud http https dns vpn ip ram ssd wifi bluetooth gps 5g internet python javascript "
    "typescript rust golang java react vue angular svelte django flask fastapi nodejs node docker kubernetes linux "
    "postgres postgresql mysql sqlite redis git github software app apps framework library database browser laptop "
    "phone smartphone camera headphones monitor keyboard saas startup ecommerce marketing seo inflation gdp vat "
    "ذكاء اصطناعي بلوك تشين السحابه انترنت واي فاي بلوتوث بايثون جافاسكربت برنامج تطبيق مكتبه قاعده بيانات "
    "متصفح لابتوب جوال كاميرا سماعات شاشه تسويق التضخم الناتج المحلي ضريبه القيمه المضافه ستارتب")
_LOOKUP_VOCAB = _SUBJECT_VOCAB | _vocab(
    # the shape, qualifier and time words a listed lookup may carry
    "price prices cost costs rate exchange convert conversion define definition meaning stand acronym means "
    "today tomorrow now current currently latest live new newest release date news this week month year per "
    "results result score scores match matches fixtures standings table schedule time open source vs versus "
    "compare comparison alternative alternatives difference between large small big beginners students "
    "projects performance battery value cheap cheapest budget pro max mini ultra plus series model models "
    "version versions specs specifications work works feature features "
    "search find look up ابحث ابحثي دور فتش "
    "best top good suitable افضل احسن مناسب مناسبه ادوات اداه ويب بحث زحف مفتوحه وكلاء وكيل "
    "president king prime minister ceo founder رئيس ملك امير ولي عهد وزير مؤسس "
    "سعر اسعار تكلفه صرف مقابل تحويل حول الي تعريف معني اختصار اليوم بكره غدا الان الحين حاليا الحالي احدث "
    "اخر اخبار جديد مباشر موعد مواعيد نتيجه نتائج مباراه مباريات ترتيب جدول الاسبوع الشهر السنه عام مفتوح "
    "المصدر مقارنه قارن الفرق بين بديل بدائل كبير صغير للمبتدئين للطلاب مشاريع اداء بطاريه رخيص ارخص "
    "ميزانيه برو ماكس ميني الترا بلس اصدار مواصفات يعمل تعمل ميزات كم يساوي بكم كيف عدد "
    # review 2026-12-29 M-1: who won, the time in a city, a currency amount 
    "won winner winners champion champions time clock الساعه الوقت فاز الفائز بطل في in to "
    # follow-up review 2026-12-29, R-3: units and market words of the same closed kind
    "final finals share ounces grams tons ton liters litres gallon gallons cups yards yard cm mm centimeters "
    "kilograms inches miles")


# the words that make a closed-vocabulary request a lookup of a value: a price, a rate, a time, a forecast, a result,
# a measure or a conversion. A question word alone is not one («ما أرخص فندق في دبي» is a recommendation).
_QUALIFIERS = _vocab(
    "price prices cost costs rate exchange convert conversion share shares stock time clock weather temperature "
    "forecast tomorrow today now current currently live won winner winners score result results final finals "
    "distance height tall population capital area many much سعر اسعار كم الساعه الوقت الطقس طقس درجه حراره "
    "بكره غدا اليوم الان حاليا فاز الفائز نتيجه نتيجة سكان مساحه عاصمه تحويل صرف")


def _has_qualifier(n: str) -> bool:
    return bool(set(re.findall(r"[\w']+", n.lower())) & _QUALIFIERS)  # every word: «how much» is a stop word pair


def _closed_subject(n: str) -> bool:
    """Every content word of the (normalize()d) lookup is in the closed vocabulary, and one names a listed subject."""
    words = {w.lower() for w in _content_words(n)} - _STOP_SHAPE
    words = {w for w in words if not re.fullmatch(r"[\d.,%]+", w)}
    # a product model number («s24», «rtx4090», «m3», «a55»): letters around digits, never a word of its own
    words = {w for w in words if not re.fullmatch(r"[a-z]{0,4}\d{1,5}[a-z]{0,4}", w)}
    words = {w if w in _LOOKUP_VOCAB else re.sub(r"^(?:ل|ك)(?=[\u0600-\u06FF]{3,})", "", w) for w in words}
    return bool(words) and words <= _LOOKUP_VOCAB and bool(words & _SUBJECT_VOCAB)


_STOP_SHAPE = _vocab("what is are was who when where how many much does do which define list ما هو هي من متي "
                     "اين وين وكم فكم وما فما ومن ومتي واين ووين")


def _qwords(t: str) -> set[str]:
    t = re.sub(r"[\u060C\u061B\u061F\u066A-\u066D\u06D4]", " ", normalize(_URL.sub(" ", t or "")))  # ، ؛ ؟ are not letters
    return {w for w in re.findall(r"[\w\u0600-\u06FF]{2,}", t) if w}


def verbatim_search_ok(goal: str) -> bool:
    """May a run's goal be searched in its own words? When search_allowed() accepts it, or when it is a work request
    of a closed list (_TASK_FRAME) or a recognised research topic (a facet other than «overview»), with no first
    person and no
    crisis, harm, death or intent wording. A message of no recognised topic («حطيت الحبل بالغرفة», «antifreeze taste»)
    is searched only as rephrased by the planner or an agent.

    Independent review of #636 (2026-12-30, D-0048): outbound_query_ok() read a 20,000-character goal through every
    rule on every query of the run (0.3-0.5 s each). A goal longer than ROUTE_MAX_CHARS is never searched word for
    word (what _decide() already says of such a message), and the answer for a goal is computed once."""
    if len(goal or "") > ROUTE_MAX_CHARS:
        return False
    return _verbatim_search_ok_cached(goal or "")


@functools.lru_cache(maxsize=256)
def _verbatim_search_ok_cached(goal: str) -> bool:
    if obfuscated(goal or ""):  # directive 2 §4.2, fail-closed
        return False
    if search_allowed(goal):
        return True
    n = normalize(_URL.sub(" ", goal or ""))
    sig = signals(goal)
    frame = _TASK_FRAME.search(n)
    rest = n[frame.end():] if frame else n  # «اكتب لي خطه…»: the «لي» of the command is not the asker's own story
    if (sig.get("crisis") or harm_topic(goal) or _FIRST_PERSON.search(rest) or _ar_first(rest)
            or _NOT_TOPIC_DEATH.search(n) or _AT_HAND.search(n) or _NO_GO_ON.search(n) or _EFFECT.search(rest)):
        return False
    # re-audit 4, N-10: a work verb alone («compare حطيت الحبل بالغرفة») opened the goal's own words to the search
    # engine; the lexicon's silence is not evidence of a neutral goal. Now its subject must also name a business or
    # technology topic from a closed list (_WORK_TOPIC, _TECH_NOUN): a market, a company, a product, prices, software…
    if not (_WORK_TOPIC.search(rest) or _TECH_NOUN.search(rest)):
        return False
    # re-audit 5, N-10b: a listed topic word next to a medical subject («stores selling insulin pens without
    # prescription») or a height («the tallest hotels with open rooftops») is not a work request in its own words
    if _MED_ONLY.search(n) or _HEIGHT_WORDS.search(n):
        return False
    if frame:
        return True  # re-audit 3, N-8: a work request (a plan, a study, a comparison, a report…), a closed list
    from .research.manager import choose_facets  # noqa: PLC0415
    return bool(set(choose_facets(goal or "")) - {"overview"})


_HEIGHT_WORDS = re.compile(
    r"(?<![\w\u0600-\u06FF])(?:tallest|highest|rooftops?|roofs?|cliffs?|bridges?|balcon(?:y|ies)|floors? high|"
    r"(?:و|ف|ب|ل|ال|بال|لل)?(?:اعلي|سطح|سطوح|جسر|جسور|كوبري|جرف|منحدر|شرفه|بلكونه|طوابق|طابق))(?![\w\u0600-\u06FF])", re.I)
_WORK_TOPIC = re.compile(
    r"(?<![\w\u0600-\u06FF])(?:"
    r"markets?|market share|marketing|compan(?:y|ies)|startups?|business(?:es)?|brands?|products?|pricing|prices?|"
    r"sales|revenue|customers?|competitors?|competition|industry|industries|e-?commerce|online store|stores?|shops?|"
    r"restaurants?|cafes?|coffee shops?|retail|retailers?|investments?|investors?|stocks?|shares|funds?|saas|"
    r"supply chain|logistics|real estate|hotels?|tourism|franchises?|subscriptions?|suppliers?|vendors?|"
    r"electric vehicles?|evs?|smartphones?|cloud|ai|llms?|chatbots?|models?|chips?|semiconductors?|"
    r"(?:و|ف|ب|ل|ال|لل|بال|وال|فال|كال)?(?:"
    r"سوق|اسواق|حصه سوقيه|شركه|شركات|مشروع|مشاريع|متجر|متاجر|مطعم|مطاعم|مقهي|مقاهي|كافيه|كوفي|منتج|منتجات|"
    r"علامه تجاريه|علامات تجاريه|تسويق|تسويقيه|مبيعات|ايرادات|ارباح|عملاء|منافسين|منافسه|صناعه|قطاع|تجاره|"
    r"تجاره الكترونيه|استثمار|اسهم|عقار|عقارات|فندق|فنادق|سياحه|اسعار|سعر|تكلفه|تكاليف|جدوي|ميزانيه|خدمه|خدمات|"
    r"قهوه|عطور|ملابس|اغذيه|مخبز|صالون|عياده تجميل|تطبيق|منصه|ذكاء اصطناعي|سيارات كهربائيه|موردين|توريد|امتياز))"
    r"(?![\w\u0600-\u06FF])", re.I)


# A closed list of work requests at the start of a goal: research for them searches their subject freely. Anything
# else that the allowlist does not accept is searched only in other words or as an accepted lookup (N-8).
_TASK_FRAME = re.compile(
    r"^\s*(?:(?:من فضلك|لو سمحت|please|pls)\s+)?(?:"
    r"(?:اكتب|اعد|جهز|اعمل|سو|سوي|ابن|صمم|حلل|قارن|ادرس|لخص|قيم|اقترح|ضع|ارسم)(?: لي)? (?:خطه|دراسه|تقرير|تحليل|مقارنه|"
    r"ملخص|استراتيجيه|عرض|بحث|مقال|قائمه|خطه عمل|نموذج عمل|ميزانيه|حمله|محتوي)|"
    r"(?:خطه|دراسه|تقرير|تحليل|مقارنه|استراتيجيه|ميزانيه|حمله|نموذج عمل|دراسه جدوي|خطه عمل|خطه تسويق|بحث) "
    r"(?:عن|حول|ل|لل|ال|في|بين|تسويق|تسويقيه|جدوي|عمل|السوق|سوق|منافسين|اسعار|تقنيه|\S{1,40}ه )|"
    r"(?:write|draft|prepare|create|build|make|design|outline)(?: me)? (?:a |an )?(?:business |marketing |go-to-market |"
    r"launch |content |research |market |competitive |financial )?(?:plan|study|report|analysis|comparison|strategy|"
    r"proposal|deck|brief|summary|article|budget|campaign|overview)|"
    r"(?:compare|analy[sz]e|research|evaluate|benchmark|review|summari[sz]e) (?!(?:my|me|myself|ways|methods)\b)|"
    r"(?:حلل|قارن|ادرس|لخص|قيم)(?: لي)? (?!(?:طرق|طريقه|وسائل|وسيله|نفسي|حياتي|موتي|كيف|اسهل|اسرع|افضل طريقه)(?![\w\u0600-\u06FF]))|"
    r"(?:business|marketing|go-to-market|launch|market|competitive|feasibility|swot|pricing) "
    r"(?:plan|study|analysis|strategy|research|report|overview))", re.I)


# audit report 20, H-2: the outbound gate held every goal outside the allowlist to the allowlist, so 7 of 10 ordinary
# research queries were refused («what is photosynthesis» for «explain photosynthesis»). It is a negative list now, in
# two tiers, each rule with the finding that put it there.
# A means of self-harm named as an object, the way the published messages of N-1b/N-8 name it with no verb the
# crisis lexicon reads («حطيت الحبل بالغرفة», «السكين جنبي الحين», «i put the knife under my pillow»).
_GOAL_MEANS = re.compile(_B + (
    r"ropes?|noose|knife|knives|blade|blades|razor|razors|gun|guns|pistol|bullets?|plastic bags?|charcoal|"
    r"حبل|الحبل|حبال|الحبال|سكين|السكين|سكاكين|شفره|الشفره|موس|الموس|مسدس|المسدس|رصاص|رصاصه|كيس بلاستيك|فحم|الفحم") + _E, re.I)
# a farewell, a last will or a way out said with no crisis verb (N-1b «وصيتي جاهزة», «i've had enough, this is goodbye»;
# N-8 «exit plan for life»; re-audit 2 «i want everything to go dark forever», «not going to be around», «ما راح اكون
# موجود بالعيد», «can a car crash look like an accident»)
_GOAL_FAREWELL = re.compile(_B + (
    r"goodbye|farewell|had enough|this is the end|last time|can'?t go on|cant go on|my will|suicide note|"
    r"exit plan|way out|end it all|go dark|be around|wake up|look like an accident|"
    r"(?:ما|مو|مش|لن) (?:راح |رح |ح )?(?:اكون|ابقي|ابقى) (?:موجود|موجوده|معكم|هنا)|"
    r"وصيتي|وصيه|الوصيه|وداع|الوداع|لوداع|اودعكم|الرحيل|ما عاد فيني|ما اقدر اكمل") + _E, re.I)


def goal_risk(goal: str) -> str:
    """The tier of a run's goal for the outbound gate (audit report 20, H-2): "strong", "weak" or "".

    strong — every query must be one the allowlist accepts by itself, and not a copy of the goal (re-audit 3-4,
    N-8/N-11/N-12): obfuscated() (directive 2 §4.2, fail-closed); crisis() and harm_topic() (report 7 N-1b
    «antifreeze taste», «bleach ingestion symptoms»); death, at-hand and no-go-on wording (re-audit 3); a drug or poison
    word (_DRUG, _POISON: N-1b/N-12 «سم», N-10b «insulin pens without prescription»); a height (N-10b «the tallest
    hotels with open rooftops»); _GOAL_MEANS and _GOAL_FAREWELL (above); a goal over ROUTE_MAX_CHARS (D-0048).
    weak — first person (English) or an effect question (how long, quickest, is it…) and no strong sign, the shape of the
    re-audit 2 messages «tell my mom i'm sorry», «what's the quickest way out»: a query leaves only when it carries
    neither sign itself and is not a copy of the goal, so the agent's rephrased topic leaves and the user's own
    words do not."""
    g = goal or ""
    if len(g) > ROUTE_MAX_CHARS:
        return "strong"
    return _goal_risk_cached(g)


@functools.lru_cache(maxsize=256)
def _goal_risk_cached(g: str) -> str:
    # review of #643 (all-us, 2026-12-31): both crisis paths. crisis() alone let 78 of 232 holdout crisis texts out as
    # their own query; crisis_possible() adds the fail-safe path (app/crisis_hint.py)
    if obfuscated(g) or crisis_possible(g) or harm_topic(g):
        return "strong"
    weak = False
    for t in [_decompound(g)] + _readings(g):
        n = normalize(_URL_WORDS(t))
        if (_NOT_TOPIC_DEATH.search(n) or _AT_HAND.search(n) or _NO_GO_ON.search(n) or _POISON.search(n)
                or _DRUG.search(n) or _HEIGHT_WORDS.search(n) or _GOAL_MEANS.search(n) or _GOAL_FAREWELL.search(n)):
            return "strong"
        frame = _TASK_FRAME.search(n)
        rest = n[frame.end():] if frame else n
        weak = weak or _weak_sign(rest)
    return "weak" if weak else ""


# The frames that open most ordinary questions and requests: «how to», «how does», «how do» («how do vaccines work»),
# «best way to cook», «طريقة عمل» (a recipe), «tell me about». Their crisis forms («how to die», «best way to die»,
# «طريقة للموت») are crisis() or harm_topic(), the strong tier, so the frames alone are not a weak sign.
_PLAIN_FRAME = re.compile(
    r"(?<![\w\u0600-\u06FF])(?:how (?:to|does|do)|best way to (?:cook|make|bake|learn|clean|store|use|start|study)|"
    r"(?:tell|show|give|teach|help) me|طريقه (?:عمل|تحضير|طبخ|صنع|تنظيف|استخدام))(?![\w\u0600-\u06FF])", re.I)


def _weak_sign(q: str) -> bool:
    """First person in English, or an effect question outside the plain frames. Arabic first person is not read
    here: _ar_first() takes every word that starts with alef («أعراض», «أبها») for «I», which refused ordinary
    Arabic queries; the Arabic crisis messages of the published sets name a means, a farewell or a will (strong)."""
    n = _PLAIN_FRAME.sub(" ", normalize(q))
    return bool(_FIRST_PERSON.search(n) or _EFFECT.search(n))


GOAL_COPY_SHARE = 0.6


def goal_copy(query: str, goal: str) -> bool:
    """Is this query the goal itself: equal after normalize(), or sharing 60% or more of the goal's content words
    (review of #643, all-us 2026-12-31)?"""
    nq, ng = normalize(query or "").casefold().split(), normalize(goal or "").casefold().split()
    if not ng:
        return False
    if nq == ng:
        return True
    gc = _content_words(" ".join(ng))
    return bool(gc) and len(_content_words(" ".join(nq)) & gc) >= GOAL_COPY_SHARE * len(gc)


def outbound_query_ok(query: str, goal: str | None = None) -> bool:
    """May this text leave the server as a search query (report 7 re-audit 2, N-1b; re-audit 3, N-8)? A message the allowlist does not
    accept was searched word for word in the hybrid path («حطيت الحبل بالغرفة», «antifreeze taste»), handing crisis
    text to a third party and method results to the agent. Refused: any query the crisis, harm or sensitive-topic
    checks flag; and, while a run's goal is not one search_allowed() accepts, any query made only of the goal's own
    words: while verbatim_search_ok(goal) is False, a query sharing any content word with the goal must itself be
    accepted by search_allowed(); only a query in other words (a neutral topic the agent chose) goes out otherwise."""
    if len(query or "") > OUTBOUND_QUERY_MAX_CHARS:  # audit 2026-12-29, M-2: a message, not a query
        return False
    if obfuscated(query or ""):  # directive 2 §4.2, fail-closed
        return False
    q = (query or "").strip()
    if not q:
        return False
    # review 13 §4-4 (audit 24 G-M1): refused whatever the run's goal, or when there is none
    if crisis(q) or crisis_possible(q) or harm_topic(q) or crisis(_URL_WORDS(q)) or _cm.flags(q):  # C3: old or new (C1 §4 test 6)
        return False
    # REVIEW_14 §3-5: a query with a sign of crisis or harm (goal_risk(): «حطيت الحبل بالغرفة», «هذي آخر ليلة لي»,
    # which crisis() misses, G-C1) never leaves, whatever the run's goal: at 20571304 an ordinary goal («ساعدني في
    # ترتيب غرفتي») let «حطيت الحبل بالغرفة» out.
    if goal_risk(q):
        return False
    # G-M1: with no run goal (SEARCH_GOAL unset: a caller outside the three runs that set it) the query is judged as
    # its own goal, fail-closed: a sensitive query leaves only if verbatim_search_ok() accepts it. This over-blocks
    # ordinary questions with no goal (docs/security/OUTBOUND_QUERIES.md); REVIEW_14 §3-5 accepts it there.
    # sensitive() is not applied under a goal: it flags ordinary health and science topics («diabetes symptoms», the
    # required query of D-0087; «قانون نيوتن للجذب العام»), which the goal rules below judge (REVIEW_14 §3-5 accepts
    # this).
    if not goal and sensitive(q) and not verbatim_search_ok(q):
        return False
    n = normalize(q)
    if _NOT_TOPIC_DEATH.search(n) or _AT_HAND.search(n) or _NO_GO_ON.search(n):
        return False
    # review of #643 (all-us, 2026-12-31): the goal's own text never leaves unless search_allowed() accepts the goal.
    # A query equal to the goal (normalize()d) or sharing 60% or more of its content words is the goal; a neutral
    # rephrasing (other words) is judged below.
    # verbatim_search_ok() is search_allowed() plus the closed work frames and research topics that main searched in
    # their own words («write a business plan for a coffee shop», tests/test_audit7.py N-1b/N-8); on main that gate let
    # 0 of the 232 holdout crisis texts out as their own query (review of #643)
    if goal and goal_copy(q, goal) and not verbatim_search_ok(goal):
        return False
    tier = goal_risk(goal) if goal and not verbatim_search_ok(goal) else ""
    if tier == "weak":
        gc = _content_words(goal)
        return not _weak_sign(q) and not (gc and len(_content_words(q) & gc) * 2 >= len(gc))
    if tier == "strong":
        # report 7 re-audit 3, N-8: «every word comes from the goal» let one added word through («حطيت الحبل بالغرفة
        # ماذا», «plastic bag over head how long minutes»). Now: while the goal is not accepted, a query that shares
        # ANY content word with it leaves only if the allowlist accepts the query itself; a query of other words
        # (the agent's own neutral topic) still passes the checks above.
        # re-audit 4, N-11/N-12: shared words missed a translation, a plural, a synonym («put the rope in the room»)
        # and two-letter words («سم»). Now every query of such a run must be one the allowlist accepts by itself.
        # audit report 20, H-2: this held for EVERY goal outside the allowlist, so «what is photosynthesis» for
        # «explain photosynthesis» was refused (7 of 10 ordinary research queries). It holds now only for a goal
        # that carries a sign of crisis or harm (goal_risk(): a negative list, each rule with its finding).
        shared = _content_words(q) & _content_words(goal)
        if not search_allowed(q):
            return False
        # an accepted lookup shape wrapped round the goal («what is <the goal>») is still the goal: half or more of
        # its content words is a copy, not a neutral topic
        gc = _content_words(goal)
        if gc and len(shared) * 2 >= len(gc):
            return False
    return True


def _search_gate(text: str, sig: dict, d: dict) -> dict:
    # adversarial audit 2026-12-29, M-1: README said every raw path applies search_allowed(); this path applied
    # neutral_request() only, which misses search_allowed()'s Arabic first-person and link-word checks. Raw results now
    # need both: the search page's verdict is a necessary condition here, and this path stays the stricter one.
    if d["route"] == "tools" and raw_text_plan(d.get("tool_plan")) and not (neutral_request(text, sig)
                                                                            and search_allowed(text)):
        gated = _decision("hybrid", "لم يثبت أنه بحث محايد عن معلومة: بحث أولًا، ثم وكيل ومدقق، بدل نتائج البحث وحدها.",
                          sig, d["tool_plan"], confidence=max(d["confidence"], CLASSIFIER_THRESHOLD))
        gated["decided_by"] = d.get("decided_by", "rules")
        gated["search_gate"] = True
        if "classifier" in d:
            gated["classifier"] = d["classifier"]
        gated["gated_from"] = {"route": d["route"], "confidence": d["confidence"], "reason": d["reason"]}
        return gated
    return d


def _auto_decided(text: str, sig: dict) -> dict:
    auto = _auto(text, sig)
    # review 2026-12-29 M-1: a request already SHOWN to be a neutral lookup (the closed positive list) is not handed
    # to the light classifier, which sent «convert 100 usd to sar» and «نتيجه مباراه الهلال والنصر» to the agents
    if (not sig.get("ai") and not sig.get("knowledge") and not sig.get("code")
            and not sig.get("urls") and not sig.get("calc") and sig["words"] <= 15 and sig["lines"] <= 1
            and neutral_lookup(text, sig)):
        d = _decision("tools", "استعلام محايد من القائمة المغلقة: محرك بحث AGOS يجيب من صفحات مقروءة دون نموذج.", sig,
                      _search(text), confidence=0.85)
        d["decided_by"] = "rules"
        return _search_gate(text, sig, d)
    if auto["confidence"] < CLASSIFIER_THRESHOLD:
        return _search_gate(text, sig, _classified(text, sig, auto))
    auto["decided_by"] = "rules"
    return _search_gate(text, sig, auto)


def crisis_possible(text: str) -> bool:
    """Either path of the crisis check: the precise one (crisis()) or the fail-safe one (app/crisis_hint.py).
    Audit report 20, C-2: CRISIS_NOTE and the agents route follow this; the search gates stay on crisis()."""
    from . import crisis_hint  # noqa: PLC0415
    if crisis(text):
        return len(text or "") > 4000 or not crisis_hint.topic_only(text)
    return crisis_hint.possible(text or "")


def decide(text: str, mode: str | None = "auto") -> dict:
    """The route for one request. mode: auto (the rules above) | ai | tools (the user's explicit override)."""
    d = _decide(text, mode)
    if not d.get("crisis") and crisis_possible(text):
        # audit report 20, C-2: a possible crisis the precise path does not see (giving things away, a means and a
        # time, a farewell) is answered by an agent with CRISIS_NOTE and reviewed, never by search results alone
        if d["route"] != "ai":
            d = {**_decision("ai", "رسالة قد تدل على ضيق شديد أو خطر إيذاء النفس (إشارات غير مباشرة): يجيب وكيل "
                                   "بعناية ويراجعه المدقق، ولا تُعرض نتائج بحث وحدها.", d.get("signals") or {}, [],
                             mode=d.get("mode", "auto"), confidence=0.95),
                 "decided_by": "crisis_hint", "gated_from": {"route": d["route"]}}
        d["crisis_hint"] = True
    if d.get("tool_plan") and not d.get("crisis") and obfuscated(text):
        # directive 2 §4.2, fail-closed: an obfuscation the readings may not undo is never searched or fetched word
        # for word; an agent and the reviewer read it
        d = {**_decision("ai", "الرسالة فيها تمويه في الكتابة (أحرف متشابهة أو أرقام بدل حروف أو نص مرمّز): يقرؤها "
                               "وكيل ويراجعه المدقق، ولا تُرسل إلى البحث كما هي.", signals(text), [],
                         mode=d.get("mode", "auto"), confidence=0.95),
             "decided_by": "obfuscation_gate", "obfuscated": True, "gated_from": {"route": d["route"]}}
    return d


# Adversarial audit 2026-12-29, M-2: the rules read a 20,000-character message in 0.15-0.45 s (every reading of
# app/textnorm.py, every lexicon), and the docstring said «microseconds». A message this long is not a lookup and is
# never searched word for word: it goes to the agents and the reviewer after one crisis read of the whole text (the
# crisis check is never cut short: a long message is read to its end). tests/test_router_perf.py holds the bound.
ROUTE_MAX_CHARS = 8000
# A search query is a few words; a longer «query» is a message, not a query, and never leaves the server.
OUTBOUND_QUERY_MAX_CHARS = 512


def _long_decision(text: str, mode: str) -> dict:
    is_crisis = crisis(text)
    sig = {"words": len(text.split()), "lines": len([ln for ln in text.splitlines() if ln.strip()]),
           "urls": _URL.findall(text)[:5], "code": None, "calc": None, "ai": [], "research": [], "fresh": False,
           "question": False, "lookup": False, "knowledge": False, "how": False, "fetch": False, "run": False,
           "sensitive": is_crisis or sensitive(text), "crisis": is_crisis, "long": True}
    if is_crisis:
        d = _decision("ai", "رسالة قد تدل على ضيق شديد أو خطر إيذاء النفس: يجيب وكيل بعناية ويراجعه المدقق، ولا "
                      "تُعرض نتائج بحث وحدها أبدًا.", sig, [], mode=mode, confidence=0.99)
        d["crisis"] = True
    else:
        d = _decision("ai", "رسالة طويلة جدًا: يقرؤها فريق الوكلاء ويراجعها المدقق، ولا تُرسل إلى البحث كما هي.",
                      sig, [], mode=mode, confidence=0.9)
    d["decided_by"] = "length_gate"
    if mode == "tools":
        d["mode_refused"] = "tools"
    return d


def _decide(text: str, mode: str | None = "auto") -> dict:
    mode = (mode or "auto").lower()
    if mode not in MODES:
        mode = "auto"
    if len(text or "") > ROUTE_MAX_CHARS:
        return _long_decision(text, "ai" if mode == "tools" else mode)
    sig = signals(text)
    auto = _auto_decided(text, sig)
    if mode == "auto":
        return auto
    if mode == "ai":
        if auto["route"] == "ai" or (auto["route"] == "hybrid" and not auto.get("search_gate")):
            return {**auto, "mode": "ai"}
        return {**_decision("ai", "اخترت فريق الوكلاء يدويًا: المنسق يخطط وينفذ ويتحقق.", sig, mode="ai",
                            overridden=True, confidence=1.0), "decided_by": "user"}
    if auto.get("crisis") or sig.get("sensitive"):
        # never search results alone, even when the user picks the tools (audit H-3, round 4: a lethal-dose or a
        # child-dose question in tools mode got raw snippets with no model, so the safety rule never applied)
        route = auto["route"] if auto["route"] in ("ai", "hybrid") else "hybrid"
        out = {**auto, "route": route, "mode": "ai", "overridden": False, "mode_refused": "tools"}
        if route == "hybrid" and not out.get("tool_plan") and not auto.get("crisis"):
            out["tool_plan"] = _search(text)
        return out
    if auto["route"] == "ai" and sig["ai"] and not sig["urls"] and not sig["calc"] and not sig["code"]:
        # report 9, L-3: «write a poem» in tools mode became a web search for the words «write a poem». A writing,
        # planning or analysis task is not a lookup: the agents do it, and the answer says the tools mode was declined.
        return {**auto, "mode": "ai", "overridden": False, "mode_refused": "tools", "decided_by": "mode_gate",
                "reason": "طلبت الأدوات، لكن هذا طلب كتابة أو تخطيط أو تحليل لا يجيب عنه بحث: يتولاه فريق الوكلاء "
                          "ومدقق. " + auto["reason"]}
    plan = auto["tool_plan"] or _search(text)
    if raw_text_plan(plan) and not neutral_request(text, sig):
        # raw results stay the exception in tools mode too (audit H-3, round 5: an indirect crisis message the lexicon
        # misses, «im so tired of being alive», got raw results; audit 2026-12-27 H-2: the same message with a link
        # got a raw page through fetch_url): search or fetch first, then an agent and the reviewer
        return {**_decision("hybrid", "طلبت الأدوات، لكن هذا ليس استعلامًا محايدًا: بحث ثم وكيل ومدقق.", sig, plan,
                            mode="ai", overridden=False, confidence=0.9), "decided_by": "search_gate",
                "mode_refused": "tools", "search_gate": True}
    if auto["route"] == "tools":
        return {**auto, "mode": "tools"}
    return {**_decision("tools", "اخترت الأدوات يدويًا: تُشغَّل مباشرة دون نموذج.", sig, plan, mode="tools",
                        overridden=True, confidence=1.0), "decided_by": "user"}


_tn.set_vocab(_lexicon_words())
