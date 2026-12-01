"""Deterministic gates around every tool call (docs/architecture/VERIFICATION_CHAIN.md, section 2).

pre_tool(): explicit rules on the input, checked before anything runs. No model is asked.
post_tool(): facts read from the output with regular expressions (file written, exit code, test summary,
imports, page read). These facts are what the Chief Auditor matches an agent's claims against.
"""
from __future__ import annotations

import json
import re
from urllib.parse import urlparse

MAX_INPUT = 2_000_000
MAX_CODE = 100_000
MAX_CALC = 20_000
MAX_PATH = 240
_CTRL = re.compile(r"[\x00-\x1f\x7f]")


def _arg(args, *keys):
    if isinstance(args, dict):
        for k in keys:
            if args.get(k) is not None:
                return args[k]
        if len(args) == 1:
            return next(iter(args.values()))
        return None
    return args


def _file_spec(args) -> tuple[str | None, str]:
    d = args
    if isinstance(args, str):
        try:
            d = json.loads(args)
        except ValueError:
            return (None, "") if args.strip().startswith("{") else (args, "")
    if isinstance(d, dict):
        p = d.get("path")
        if p is None and "content" not in d and len(d) == 1:
            p = next(iter(d.values()))
        return (str(p) if p is not None else None), str(d.get("content") or "")
    return None, ""


def check_path(path: str | None) -> str | None:
    if not path or not isinstance(path, str) or not path.strip():
        return "المسار فارغ"
    p = path.strip()
    if len(p) > MAX_PATH:
        return f"المسار أطول من {MAX_PATH} حرفًا"
    if _CTRL.search(p):
        return "المسار فيه محارف تحكم"
    if p.startswith(("/", "~", "\\")) or re.match(r"^[A-Za-z]:[\\/]", p):
        if not p.startswith("/workspace/"):
            return "المسار مطلق؛ المسموح مسار نسبي داخل مساحة العمل"
    if ".." in re.split(r"[\\/]+", p):
        return "المسار يخرج من مساحة العمل (..)"
    return None


def pre_tool(name: str, args) -> tuple[bool, str]:
    """(True, "") to run the tool; (False, reason) to refuse it before anything runs."""
    try:
        size = len(json.dumps(args, ensure_ascii=False, default=str))
    except (TypeError, ValueError):
        return False, "المدخل غير قابل للتسلسل JSON"
    if size > MAX_INPUT:
        return False, f"المدخل أكبر من {MAX_INPUT} بايت"
    if name in ("write_file", "read_file"):
        path, content = _file_spec(args)
        why = check_path(path)
        if why:
            return False, why
        if name == "write_file" and len(content.encode("utf-8", "replace")) > MAX_INPUT:
            return False, "محتوى الملف أكبر من 2MB"
        return True, ""
    if name == "fetch_url":
        url = str(_arg(args, "url") or "").strip()
        u = urlparse(url)
        if u.scheme not in ("http", "https") or not u.netloc or _CTRL.search(url) or " " in url:
            return False, "الرابط غير صالح (المسموح http أو https فقط)"
        return True, ""
    if name in ("web_search", "research_sources"):
        q = str(_arg(args, "query", "q") or "").strip()
        if not 1 <= len(q) <= 400:
            return False, "الاستعلام فارغ أو أطول من 400 حرف"
        return True, ""
    if name in ("run_python", "run_shell"):
        code = str(_arg(args, "code", "script") or "")
        if not code.strip():
            return False, "لا يوجد كود"
        if len(code) > MAX_CODE:
            return False, f"الكود أطول من {MAX_CODE} حرف"
        return True, ""
    if name == "calculate":
        prog = str(_arg(args, "program", "expr", "expression") or "")
        if not prog.strip():
            return False, "لا يوجد برنامج حساب"
        if len(prog) > MAX_CALC:
            return False, f"برنامج الحساب أطول من {MAX_CALC} حرف"
    return True, ""


_EXIT = re.compile(r"^exit=(-?\d+)", re.M)
_WROTE = re.compile(r"^كُتب (.+?) \((\d+) B\)\.", re.M)
_WS_FILE = re.compile(r"^(\S[^\n]*?) \((\d+) B\)$", re.M)
_PYTEST = re.compile(r"=+ (?P<body>[^=\n]*\b(?:passed|failed|error|errors|no tests ran)\b[^=\n]*) =+", re.I)
_PYTEST_Q = re.compile(r"^(?P<body>(?:\d+ (?:passed|failed|errors?|skipped|xfailed|xpassed|warnings?|deselected)"
                       r"(?:, )?)+)(?: in [\d.]+s)?\s*$", re.M | re.I)
_COUNT = re.compile(r"(\d+) (passed|failed|errors?|skipped)", re.I)
_UNITTEST = re.compile(r"^Ran (\d+) tests? in [\d.]+s\s*\n+\s*(OK|FAILED \(([^)]*)\))", re.M)
_NO_MODULE = re.compile(r"(?:ModuleNotFoundError|ImportError): No module named '([\w.]+)'")
_IMPORT = re.compile(r"^\s*(?:import\s+([\w.]+(?:\s*,\s*[\w.]+)*)|from\s+([\w.]+)\s+import\b)", re.M)
_URL = re.compile(r"https?://[^\s)\]>»\"'|،,]+")


def tests_of(text: str) -> dict | None:
    """The last test-run summary in an output (pytest or unittest), or None if no test ran."""
    found = None
    for m in list(_PYTEST.finditer(text)) + list(_PYTEST_Q.finditer(text)):
        body = m.group("body")
        c = {"passed": 0, "failed": 0, "errors": 0, "skipped": 0}
        for n, kind in _COUNT.findall(body):
            k = kind.lower()
            c["errors" if k.startswith("error") else k] += int(n)
        if "no tests ran" in body.lower() or any(c.values()):
            found = (m.end(), c)
    for m in _UNITTEST.finditer(text):
        total, status, detail = int(m.group(1)), m.group(2), m.group(3) or ""
        f = sum(int(x) for x in re.findall(r"failures=(\d+)", detail))
        e = sum(int(x) for x in re.findall(r"errors=(\d+)", detail))
        if found is None or m.end() > found[0]:
            found = (m.end(), {"passed": total - f - e, "failed": f, "errors": e, "skipped": 0})
    return dict(found[1], runner="pytest/unittest") if found else None


def modules_in(code: str) -> list[str]:
    out = []
    for a, b in _IMPORT.findall(code or ""):
        for name in (a.split(",") if a else [b]):
            top = name.strip().split(".")[0]
            if top and top not in out:
                out.append(top)
    return out


def post_tool(name: str, args, result: str) -> dict:
    """Facts the output proves. ok is False for an error, a refused call or a non-zero exit."""
    text = result or ""
    facts: dict = {"ok": bool(text.strip()) and not text.lstrip().startswith(("خطأ", "Error", "بانتظار موافقة"))}
    if name == "write_file":
        m = _WROTE.search(text)
        if m:
            facts["files"] = [{"path": m.group(1).strip(), "bytes": int(m.group(2))}]
        else:
            facts["ok"] = False
    if name in ("run_python", "run_shell"):
        m = _EXIT.search(text)
        facts["exit"] = int(m.group(1)) if m else None
        if facts["exit"] not in (0, None) or "تجاوز الحد الزمني" in text:
            facts["ok"] = False
        if facts["exit"] is None and facts["ok"] and not text.startswith("exit="):
            facts["ok"] = False  # no exit line: the tool did not run the code (refused, sandbox off)
        t = tests_of(text)
        if t:
            facts["tests"] = t
        code = str(_arg(args, "code", "script") or "")
        wanted = modules_in(code) if name == "run_python" else []
        missing = sorted(set(_NO_MODULE.findall(text)))
        if wanted or missing:
            failed = sorted({m.split(".")[0] for m in missing})
            facts["imports_failed"] = failed
            facts["imports_ok"] = [m for m in wanted if m not in failed] if facts.get("exit") == 0 else []
        ws = text.split("--- ملفات مساحة العمل ---", 1)
        if len(ws) == 2:
            facts["workspace_files"] = [p.strip() for p, _ in _WS_FILE.findall(ws[1])][:50]
    if name == "read_file" and facts["ok"]:
        path, _ = _file_spec(args)
        facts["files_read"] = [path] if path else []
    if name == "fetch_url":
        url = str(_arg(args, "url") or "").strip()
        facts["urls"] = [url] if facts["ok"] and url else []
    if name in ("web_search", "research_sources"):
        facts["results"] = len(set(_URL.findall(text)))
    return facts
