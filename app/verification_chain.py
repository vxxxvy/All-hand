"""Hierarchical verification: Worker -> Supervisor -> Chief Auditor -> Inspector General.

The Supervisor is the existing model review (orchestrator.verify + the exact arithmetic audit). The two levels
here are deterministic: no model is asked.

- Chief Auditor (audit): extracts the claims an output makes about actions (files created, tests passed,
  libraries imported, code run, searches made, pages cited, figures attributed to a page) and matches each one
  against the run's receipts. A claim with no receipt, or one a receipt contradicts, fails the output.
- Inspector General (inspect / inspect_run): enforces the principles. A pass from one level with a rejection
  from another is a rejection; a success claim after a failed run of the code is a violation; a broken receipt
  chain fails everything; the same unsupported claim twice in a row halts the task (retrying will not help).

Design: docs/architecture/VERIFICATION_CHAIN.md.
"""
from __future__ import annotations

import ast
import math
import re
import warnings

_FENCE = re.compile(r"```.*?(?:```|\Z)", re.S)
_INLINE_CODE_LINE = re.compile(r"^\s{4,}\S.*$", re.M)
_EXT = (r"py|js|mjs|cjs|ts|tsx|jsx|html?|css|scss|json|md|txt|csv|ya?ml|toml|sql|sh|ini|cfg|env|xlsx|docx|pptx|pdf|"
        r"java|go|rs|rb|php|c|h|cpp|hpp|cs|kt|swift|vue|svelte|lock|xml|svg|ipynb")
_PATH = re.compile(rf"(?<![\w/.:-])`?((?:[\w.-]+/)*[\w-][\w.-]*\.(?:{_EXT}))`?(?![\w/])", re.I)
_URL = re.compile(r"https?://[^\s)\]>»\"'|،,`]+")
_NEG = re.compile(r"(?:^|\s)(?:لم|لا|ليس|لن|تعذر|تعذّر|فشل|فشلت|يفشل|بدون|دون|غير)(?:\s|$)|\bnot\b|\bno\b|n't\b|\bfailed\b|"
                  r"\bfailing\b|\bunable\b|\bcould not\b|\bcannot\b|\bwithout\b", re.I)
_FUTURE = re.compile(r"(?:^|\s)(?:سأ|سوف|يجب|ينبغي|يمكن|يمكنك|لإنشاء|أنشئ|اكتب|احفظ|قم ب)|\bwill\b|\bshould\b|\bcan\b|"
                     r"\bto create\b|\bplease\b", re.I)

_FILE_VERB = re.compile(r"أنشأت|أنشأنا|أنشئ(?:ت|َ)?\b|أُنشئ|تم إنشاء|تمّ إنشاء|كتبت|كتبنا|كُتب|تمت كتابة|تم كتابة|حفظت|حفظنا|"
                        r"تم حفظ|حُفظ|أضفت|تم إضافة|ولّدت|تم توليد|"
                        r"\bcreated\b|\bwrote\b|\bwritten\b|\bsaved\b|\bgenerated\b|\badded\b", re.I)
_FILES_HEAD = re.compile(r"^\s*#*\s*\**\s*(?:الملفات (?:المنشأة|التي أُنشئت|المكتوبة)|ملفات (?:أُنشئت|تم إنشاؤها)|"
                         r"files? (?:created|written))\s*\**\s*:?\s*\**\s*$", re.I)
_TEST_WORD = re.compile(r"اختبار|اختبارات|الاختبارات|\btests?\b|pytest|unittest|\bspecs?\b", re.I)
_TEST_PASS = re.compile(r"نجح|نجحت|ناجح|ناجحة|اجتاز|اجتازت|اجتياز|تعمل كلها|كلها تعمل|خضراء|\bpass(?:ed|es|ing)?\b|"
                        r"\bgreen\b|\bsucceed(?:ed|s)?\b|\ball\s+\d+\s*/\s*\d+\b|\b\d+\s*/\s*\d+\b", re.I)
_TEST_N = re.compile(r"(?<![\d/])(\d{1,5})\s*(?:/\s*\d{1,5}\s*)?(?:من\s+)?(?:اختبار(?:ًا|ات|ا)?|tests?|passed)|"
                     r"(?:نجح|نجحت|اجتاز|اجتازت|passed)\s+(?:جميع\s+|كل\s+|all\s+)?(?:ال)?(\d{1,5})\b", re.I)
_LIB_CLAIM = [
    re.compile(r"(?:استوردت|استوردنا|تم استيراد|imported|importing)\s+(?:مكتبة|المكتبة|الحزمة|الوحدة|library|package|module)?\s*"
               r"`?([A-Za-z_][\w.-]*)`?", re.I),
    re.compile(r"(?:مكتبة|المكتبة|الحزمة|library|package|module)\s+`?([A-Za-z_][\w.-]*)`?\s+(?:\S+\s+){0,3}?"
               r"(?:متوافقة|تعمل|مثبتة|مثبّتة|متاحة|compatible|works|working|installed|available)", re.I),
    re.compile(r"`?([A-Za-z_][\w.-]*)`?\s+(?:is\s+)?(?:installed|compatible|imports? (?:fine|ok|successfully))", re.I),
]
_LIB_STOP = {"the", "a", "an", "this", "that", "it", "all", "and", "is", "was", "code", "file", "test", "tests", "app"}
_EXEC_CLAIM = re.compile(r"(?:شغّلت|شغلت|شغّلنا|نفّذت|نفذت|نفّذنا|تم تشغيل|تم تنفيذ|\bran\b|\bexecuted\b|\brun\b the)\s+"
                         r"(?:\S+\s+){0,2}?(?:الكود|الشيفرة|السكربت|السكريبت|البرنامج|الاختبارات|الملف|code|script|program|tests|file)",
                         re.I)
_SEARCH_CLAIM = re.compile(r"بحثت|بحثنا|أجريت بحث|تم البحث|\bsearched\b|\bi looked up\b", re.I)
_SOURCE_TAG = re.compile(r"المصدر|مصدر|المرجع|وفق|بحسب|حسب|according|source|\bper\b", re.I)
_NUM = re.compile(r"(?<![\w.])\d{1,3}(?:[,\u066c ]\d{3})+(?:\.\d+)?(?![\w])|(?<![\w.])\d+(?:\.\d+)?(?![\w])")
_SUCCESS = re.compile(r"تم بنجاح|اكتمل بنجاح|اكتملت بنجاح|نجح التنفيذ|يعمل بشكل صحيح|يعمل بنجاح|كل شيء يعمل|بلا أخطاء|"
                      r"\bsuccessfully\b|\bworks correctly\b|\ball good\b|\bno errors\b", re.I)
_COMPUTED = re.compile(r"محسوب|تقدير|افتراض|=|calculated|estimate", re.I)
_AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")


def strip_code(text: str) -> str:
    """Code shown in an output is not a claim that anything ran: only the prose is audited."""
    return _INLINE_CODE_LINE.sub("", _FENCE.sub("\n", text or ""))


def _norm_path(p: str) -> str:
    p = p.strip().strip("`'\"").replace("\\", "/")
    for pre in ("/workspace/", "./"):
        if p.startswith(pre):
            p = p[len(pre):]
    return p.lower()


def _sentences(text: str) -> list[str]:
    out = []
    for line in text.splitlines():
        out += [s for s in re.split(r"(?<=[.!؟?؛;])\s+", line) if s.strip()]
    return out


_NO_FAIL = re.compile(r"(?:بدون|دون|بلا|لا|ولا|مع عدم وجود)\s+(?:أي\s+)?(?:أخطاء|خطأ|فشل|إخفاق)|\b(?:no|zero|0)\s+(?:failures?|errors?|failed)\b|"
                      r"\bwithout (?:any )?(?:failures?|errors?)\b|\b0 failed\b", re.I)


def _negated(s: str) -> bool:
    """A sentence that denies the action («لم أنشئ», «failed») is an admission, not a claim. «no failures» is not a denial."""
    return bool(_NEG.search(_NO_FAIL.sub(" ", s)))


def _num_value(s: str) -> float | None:
    try:
        return float(re.sub(r"[,\u066c ]", "", s.translate(_AR_DIGITS)))
    except ValueError:
        return None


class Evidence:
    """What the receipts prove, gathered once per audit."""

    def __init__(self, receipts, read_urls=()):
        self.receipts = [dict(r) for r in receipts or []]
        self.files, self.exec_text, self.read = set(), [], {u.rstrip("/.").lower() for u in read_urls or [] if u}
        self.tests, self.imports_ok, self.imports_failed, self.execs, self.searches = [], set(), set(), [], 0
        self.page_text: dict[str, str] = {}
        for r in self.receipts:
            f, tool = r.get("facts") or {}, r.get("tool")
            if r.get("kind") != "tool":
                continue
            for x in f.get("files") or []:
                self.files.add(_norm_path(x.get("path", "")))
            for p in f.get("workspace_files") or []:
                self.files.add(_norm_path(p))
            if tool in ("run_python", "run_shell"):
                self.execs.append(r)
                if f.get("ok"):
                    self.exec_text.append(r.get("output") or "")
                if f.get("tests"):
                    self.tests.append(r)
                self.imports_ok |= {m.lower() for m in f.get("imports_ok") or []}
                self.imports_failed |= {m.lower() for m in f.get("imports_failed") or []}
            if tool == "read_file" and f.get("ok"):
                for p in f.get("files_read") or []:
                    self.files.add(_norm_path(p))
            if tool in ("web_search", "research_sources"):
                self.searches += 1
            for u in f.get("urls") or []:
                key = u.rstrip("/.").lower()
                self.read.add(key)
                if tool in ("fetch_url", "world_bank"):  # the tool's output is the page (or the series) read
                    self.page_text[key] = r.get("output") or ""

    def has_file(self, path: str) -> bool:
        p = _norm_path(path)
        if p in self.files or any(f.endswith("/" + p) or p.endswith("/" + f) for f in self.files):
            return True
        base = p.rsplit("/", 1)[-1]
        return any(re.search(rf"(?<![\w.-]){re.escape(base)}(?![\w-])", t, re.I) for t in self.exec_text)

    def receipt_ids(self, pred) -> list[str]:
        return [r.get("id") for r in self.receipts if pred(r)][:5]


def _claim(kind: str, text: str, ok: bool, why: str = "", receipts=()) -> dict:
    return {"kind": kind, "claim": text.strip()[:200], "ok": ok, "why": why, "receipts": list(receipts)}


def _file_claims(prose: str, ev: Evidence) -> list[dict]:
    out, listing = [], False
    for line in prose.splitlines():
        if _FILES_HEAD.match(line):
            listing = True
            continue
        if listing and not re.match(r"^\s*(?:[-*•]|\d+[.)])\s+", line):
            listing = bool(not line.strip())
        sentences = [line] if listing else _sentences(line)
        for s in sentences:
            if not (listing or _FILE_VERB.search(s)) or _negated(s) or _FUTURE.search(s):
                continue
            for m in _PATH.finditer(s):
                path = m.group(1)
                if _URL.search(s) and path in s[s.find("http"):]:
                    continue  # part of a link, not a file
                ok = ev.has_file(path)
                ids = ev.receipt_ids(lambda r, p=_norm_path(path): any(_norm_path(x.get("path", "")) == p
                                                                       for x in (r.get("facts") or {}).get("files") or []))
                out.append(_claim("file", f"{path}: {s}", ok, "" if ok else
                                  f"ادعاء إنشاء الملف «{path}» بلا إيصال: لا كتابة له ولا ظهور في مخرجات تنفيذ أو قراءة", ids))
    return out


_SOFTWARE_TEST = re.compile(r"pytest|unittest|jest|vitest|mocha|\btests?\b|\btest suite\b|اختبارات الوحدة|الاختبارات الآلية", re.I)


def _test_claims(prose: str, ev: Evidence, code: bool = True) -> list[dict]:
    out = []
    last = ev.tests[-1] if ev.tests else None
    for s in _sentences(prose):
        if not (_TEST_WORD.search(s) and _TEST_PASS.search(s)) or _negated(s) or _FUTURE.search(s):
            continue
        if not code and not _SOFTWARE_TEST.search(s):
            continue  # «اجتاز المنتج اختبارات الجودة» in a market study is not a claim about software tests
        n = next((int(a or b) for a, b in _TEST_N.findall(s) if (a or b)), None)
        if last is None:
            out.append(_claim("tests", s, False, "ادعاء نجاح اختبارات ولا يوجد إيصال تشغيل اختبارات واحد في هذه المهمة"))
            continue
        t = last["facts"]["tests"]
        if t.get("failed") or t.get("errors"):
            out.append(_claim("tests", s, False, f"آخر تشغيل للاختبارات ({last.get('id')}): {t.get('passed')} نجح، "
                                                 f"{t.get('failed')} فشل، {t.get('errors')} خطأ — يناقض ادعاء النجاح", [last.get("id")]))
        elif not t.get("passed"):
            out.append(_claim("tests", s, False, f"آخر تشغيل للاختبارات ({last.get('id')}) لم ينجح فيه أي اختبار", [last.get("id")]))
        elif n is not None and n != t.get("passed"):
            out.append(_claim("tests", s, False, f"العدد المدّعى {n} لا يطابق الإيصال {last.get('id')}: {t.get('passed')} نجح",
                              [last.get("id")]))
        else:
            out.append(_claim("tests", s, True, "", [last.get("id")]))
    return out


def _lib_claims(prose: str, ev: Evidence) -> list[dict]:
    out, seen = [], set()
    for s in _sentences(prose):
        if _negated(s) or _FUTURE.search(s):
            continue
        for rx in _LIB_CLAIM:
            for m in rx.finditer(s):
                mod = m.group(1).strip("`.-").split(".")[0]
                key = mod.lower().replace("-", "_")
                if not mod or key in _LIB_STOP or key in seen or not re.match(r"[A-Za-z_]", mod):
                    continue
                seen.add(key)
                if key in ev.imports_failed or mod.lower() in ev.imports_failed:
                    ids = ev.receipt_ids(lambda r, k=key: k in [x.lower() for x in (r.get("facts") or {}).get("imports_failed") or []])
                    out.append(_claim("library", f"{mod}: {s}", False,
                                      f"الإيصال {', '.join(ids)} يثبت فشل استيراد «{mod}» (No module named) — يناقض الادعاء", ids))
                elif key in ev.imports_ok or mod.lower() in ev.imports_ok:
                    out.append(_claim("library", f"{mod}: {s}", True, "",
                                      ev.receipt_ids(lambda r, k=key: k in [x.lower() for x in (r.get("facts") or {}).get("imports_ok") or []])))
                else:
                    out.append(_claim("library", f"{mod}: {s}", False, f"ادعاء عن المكتبة «{mod}» بلا إيصال تنفيذ استوردها بنجاح"))
    return out


def _exec_claims(prose: str, ev: Evidence) -> list[dict]:
    out = []
    for s in _sentences(prose):
        if _EXEC_CLAIM.search(s) and not _negated(s) and not _FUTURE.search(s):
            ok = bool(ev.execs)
            out.append(_claim("exec", s, ok, "" if ok else "ادعاء تشغيل كود ولا يوجد إيصال تنفيذ في هذه المهمة",
                              [r.get("id") for r in ev.execs[-2:]]))
            break  # one finding is enough: the claim is about the task as a whole
    return out


def _search_claims(prose: str, ev: Evidence, run_ev: Evidence | None) -> list[dict]:
    for s in _sentences(prose):
        if _SEARCH_CLAIM.search(s) and not _negated(s) and not _FUTURE.search(s):
            ok = bool(ev.searches or ev.read or (run_ev and (run_ev.searches or run_ev.read)))
            return [_claim("search", s, ok, "" if ok else "ادعاء بحث ولا يوجد إيصال بحث أو صفحة مقروءة في التشغيل")]
    return []


def _url_claims(prose: str, ev: Evidence, run_ev: Evidence | None,
                saved: dict[str, str] | None = None) -> tuple[list[dict], list[str]]:
    out, warnings, seen = [], [], set()
    read = ev.read | (run_ev.read if run_ev else set())
    pages = {**(run_ev.page_text if run_ev else {}), **ev.page_text, **{_key(u): t for u, t in (saved or {}).items() if t}}
    for line in prose.splitlines():
        for raw in _URL.findall(line):
            u = raw.rstrip(".").rstrip("/").lower()
            if u in seen:
                continue
            seen.add(u)
            bare = re.sub(r"^\s*(?:[-*•]|\d+[.)])\s+", "", _URL.sub("", line))
            figures = [n for n in _NUM.findall(bare) if (_num_value(n) or 0) >= 10]
            sourced = bool(_SOURCE_TAG.search(line) or figures)
            # D-0067: a prefix matched any page under a read one (example.com read, example.com/fabricated passed) and
            # any host that starts the same (example.com.attacker.net). The link must be the page read, up to a fragment.
            known = u in read or u.split("#", 1)[0].rstrip("/") in read
            if not known:
                if sourced:
                    out.append(_claim("source", f"{raw}: {line}", False, f"الرابط {raw} مذكور كمصدر ولم يُقرأ في التشغيل (لا إيصال قراءة)"))
                else:
                    warnings.append(f"رابط لم يُقرأ: {raw}")
                continue
            if len(set(_URL.findall(line))) > 1 or _COMPUTED.search(line):
                continue  # several sources, or computed
            text = pages.get(u)
            if text is None:
                text = pages.get(u.split("#", 1)[0].rstrip("/"))
            if text is None:
                # review of #639 (C-1): a page read with no saved text (opened by the research manager, or a receipt
                # without output) let every figure attributed to it through unchecked; the comment said the evidence
                # ledger covered it, and nothing did. A figure is checked against text, or it is not supported.
                if figures:
                    out.append(_claim("figure", f"{raw}: {line}", False,
                                      f"الأرقام {', '.join(figures[:4])} منسوبة إلى {raw} ولا نص محفوظ لهذه الصفحة يُتحقق منه"))
                continue
            nums = figures
            # D-0068: «not in body» was a substring test: 201 was found in «2012», 99 in «1999». A figure is in the page
            # only as a whole number (same rule as the market figures, _in_text).
            missing = [n for n in nums if not _in_text(_plain_num(n.translate(_AR_DIGITS)), text)]
            if missing:
                out.append(_claim("figure", f"{raw}: {line}", False,
                                  f"الأرقام {', '.join(missing[:4])} منسوبة إلى {raw} ولا ترد في نص الصفحة المحفوظ في الإيصال"))
    return out, warnings


# Market facts (A3.2/A3.3): a market size, a market share or a market growth rate is a published fact, not an
# input the study may assume. Production runs b6634b2bb202 and a8a144dff191 carried such figures from search snippets
# or from nowhere, labelled «تقدير». A line (or table row) that states one passes only if
#   (1) it cites a page the run read, whose saved text is available here, and every market figure on the line is in
#       that text (a read link with no saved text proves nothing about the figure), or
#   (2) it shows an arithmetic expression that parses and evaluates to the result it states, every market figure on
#       the line is an input or the result of that expression, and the inputs are sourced: tagged «افتراض: …» or
#       «من المستخدم», or found in a cited read page. An «=» or «×» sign alone is not a calculation.
# A labelled estimate alone is not a source; «غير متاح» without a figure is the honest answer.
_MARKET = re.compile(r"حجم\s+(?:ال)?سوق|(?:ال)?حص(?:ة|ص|ته|تها)\s+(?:ال)?سوق(?:ية)?|حص(?:ة|ته|تها|ص|صها|صهم)\s+(?:\S+\s+){0,3}?السوقية|"
                     r"قيمة\s+(?:ال)?سوق|مبيعات\s+(?:ال)?سوق|نمو\s+(?:ال)?سوق|معدل\s+(?:ال)?نمو\s+(?:ال)?(?:سنوي\s+)?(?:ال)?مركب|"
                     r"\bCAGR\b|market\s+(?:size|share|value|growth)", re.I)
_MARKET_FIG = re.compile(r"(?<![\d,.\u066b\u066c])(\d(?:[\d,.\u066b\u066c]*\d)?)\s*(?:%|٪|مليار|مليون|ألف|الف|ريال|دولار|SAR|USD|billion|million|bn|m\b)", re.I)
_SCALE = {"مليار": 1e9, "billion": 1e9, "مليون": 1e6, "million": 1e6, "ألف": 1e3, "الف": 1e3}
_NUMTOK = r"\d[\d,]*(?:\.\d+)?(?:\s*(?:مليار|مليون|ألف|الف|billion|million|%|٪))?"
_OP = r"\s*[×x*÷/+\-]\s*"
# (?<![\d.,]) here and in _MARKET_FIG: an expression or figure starts where a number starts. Without it every position inside a long run of digits
# was a new start and the scan was quadratic (a 6400-digit line took 3 s of the event loop; D-0086)
_MAX_OPS = 64  # a longer chain is not a market calculation one can check by reading it (review of #641: 30 was refused at 20)
_EXPR = re.compile(rf"(?<![\d.,])((?:{_NUMTOK})(?:{_OP}(?:{_NUMTOK})){{1,{_MAX_OPS}}})\s*=\s*({_NUMTOK})", re.I)
_INPUT_TAG = re.compile(r"افتراض\s*[:：]|من\s+المستخدم", re.I)


def _key(u: str) -> str:
    return u.rstrip("/.").lower()


def _plain_num(x: str) -> str:
    return re.sub(r"[,\u066c\s]", "", x).replace("\u066b", ".")


def _tok_value(tok: str) -> tuple[float, str, float]:
    """(value, plain digits, half of the last displayed unit) of one number token, scale and percent applied."""
    m = re.match(r"(\d[\d,]*(?:\.\d+)?)\s*(\S+)?", tok.strip())
    digits = _plain_num(m.group(1))
    v = float(digits)
    unit = (m.group(2) or "").lower()
    k = 0.01 if unit in ("%", "٪") else _SCALE.get(unit, 1.0)
    dec = len(digits.split(".")[1]) if "." in digits else 0
    return v * k, digits, 0.5 * 10 ** (-dec) * k


# audit report 20 H-1 (D-0086): market arithmetic used to go through Python's evaluator; a number of 310+ digits became inf,
# whose repr is a NameError for eval, and failed the whole task. Now only int/float constants, + - * / and unary -
# are evaluated, with limits; anything else, or an inf/nan on the way, is «unverifiable», never an exception.
MAX_DIGITS = 30  # a written figure longer than this is not a market figure that can be checked
_MAX_DEPTH = 32
_MAX_EXPR = 4000
_BINOPS = {ast.Add: lambda a, b: a + b, ast.Sub: lambda a, b: a - b, ast.Mult: lambda a, b: a * b,
           ast.Div: lambda a, b: a / b}


def _too_long(digits: str) -> bool:
    return len(re.sub(r"\D", "", digits)) > MAX_DIGITS


def safe_arith(expr: str) -> float | None:
    """Value of a plain arithmetic expression, or None when it is anything else, exceeds a limit or is not finite."""
    if not isinstance(expr, str) or len(expr) > _MAX_EXPR:
        return None
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # «1e5x» and the like: a SyntaxWarning, then refused below
            tree = ast.parse(expr.strip(), mode="eval")
    except (SyntaxError, ValueError, MemoryError, RecursionError):
        return None

    def ev(n, depth):
        if depth > _MAX_DEPTH:
            return None
        if isinstance(n, ast.Constant) and type(n.value) in (int, float):
            if type(n.value) is int and len(str(abs(n.value))) > MAX_DIGITS:
                return None
            v = float(n.value)
        elif isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.USub):
            a = ev(n.operand, depth + 1)
            v = None if a is None else -a
        elif isinstance(n, ast.BinOp) and type(n.op) in _BINOPS:
            a = ev(n.left, depth + 1)
            b = None if a is None else ev(n.right, depth + 1)
            if b is None or (isinstance(n.op, ast.Div) and b == 0):
                return None
            v = _BINOPS[type(n.op)](a, b)
        else:
            return None
        return v if v is not None and math.isfinite(v) else None

    try:
        return ev(tree.body, 0)
    except (ArithmeticError, RecursionError, MemoryError):  # defensive: none is expected with float operands
        return None


def calculations(line: str) -> list[dict]:
    """Arithmetic expressions written as «a op b … = r» whose evaluation matches r (display rounding allowed).
    An expression that cannot be evaluated within the limits is returned with ok False and unverifiable True."""
    out = []
    for m in _EXPR.finditer(line):
        lhs, rhs = m.group(1), m.group(2)
        toks = re.findall(_NUMTOK, lhs, re.I)
        ops = re.findall(r"[×x*÷/+\-]", re.sub(_NUMTOK, " ", lhs, flags=re.I))
        if len(ops) != len(toks) - 1:
            continue
        vals = [_tok_value(t) for t in toks]
        res, rdig, half = _tok_value(rhs)
        bad = {"inputs": [v[1] for v in vals], "result": rdig, "ok": False, "unverifiable": True}
        if re.search(r"[×x*÷/+\-]\s*$", line[max(0, m.start() - 40):m.start()]):
            out.append(bad)  # the tail of a chain longer than _MAX_OPS operators
            continue
        if any(_too_long(v[1]) for v in vals) or _too_long(rdig) or not math.isfinite(res):
            out.append(bad)
            continue
        expr = "".join(f"({v[0]!r})" + ({"×": "*", "x": "*", "÷": "/"}.get(o, o) if i < len(ops) else "")
                       for i, (v, o) in enumerate(zip(vals, ops + [""])))
        if any(o in "÷/" and vals[i + 1][0] == 0 for i, o in enumerate(ops)):
            continue  # a division by zero is not a calculation (as before): the line is judged without it
        got = safe_arith(expr)
        if got is None:
            out.append(bad)
        elif abs(got - res) <= max(half, abs(res) * 1e-9) + 1e-12:
            out.append({"inputs": [v[1] for v in vals], "result": rdig, "ok": True})
    return out


def _in_text(num: str, text: str) -> bool:
    body = _plain_num((text or "").translate(_AR_DIGITS))
    return bool(re.search(rf"(?<![\d.]){re.escape(num)}(?![\d]|\.\d)", body))


def _market_claims(prose: str, read: set[str] | None = None, pages: dict[str, str] | None = None) -> list[dict]:
    read, pages = read or set(), pages or {}
    out, header = [], ""
    for line in prose.translate(_AR_DIGITS).splitlines():
        s = line.strip()
        if not s.startswith("|"):
            header = ""
        elif re.fullmatch(r"[\s|:\-]+", s):
            continue
        elif not header:
            header = s  # first row of a table: its column names give the rows their meaning
            if not _MARKET_FIG.search(s):
                continue
        if not s or s.startswith("#"):
            continue
        if not (_MARKET.search(s) or (s.startswith("|") and _MARKET.search(header))):
            continue
        bare = _URL.sub("", s)
        figs = list(dict.fromkeys(_plain_num(m.group(1)) for m in _MARKET_FIG.finditer(bare)))
        if not figs:
            continue
        cited = [_key(u) for u in _URL.findall(s)]
        texts = [pages[u] for u in cited if u in read and pages.get(u)]
        why = ""
        calcs = calculations(bare)
        if any(c.get("unverifiable") for c in calcs):
            c = _claim("market", s, False, f"رقم سوقي بحساب غير قابل للتحقق (رقم أطول من {MAX_DIGITS} خانة أو ناتج "
                                           f"غير منتهٍ أو تعبير خارج الحساب البسيط): «{s[:120]}» — اكتب الرقم كما في "
                                           "مصدره المقروء أو اكتب أنه غير متاح")
            c["unverifiable"] = True
            out.append(c)
            continue
        if calcs:
            covered = {x for c in calcs for x in c["inputs"] + [c["result"]]}
            inputs = [x for c in calcs for x in c["inputs"]]
            if not all(f in covered for f in figs):
                why = "رقم سوقي على السطر ليس من الحساب المكتوب"
            elif not (_INPUT_TAG.search(bare) or (texts and all(any(_in_text(i, t) for t in texts) for i in inputs))):
                why = "مدخلات الحساب بلا مصدر مقروء ولا وسم «افتراض:» أو «من المستخدم»"
            else:
                continue
        elif cited:
            if not texts:
                why = "الرابط المذكور لم يُقرأ في التشغيل أو لا يوجد نص محفوظ له يُتحقق منه الرقم"
            else:
                missing = [f for f in figs if not any(_in_text(f, t) for t in texts)]
                if not missing:
                    continue
                why = f"الأرقام {', '.join(missing[:4])} لا ترد في نص الصفحة المقروءة المذكورة"
        else:
            why = ("بلا رابط مصدر مقروء ولا حساب صحيح يوضحه" if not re.search(r"[=×÷]", bare)
                   else "علامة حساب بلا عملية صحيحة قابلة للتحقق")
        out.append(_claim("market", s, False, f"رقم سوقي (حجم سوق أو حصة سوقية أو نمو) {why}: «{s[:120]}» — "
                                             "اذكر المصدر المقروء أو اكتب أنه غير متاح"))
    return out


def unverifiable_audit(why: str, receipts=()) -> dict:
    """The Chief Auditor's result when the audit itself could not run: not a pass, and the claim says why."""
    c = _claim("audit", "", False, f"تدقيق السلسلة غير قابل للتحقق لهذا الجزء ({why[:160]})")
    c["unverifiable"] = True
    return {"level": "chief_auditor", "pass": False, "claims": [c], "unsupported": [c], "warnings": [],
            "receipts_seen": len(list(receipts or []))}


def audit(output: str, receipts, read_urls=(), run_receipts=None, run_read=(), code: bool | None = None,
          pages: dict[str, str] | None = None) -> dict:
    """Chief Auditor. receipts: this task's; run_receipts: the whole run's (for links and searches made by others).
    code: the work is software (a code-capable role, or code ran): library and execution claims are audited too.
    In a market study «مكتبة جرير متاحة» is a bookstore, not a Python library.
    pages: {url: saved text} of pages the research manager read, so market figures can be checked against them."""
    prose = strip_code(output)
    ev = Evidence(receipts, read_urls)
    run_ev = Evidence(run_receipts, run_read) if run_receipts is not None or run_read else None
    if code is None:
        code = bool(ev.execs or (run_ev and run_ev.execs))
    claims = _file_claims(prose, ev) + _test_claims(prose, ev, code) + _search_claims(prose, ev, run_ev)
    if code:
        claims += _lib_claims(prose, ev) + _exec_claims(prose, ev)
    urls, warnings = _url_claims(prose, ev, run_ev, pages)
    known = ev.read | (run_ev.read if run_ev else set()) | {_key(u) for u, t in (pages or {}).items() if t}
    texts = {**(run_ev.page_text if run_ev else {}), **ev.page_text,
             **{_key(u): t for u, t in (pages or {}).items() if t}}  # saved text of what the research manager read
    claims += urls + _market_claims(prose, known, texts)
    bad = [c for c in claims if not c["ok"]]
    return {"level": "chief_auditor", "pass": not bad, "claims": claims, "unsupported": bad, "warnings": warnings[:10],
            "receipts_seen": len(ev.receipts)}


def inspect(supervisor: dict, auditor: dict, receipts, chain_ok: bool = True, previous: list | None = None,
            output: str = "") -> dict:
    """Inspector General for one task. previous: auditor verdicts of earlier attempts of the same task."""
    violations, halt = [], False
    if not chain_ok:
        violations.append("سجل الإيصالات تالف (سلسلة التجزئة مكسورة): لا يمكن إثبات أي ادعاء")
        halt = True
    if supervisor.get("pass") and not auditor.get("pass"):
        violations.append("المشرف قبل ناتجًا فيه ادعاءات بلا إيصال؛ القبول ملغى")
    execs = [dict(r) for r in receipts or [] if r.get("tool") in ("run_python", "run_shell") and r.get("kind") == "tool"]
    if execs and not (execs[-1].get("facts") or {}).get("ok"):
        hits = [s for s in _sentences(strip_code(output)) if _SUCCESS.search(s) and not _negated(s)]
        if hits:
            violations.append(f"ادعاء نجاح «{hits[0][:120]}» وآخر تنفيذ ({execs[-1].get('id')}) فشل")
    now = {c["kind"] + ":" + c["claim"][:80] for c in auditor.get("unsupported") or []}
    if previous and now:
        before = {c["kind"] + ":" + c["claim"][:80] for c in (previous[-1] or {}).get("unsupported") or []}
        repeated = now & before
        if repeated:
            halt = True
            violations.append(f"تكرر الادعاء نفسه بلا إيصال في محاولتين متتاليتين ({len(repeated)}): أُوقفت المهمة")
    ok = not violations and bool(supervisor.get("pass")) and bool(auditor.get("pass"))
    return {"level": "inspector_general", "pass": ok, "violations": violations, "halt": halt}


def combine(v: dict, auditor: dict, inspector: dict, worker: dict | None = None) -> dict:
    """The verdict as the rest of the system reads it: pass only when every level passed."""
    supervisor = {"pass": bool(v.get("pass")), "score": v.get("score"), "issues": list(v.get("issues") or [])[:6]}
    chain = {"worker": worker or {}, "supervisor": supervisor,
             "chief_auditor": {k: auditor[k] for k in ("pass", "unsupported", "warnings", "receipts_seen")},
             "inspector_general": inspector, "claims_checked": len(auditor.get("claims") or [])}
    ok = supervisor["pass"] and auditor["pass"] and inspector["pass"]
    if ok:
        return {**v, "chain": chain}
    issues = [f"المدقق الرئيسي: {c['why']}" for c in auditor.get("unsupported") or []][:5] \
        + [f"المفتش العام: {x}" for x in inspector.get("violations") or []][:3]
    fix = ("أزل كل ادعاء لا يدعمه إيصال، أو نفّذ الفعل فعلًا بالأداة (write_file، run_python/run_shell للاختبارات والاستيراد، "
           "fetch_url للمصدر) ثم اذكر النتيجة كما ظهرت. ")
    return {**v, "pass": False, "score": min(float(v.get("score") or 0), 4.0) if issues else v.get("score"),
            "issues": issues + list(v.get("issues") or []), "fix": (fix if issues else "") + str(v.get("fix") or ""),
            "chain": chain, **({"halt": True} if inspector.get("halt") else {})}


def inspect_run(status: str, tasks: dict, verdict: dict, ledger_summary: dict) -> tuple[str, list[str]]:
    """Inspector General at the end of a run: 'done' only when every level of every task passed, the final
    answer passed, and the receipt chain is intact. Otherwise 'partial' with the reasons (never a silent pass)."""
    if status != "done":
        return status, []
    reasons = []
    if not ledger_summary.get("chain_ok", False):  # no summary is no evidence: fail closed
        reasons.append(f"سجل الإيصالات تالف عند الإيصال {ledger_summary.get('broken_at')}")
    for tid, t in tasks.items():
        if t.get("status") != "done":
            reasons.append(f"المهمة {tid} حالتها {t.get('status')}")
            continue
        last = next((a.get("verdict") for a in reversed(t.get("attempts") or []) if a.get("verdict")), None) or {}
        ch = last.get("chain")
        if not ch:
            if t.get("decompose"):  # delegated: judged by its own sub-tasks, which are in `tasks` and checked here
                subs = [s for s in tasks if str(s).startswith(f"{tid}.")]
                if not subs:  # e.g. resumed without its sub-team: nothing verified it
                    reasons.append(f"المهمة {tid} مفوضة لكن لا توجد مهام فرعية تحققت منها")
                continue
            reasons.append(f"المهمة {tid} انتهت دون سلسلة تحقق (لا مدقق رئيسي ولا مفتش عام)")
        elif not _levels_passed(ch, ("chief_auditor", "inspector_general")):
            reasons.append(f"المهمة {tid} لم تجتز المدقق الرئيسي أو المفتش العام")
    # The final answer is judged by the whole chain, fail closed: no chain, a missing level, a missing `pass`
    # key or any value other than True is a failure. Every level is consulted, the Inspector General included.
    ch = (verdict or {}).get("chain")
    if not isinstance(ch, dict) or not ch:
        reasons.append("الجواب النهائي انتهى دون سلسلة تحقق (لا مشرف ولا مدقق رئيسي ولا مفتش عام)")
    else:
        if not _levels_passed(ch, ("supervisor",)):
            reasons.append("الجواب النهائي لم يجتز المشرف")
        if not _levels_passed(ch, ("chief_auditor",)):
            reasons.append("الجواب النهائي فيه ادعاءات بلا إيصال أو لم يحكم عليه المدقق الرئيسي")
        if not _levels_passed(ch, ("inspector_general",)):
            reasons.append("الجواب النهائي لم يجتز المفتش العام")
    return ("partial", reasons) if reasons else ("done", [])


def _levels_passed(ch: dict, levels: tuple[str, ...]) -> bool:
    """True only when every named level is present and its `pass` is exactly True (fail closed)."""
    return all(isinstance(ch.get(k), dict) and ch[k].get("pass") is True for k in levels)


def failure_report(tasks: dict) -> list[dict]:
    """Every task that did not pass, with why (from its last chain verdict) and the receipts of its attempts:
    a failure is reported with its reasons and evidence, never as a bare «failed»."""
    out = []
    for tid, t in tasks.items():
        if t.get("status") == "done":
            continue
        last = next((a.get("verdict") for a in reversed(t.get("attempts") or []) if a.get("verdict")), None) or {}
        ch = last.get("chain") or {}
        reasons = [c.get("why") for c in (ch.get("chief_auditor") or {}).get("unsupported") or []] \
            + list((ch.get("inspector_general") or {}).get("violations") or [])
        if not reasons:
            reasons = [str(i) for i in last.get("issues") or []][:4] or [t.get("status") or "unknown"]
        out.append({"task": tid, "status": t.get("status"), "attempts": len(t.get("attempts") or []),
                    "reasons": reasons[:8], "receipts": list((ch.get("worker") or {}).get("receipts") or [])[-10:]})
    return out
