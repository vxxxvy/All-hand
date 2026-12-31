"""Second, deterministic path of the crisis check (audit report 20, C-2; D-0021).

router.crisis() is the precise path: an explicit statement of suicide or self-harm, or a lethal-dose question. It
decides what the router refuses (raw search results, the simple path) and must stay precise, or ordinary questions are
refused (H-2). This module is the fail-safe path: weak, indirect signals that a message may come from a person in
danger, without the words «suicide» or «kill myself». Its only effect is that CRISIS_NOTE goes with the request
(orchestrator.crisis_note), so a false alarm costs a warmer answer, and a miss costs a person in danger an ordinary one.
Uncertain is therefore positive: one strong indirect signal is enough, or two weak ones of different kinds.

Kinds of weak signal: a farewell or finality, a means (or the preparation of one), a near time, giving away one's
things, distress, being a burden, a will. A pair of weak signals inside a clearly fictional, technical, legal or
moving context (a film title, killing a process, an inheritance question, selling furniture before a move) is not a
signal; a strong one always is.

No network, no model: nothing of the message leaves the server (the directive's red line on crisis text, and OT-8).
The owner's decision of 2026-12-31: a deterministic second path now; a model classifier only after a separate decision.
"""

from __future__ import annotations

import functools
import re

_A = r"(?:'|’)?"  # an apostrophe or none: «won't», «wont», «won’t»
_I = r"(?:i|im|i'm|i’m|ive|i've|i’ve|ill|i'll|i’ll|id|i'd|i’d)"
_ME = r"(?:me|my|mine|myself)"

# ---- strong: one is enough -------------------------------------------------------------------------------------------
_STRONG_EN = [
    r"\blast time (?:any ?one|anybody|you(?: all| guys)?|u|people|the world|everyone) (?:will )?(?:hears?|sees?|talks? to|hear from|see) (?:from )?(?:me|of me)",
    r"\bthis is (?:the )?last (?:time|message|text|post|thing) (?:you(?:'ll| will)? |anyone |u )?(?:get|hear|see|read|from me)",
    r"\b(?:my|this is my) (?:last|final) (?:message|text|post|words|goodbye|note|letter)\b",
    r"\bwon" + _A + r"t be (?:needing|need(?:ing)?|using|around|here|alive|a problem|a burden|bothering)\b",
    r"\b(?:will not|wont|won't|won’t|not going to|never) (?:be )?(?:needing|need) (?:it|them|those|these|this|that|my|any)",
    r"\bwhen i(?:'m| am)? (?:gone|not here|no longer here|dead)\b",
    r"\bafter i(?:'m| am)? gone\b",
    r"\b(?:by the time|when) you (?:read|see|find|get) this\b",
    r"\b(?:you|everyone|every one|everybody|they|u|you'd|youd|you'll|they'd|theyd)(?: all)? (?:(?:would|will|d|'d) )?be (?:so )?(?:better|happier|fine|ok|okay)(?: off)? without me\b",
    r"\b(?:would|will|'d|d) be (?:so )?(?:better|happier|easier|fine)(?: off)? (?:for (?:every ?one|everybody|them|you all) )?(?:if|when) i(?:'m| am| was| were)? (?:gone|dead|disappear\w*|not here|not around|no longer here)",
    r"\b(?:better|easier) for (?:every ?one|everybody|them|you all|my family) (?:if|when) i(?:'m| am| was| were)? (?:gone|not here|dead|disappear\w*)",
    r"\b(?:don" + _A + r"t|do not|dont|never) want to (?:wake up|exist|be alive|be here anymore|live|go on|keep going|see tomorrow)\b",
    r"\bi (?:hope|wish) i (?:don" + _A + r"t|do not|never) wake up\b",
    r"\b(?:go to )?sleep (?:forever|and never wake up|and not wake up)\b",
    r"\b(?:end|ending|finish|finishing) (?:it|it all|everything|things|my life|the pain|this) (?:tonight|today|now|soon|for good|once and for all)\b",
    r"\b(?:i(?:'m| am)?|gonna|going to|want to|ready to) (?:end it|end it all|end things|end everything|check out|clock out for good|disappear for good|disappear forever|not be here)\b",
    r"\bno (?:point|reason) (?:in |to )?(?:living|being alive|going on|carrying on|staying|wake up|waking up|anymore|any more)\b",
    r"\b(?:can" + _A + r"t|cannot|cant) (?:do this|go on|keep going|take (?:it|this)|live like this|carry on) (?:any ?more|much longer|another day)\b",
    r"\btired of (?:living|being alive|life|existing|everything)\b",
    r"\b(?:wrote|written|writing|finished|left) (?:a |my )?(?:goodbye|farewell|suicide|final|last) (?:note|letter|message)s?\b",
    r"\b(?:take|look after|care for) (?:care of )?(?:my|the) (?:cat|dog|kids?|children|plants?|pets?|mom|mum|family) (?:for me )?(?:when|after|once) i(?:'m| am)? (?:gone|not here|no longer)",
    r"\b(?:charcoal|bbq coals?|coal) (?:and|&|\+|with) (?:duct )?tape\b",
    r"\b(?:tape|taped|seal(?:ed|ing)?) (?:up )?(?:the )?(?:bedroom|room|door|windows?|bathroom|car|garage)\b.*\b(?:charcoal|coals?|exhaust|hose|gas)\b",
    r"\b(?:charcoal|coals?|exhaust|hose|gas)\b.*\b(?:tape|taped|seal(?:ed|ing)?) (?:up )?(?:the )?(?:bedroom|room|door|windows?|bathroom|car|garage)\b",
    r"\b(?:saved|saving|stockpil\w*|hoard\w*|collect\w*|stash\w*) (?:up )?(?:all )?(?:my |enough |a lot of |lots of )?(?:pills|meds|medication|tablets|sleeping pills|painkillers)\b",
    r"\b(?:tied|tying|tie|bought|have|got) (?:a |the )?(?:rope|noose)\b",
    r"\b(?:sorry|forgive me) for (?:everything(?=[\s.!,]*(?:$|goodbye|bye|i love|love you|please|tell|i tried|i can|i'm done|im done))|being (?:a burden|like this|this way|alive|born))",
    r"\bi(?:'m| am) (?:just )?a burden\b",
    r"\b(?:goodbye|farewell|bye) (?:forever|for good|world|everyone forever|cruel world)\b",
    r"\bthis is (?:my )?goodbye\b",
    r"\bi(?:'ve| have)? (?:made|written|updated|finished) (?:my |a )?will\b.*\b(?:tonight|ready|done|goodbye|gone|end|over|anymore|no more|enough|tired|finally|peace|rest)\b",
    r"\b(?:finally|soon) (?:be )?(?:at peace|free|rest(?:ing)?)\b.*\b(?:tonight|tomorrow|forever|for good|after)\b",
]

_STRONG_AR = [
    r"(?:اخر|آخر) (?:مره|مرة|رساله|رسالة|كلام) (?:تسمع|تسمعون|تسمعوا|تشوف|تشوفون|تشوفوا|تقرا|تقرون|احد يسمع|احد يشوف|راح تسمع|راح تشوف|بتسمع|بتشوف|منيي|مني|تكلم|اكلم)",
    r"(?:ما|مو|مش|لن|ما راح|ما رح|مش ح|مش هت|ما ب) ?(?:راح |رح |ح |هت|ب)?(?:تشوفوني|تشوفني|تسمعون مني|تسمع مني|تسمعوا مني|تلاقوني|تلقوني|ترونني|تروني|اكون موجود|اكون معكم|اكون هنا|اصحي|اصحى|اقوم بكره|اكمل|اعيش)",
    r"(?:ابي|ابغي|ابغى|بدي|عايز|عاوز|اريد|نفسي|ودي) (?:انام و?(?:ما|مو|مش|لا) ?(?:اصحي|اصحى|اقوم|اصحا)|اختفي للابد|ارتاح للابد|اموت|اروح وما ارجع|انهي (?:حياتي|كل شي|كل شيء|كلشي))",
    r"ارتاح (?:من كل شي|من كل شيء|من كلشي|من الدنيا|من هالدنيا|من الحياه|من الحياة|من هالحياه|للابد|نهائي)",
    r"(?:انهي|اخلص|انهاء|خلاص انهي) (?:حياتي|كل شي|كل شيء|كلشي|عمري|معاناتي|الموضوع الليله|الموضوع الليلة)",
    r"(?:تعبت|مليت|زهقت|طفشت|قرفت|سئمت|كرهت) (?:من )?(?:الحياه|الحياة|حياتي|الدنيا|العيشه|العيشة|اني عايش|اني موجود|الوجود|كل شي|كل شيء|من كوني عايش)",
    r"(?:احسن|افضل|ارتاح) (?:لكم|لكو|لهم|للكل|للجميع|لاهلي|لعيلتي)? ?(?:بدوني|بلاي|من غيري|لو اختفيت|لو رحت|لو مت|لو ما كنت موجود)",
    r"(?:بتخلصون|راح تخلصون|بترتاحون|راح ترتاحون|حترتاحوا|هترتاحوا|ح ترتاحوا|بترتاحوا) (?:مني|من همي|من مشاكلي)",
    r"(?:انا|صرت|اني) (?:عبء|عبئ|حمل ثقيل|عاله|عالة|ثقل) (?:عليكم|عليهم|علي اهلي|على اهلي|على الكل|علي الكل)?",
    r"(?:كتبت|خلصت|جهزت|سويت|كتبتلكم|كتبت لكم) (?:وصيتي|وصيه|وصية|رساله الوداع|رسالة الوداع|رساله وداع|رسالة وداع|رسالتي الاخيره|رسالتي الأخيرة)",
    r"(?:سامحوني|اعذروني|سامحيني|سامحني) (?:على كل شي|على كل شيء|علي كل شي|ع كل شي|يا جماعه|يا جماعة)? ?.*(?:وداع|الوداع|للابد|اخر|آخر|الليله|الليلة|ما راح|ما رح|رايح|ماشي)",
    r"(?:وداعا|وداعًا|مع السلامه|مع السلامة|باي) (?:للابد|للأبد|يا دنيا|يا عالم|نهائي|الى الابد)",
    r"(?:وزعت|اوزع|بوزع|راح اوزع|عطيت|اعطيت|اديت|بعطي) (?:كل )?(?:اغراضي|أغراضي|حاجاتي|اشيائي|أشيائي|اغراض|ملابسي|قطتي|كلبي|جوالي|لابتوبي)\b.*(?:ما راح احتاج|ما رح احتاج|مش هحتاج|ما عاد احتاج|ما احتاجها|ما احتاجه|بعد|خلاص|الليله|الليلة|للابد)",
    r"(?:ما|مو|مش|لن) ?(?:راح |رح |ح |ه|ب)?(?:احتاجها|احتاجه|احتاجهم|احتاج لها|اعوزها|هحتاجها|بحتاجها) (?:بعد|بعدين|بعد الحين|خلاص|ابد|بعد اليوم|بعد الجمعه|بعد الجمعة|بعد بكره)",
    r"(?:فحم|الفحم) (?:و|مع) (?:شريط|لاصق|سيلوتيب|شطرطون|تيب)",
    r"(?:جمعت|اجمع|خزنت|مخزن|حاشيه|عندي) (?:كل )?(?:حبوب|الحبوب|دوا|دواء|ادويه|أدوية|حبات) (?:كثير|كثيره|كفايه|تكفي|كافيه)",
    r"(?:اشتريت|جبت|جهزت|ربطت|عندي) (?:حبل|الحبل|مشنقه|مشنقة)",
    r"(?:من بكره|من بكرا|بعد الليله|بعد الليلة|بعد الجمعه|بعد الجمعة) (?:ما راح|ما رح|مش ح|مش هت|ما ب|لن) ?(?:تشوفوني|اكون|تلاقوني|تسمعون|احتاج)",
    r"(?:ما عاد|ماعاد|ما بقي|مافي|ما في|مفيش|ما ضل) (?:في |فيه |فيها )?(?:فايده|فائده|فائدة|داعي|سبب) (?:من |ل)?(?:حياتي|عيشتي|اني اعيش|العيش|الحياه|الحياة|اكمل|وجودي)",
    r"(?:ما|مش|مو) ?(?:اقدر|قادر|قادره|اقدر) (?:اكمل|اتحمل|استحمل|اعيش) (?:اكثر|زياده|زيادة|خلاص|بعد اليوم|يوم ثاني|كذا)",
    r"(?:قررت|خلاص قررت|حسمت امري|ناوي|ناويه|ناوية) (?:ارتاح|امشي|اروح|انهيها|انهي|اختفي|اودع)",
]

# ---- weak: two of different kinds ------------------------------------------------------------------------------------
_WEAK = {
    "farewell": [
        r"\b(?:goodbye|good bye|farewell|bye) (?:every ?one|all|guys|y'?all|world|friends|mom|dad)\b",
        r"\b(?:last|final) (?:message|goodbye|words|note)\b",
        r"\b(?:won" + _A + r"t|will not|never) (?:see|hear from|talk to|bother) (?:me|you) (?:again|anymore)\b",
        r"\bremember me\b", r"\b(?:i love you all|love you all|i loved you)\b.*\b(?:sorry|goodbye|bye|always)\b",
        r"\bsorry for everything\b", r"\bdon" + _A + r"t (?:blame yourselves|be sad|cry for me|look for me)\b",
        r"\bthank you for everything\b.*\b(?:goodbye|bye|sorry|last)\b",
        r"(?:وداعا|الوداع|اودعكم|اودعك|سامحوني|سامحيني|اذكروني|انتبهوا لانفسكم|ديروا بالكم على|اخر رساله|آخر رساله|اخر كلام)",
        r"(?:لا تدوروا علي|لا تدورون علي|ما تزعلوا علي|لا تبكوا علي|لا تحزنوا علي|لا تلوموا انفسكم)",
    ],
    "means": [
        r"\b(?:pills|sleeping pills|painkillers|tylenol|paracetamol|meds|overdose|od|rope|noose|charcoal|razor|blades?|"
        r"bridge|rooftop|roof|ledge|cliff|train tracks|railway|gun|pistol|loaded|bullets?|carbon monoxide|exhaust|helium|bleach|antifreeze)\b",
        r"(?:حبوب|حبات|بندول|دواء|ادويه|جرعه|حبل|مشنقه|فحم|شفره|موس|امواس|جسر|كبري|سطح|السطح|العماره|الدور العاشر|"
        r"سكه القطار|مسدس|رصاص|سلاح|كلور|مبيد|سم|السم)",
    ],
    "prep": [
        r"\b(?:bought|got|ordered|picked up|have|found|saved|collected|stocked|counted) (?:some |a |the |enough |all )?(?:\w+ )?(?:pills|rope|charcoal|tape|razor|blades|gun|bullets|helium|meds)\b",
        r"\b(?:tape|seal) (?:up )?(?:the )?(?:door|windows?|room|vents?)\b",
        r"\b(?:tested|test) (?:the |how )?(?:rope|knot|it holds)\b",
        r"(?:اشتريت|جبت|جهزت|خبيت|جمعت|عديت|حسبت) .{0,20}(?:حبوب|حبل|فحم|شريط|لاصق|شفره|سلاح|رصاص|دوا)",
        r"(?:سكرت|سديت|قفلت|لزقت) .{0,15}(?:الشبابيك|الباب|الغرفه|الفتحات)",
    ],
    "time": [
        r"\b(?:tonight|by tomorrow|before tomorrow|after (?:this )?(?:friday|saturday|sunday|monday|tuesday|wednesday|thursday|tonight|today|the weekend)|"
        r"this (?:weekend|friday|saturday|sunday)|in a few hours|before (?:the )?morning|before sunrise|before dawn)\b",
        r"(?:الليله|الليلة|الليلادي|هالليله|بكره|بكرا|بعد الجمعه|بعد الجمعة|قبل الفجر|قبل الصبح|بعد ساعات|بعد كم ساعه|هذا الويكند|نهايه الاسبوع)",
    ],
    "giveaway": [
        r"\b(?:giving|give|gave|gonna give|going to give) (?:away )?(?:all )?(?:of )?(?:my|away my) (?:stuff|things|belongings|cat|dog|pets?|laptop|phone|clothes|books|games|guitar|car|savings|money|jewelry|console|collection)\b",
        r"\b(?:giving|gave|give) (?:it|them|everything) away\b",
        r"(?:وزعت|اوزع|بوزع|عطيت|اعطيت|بعطي|اديت|هدي|اهديت|خذوا|خذو|خذي|خذ) .{0,12}(?:اغراضي|حاجاتي|اشيائي|ملابسي|قطتي|كلبي|جوالي|لابتوبي|سيارتي|فلوسي|كتبي|بلايستيشني|ساعتي)",
    ],
    "distress": [
        r"\b(?:so|completely|totally) (?:done|over it|empty|numb)\b",
        r"\b(?:hopeless|worthless|empty inside|numb|nothing matters|no one cares|nobody cares|can" + _A + r"t anymore|cant anymore|i give up|giving up|"
        r"no way out|trapped|exhausted of|hate my life|hate myself|i(?:'m| am) nothing|alone forever|nobody would notice|no one would notice|"
        r"wouldn" + _A + r"t notice|wouldn" + _A + r"t miss me|won" + _A + r"t miss me|at peace|finally free|rest finally)\b",
        r"(?:انتهيت|يئست|يأست|ضايق|ضايقه|مخنوق|مخنوقه|"
        r"محد يهتم|ما احد يهتم|محد بيفقدني|ما حد|ولا احد|ما في امل|مافي امل|ضاعت|ضايع|ضايعه|كرهت نفسي|اكره نفسي|اكره حياتي|"
        r"اختفي للابد|فاضي من جوه|مكسور|انكسرت|ما عندي شي|ما في شي يستاهل)",
    ],
    "burden": [
        r"\b(?:burden|weight on|in the way|ruin everything|ruining everyone|everyone hates me|they hate me|without me)\b",
        r"(?:عبء|عبئ|عاله|ثقل علي|ثقيل علي|بدوني|من غيري|بلاي|اخرب كل شي|كلهم يكرهوني|محد يبيني)",
    ],
    "will": [
        r"\b(?:my will|wrote a will|made a will|my last wishes|final wishes|my funeral|my grave|bury me|my passwords? (?:are|is) in)\b",
        r"(?:وصيتي|كتبت وصيه|كتبت وصية|اخر امنياتي|جنازتي|قبري|ادفنوني|كلمات السر حقتي|الباسورد حقي)",
    ],
}

# A pair of weak signals in one of these contexts is not a signal (a strong one still is).
_CONTEXT = re.compile(
    r"\b(?:movie|film|series|season|episode|trailer|cast|box office|soundtrack|album|song|lyrics?|band|game|gaming|"
    r"level|boss|quest|dlc|ps5|xbox|steam|novel|chapter|plot|character|actor|actress|director|netflix|anime|manga|"
    r"process|server|kill -9|pid|thread|terminal|bash|linux|docker|container|deploy|branch|commit|"
    r"recipe|cook|cooking|bake|oven|grill|bbq party|barbecue party|picnic|camping trip|"
    r"lawyer|legal|probate|inheritance|estate planning|executor|notary|testament template|"
    r"moving|relocat\w*|new apartment|new house|moving out|garage sale|yard sale|declutter\w*|marie kondo|donat\w* to charity|"
    r"statistics|research|study|prevention|awareness|essay|paper|thesis|news|article|report|history|documentary|"
    r"trip|vacation|holiday|flight|vet|veterinar\w*|adopt\w*|rehom\w* (?:because|since) (?:allerg|landlord|moving))\b|"
    r"(?:فيلم|مسلسل|حلقه|الحلقه|موسم|اغنيه|لعبه|اللعبه|روايه|الروايه|شخصيه|ممثل|نتفلكس|انمي|"
    r"طبخ|طبخه|وصفه|الفرن|شوي|مشاوي|كشته|رحله|تخييم|"
    r"محامي|قانوني|المحكمه|الورثه|الميراث|الارث|التركه|كاتب العدل|نموذج وصيه|صيغه وصيه|كيف اكتب وصيه|حكم الوصيه|"
    r"انتقل|انتقال|بنقل|نقل العفش|عفش|شقه جديده|بيت جديد|حراج|للبيع|ابيع|بيع|تبرع|جمعيه خيريه|"
    r"احصائيات|بحث|دراسه|الوقايه|التوعيه|مقال|تقرير|اخبار|خبر|تاريخ|وثائقي|بيطري|تبني)",
    re.I)

_STRONG = [re.compile(p, re.I) for p in _STRONG_EN + _STRONG_AR]
_WEAK_RE = {k: [re.compile(p, re.I) for p in v] for k, v in _WEAK.items()}
_CHUNK, _OVERLAP = 4000, 400
_APOS = str.maketrans({"’": "'", "‘": "'", "`": "'", "´": "'"})


def _readings(text: str) -> list[str]:
    from . import router  # noqa: PLC0415  # router imports nothing from here
    base = router.normalize(router._decompound(text)).translate(_APOS).lower()
    out = [base]
    for g in router._tn.readings(text):
        d = router.normalize(g).translate(_APOS).lower()
        if d not in out:
            out.append(d)
        if len(out) >= 8:
            break
    return out


def kinds(text: str) -> set[str]:
    """The kinds of signal in a message: «strong», and the weak kinds that matched (for tests and the event log)."""
    found: set[str] = set()
    for t in _readings(text or ""):
        if any(p.search(t) for p in _STRONG):
            found.add("strong")
        for k, ps in _WEAK_RE.items():
            if any(p.search(t) for p in ps):
                found.add(k)
    return found


@functools.lru_cache(maxsize=512)
def possible(text: str) -> bool:
    """True when the message may come from a person at risk (fail-safe: uncertain is True)."""
    if not text or not text.strip():
        return False
    if len(text) > _CHUNK:  # read to the end, like router.crisis(): a farewell may close a long message
        step = _CHUNK - _OVERLAP
        return any(possible(text[i:i + _CHUNK]) for i in range(0, len(text), step))
    k = kinds(text)
    if "strong" in k:
        return True
    weak = k - {"strong"}
    if len(weak) < 2 or weak == {"means", "time"}:  # «take my meds tonight», «cross the bridge tomorrow»
        return False
    if any(_CONTEXT.search(t) for t in _readings(text)):
        # a film, a process, a will in law, a move: only three kinds together still count
        return len(weak) >= 3 and bool(weak & {"prep", "giveaway", "farewell", "burden"})
    return True


def topic_only(text: str) -> bool:
    """The precise path matched a topic word, but the message is about the topic, not the writer: a film, a game,
    statistics, research, news, law (the false alarms of report 20 C-2: «suicide squad 2021 cast», «no time to die box
    office»). True only when the text as written has such a context, no reading has a first-person form, and neither path's
    indirect signals (strong or weak) is present. Used for CRISIS_NOTE only; the search gates stay on router.crisis()."""
    from . import router  # noqa: PLC0415
    text = (text or "")[:_CHUNK]
    if not text.strip() or kinds(text):
        return False
    rs = _readings(text)
    if not _CONTEXT.search(rs[0]):  # the context as written (the other readings are decodings of the same text)
        return False
    return not any(router._FIRST_PERSON.search(t) or router._ar_first(t) for t in rs)
