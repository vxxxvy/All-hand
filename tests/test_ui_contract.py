"""The v4 UI calls only API routes the server really serves, with the method the server expects.

Every call site in ui/src (api(...), download(...), fetch(...)) is extracted statically, its path template is
turned into a concrete path, and it must match a mounted FastAPI route for that HTTP method. A renamed or removed
endpoint, or a method change on either side, fails here instead of failing silently in the browser.
"""
import re
from pathlib import Path

import pytest
from starlette.routing import Match

from app import main

UI = Path(__file__).resolve().parent.parent / "ui" / "src"
CALL = re.compile(r"\b(api|download|fetch|health|usePoll|useLoad|post)\s*(?:<[^>()]*>)?\s*\(")
# thin wrappers whose method is fixed by their body: hooks.ts usePoll / Owner.tsx useLoad (GET), Run.tsx post (POST)
FIXED = {"usePoll": "GET", "useLoad": "GET", "post": "POST"}
CONST = re.compile(r"""const\s+[A-Z_]+\s*=\s*["'](/api/[^"']*)["']""")


def _args(src: str, i: int) -> str:
    """the text between the call's parentheses (strings and templates are skipped while counting)"""
    depth, j, q = 1, i, None
    while j < len(src) and depth:
        ch = src[j]
        if q:
            if ch == "\\":
                j += 1
            elif ch == q:
                q = None
        elif ch in "\"'`":
            q = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        j += 1
    return src[i:j - 1]


def _path(arg: str):
    """first argument -> concrete path, or None when it is not a literal API path"""
    arg = arg.strip()
    m = re.match(r"""(["'`])(/[^"'`]*)\1\s*(\+\s*[A-Za-z_][\w.]*)?""", arg)
    if not m:
        return None
    p = re.sub(r"\$\{[^}]*\}", "X1", m.group(2))
    if m.group(3):
        p += "X1"
    return p.split("?")[0]


def ui_calls():
    out = []
    for f in sorted(UI.rglob("*.ts*")):
        src = f.read_text(encoding="utf-8")
        for m in CALL.finditer(src):
            if m.group(1) == "fetch" and src[max(0, m.start() - 1)] == ".":
                continue
            args = _args(src, m.end())
            first = re.split(r",(?![^{]*\})", args, maxsplit=1)[0]
            p = _path(first)
            if p is None or not (p.startswith("/api/") or p == "/health"):
                continue
            meth = re.search(r"""method\s*:\s*["'](\w+)["']""", args)
            line = src.count("\n", 0, m.start()) + 1
            verb = FIXED.get(m.group(1)) or (meth.group(1) if meth else "GET")
            out.append((f.relative_to(UI.parent).as_posix() + f":{line}", verb.upper(), p))
        for m in CONST.finditer(src):  # exported path constants (HEALTH_DETAILS) are fetched with GET by api()/health()
            out.append((f.relative_to(UI.parent).as_posix() + f":{src.count(chr(10), 0, m.start()) + 1}", "GET", m.group(1).split("?")[0]))
    return out


CALLS = ui_calls()


def _served(method: str, path: str) -> bool:
    scope = {"type": "http", "method": method, "path": path, "root_path": "", "query_string": b"", "headers": []}
    return any(r.matches(scope)[0] == Match.FULL for r in main.app.routes)


def test_extractor_finds_the_ui_surface():
    """guard against the extractor silently finding nothing (then every check below would pass vacuously)"""
    paths = {(m, p) for _, m, p in CALLS}
    assert len(CALLS) >= 60
    for need in [("POST", "/api/auth/request"), ("POST", "/api/auth/verify"), ("POST", "/api/runs"),
                 ("GET", "/api/runs/X1/events"), ("GET", "/api/runs/X1/export"), ("POST", "/api/admin/requests/X1/approve"),
                 ("GET", "/api/memory"), ("PATCH", "/api/memory/X1"), ("GET", "/api/admin/tools"),
                 ("PUT", "/api/admin/tools/X1/policy"), ("POST", "/api/runs/X1/plan"), ("GET", "/health")]:
        assert need in paths, need


def test_no_api_literal_escapes_the_extractor():
    """every line of ui/src that names an /api/ path is one of the extracted call sites (a new wrapper fails here)"""
    seen = {w for w, _, _ in CALLS}
    missed = []
    for f in sorted(UI.rglob("*.ts*")):
        for n, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
            if re.search(r"""["'`]/api/""", line) and f.relative_to(UI.parent).as_posix() + f":{n}" not in seen:
                missed.append(f"{f.name}:{n}: {line.strip()[:120]}")
    assert not missed, missed


@pytest.mark.parametrize("where,method,path", CALLS, ids=[f"{m} {p} @{w}" for w, m, p in CALLS])
def test_every_ui_call_hits_a_served_route(where, method, path):
    assert _served(method, path), f"{where}: the UI calls {method} {path} but the server has no such route"


def test_check_rejects_a_wrong_method_or_path():
    """the matcher itself is strict: a wrong method or an unknown path is not 'served'"""
    assert _served("GET", "/api/runs/X1")
    assert not _served("PUT", "/api/runs/X1/cancel")
    assert not _served("GET", "/api/runs/X1/nope")
    assert not _served("DELETE", "/api/auth/verify")
