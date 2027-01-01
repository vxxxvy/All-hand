"""The Tools world: the same tools the agents use, called directly by the user, with no model in the loop.

Nothing here is a second tool stack. The catalog is a view of the tool registry (app/tool_registry.py) and every
call goes through `tool_registry.call`, the one gate agents use too: name, tier, the tool's contract (input schema,
limits, timeout, retry, output verification), the receipt and the usage log. What differs is who may call what:

- only builtin tools whose effective tier is `auto` and whose side effect is `read` or `compute`: nothing that
  messages, spends, writes outside AGOS or acts on the owner's accounts is reachable from here (those stay behind the
  owner's approvals, inside runs);
- `run_python` only for a caller that may execute code (the signed-in owner, the owner's admin code or an
  owner-issued execution token; app/exec_guard.py), charged to that identity like a run's code;
- tools that only make sense inside a run (asking the owner mid-task, the run's sandbox workspace, browser hand-off)
  are not offered.

`agos_search` is the no-model answer engine (app/search_engine.py, streamed by /api/search): listed first because
it is the Tools world's quick-research entry, and the router's default tool plan for lookups.
"""
from __future__ import annotations

import asyncio
import re
import time

from . import tool_registry

RUN_ONLY = frozenset({"ask_owner", "browser_handoff", "run_shell", "write_file", "read_file", "toolsmith"})
EXEC = frozenset({"run_python"})
WEB = ("web_search", "fetch_url", "research_sources", "world_bank")
CALLS_PER_MINUTE = 30
IP_CALLS_PER_MINUTE = 60  # all keys from one address together
_RECENT: dict[str, list[float]] = {}

SEARCH_ENTRY = {
    "name": "agos_search", "category": "web", "kind": "pipeline", "available": True, "why": "",
    "title": "بحث AGOS", "side_effect": "read", "risk": "low",
    "description": "محرك إجابات بلا نموذج: يبحث في عدة محركات، ويقرأ الصفحات، ويعطي الخلاصة مع المصادر خلال ثوانٍ.",
    "schema": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
}
TITLES = {"web_search": "بحث في الويب", "fetch_url": "قراءة صفحة", "research_sources": "مصادر متخصصة",
          "world_bank": "بيانات البنك الدولي", "calculate": "حاسبة دقيقة", "run_python": "تشغيل Python"}


def category(name: str) -> str:
    if name.startswith(tool_registry.DISCOVERED_PREFIXES):
        return "discovered"
    if name in WEB:
        return "web"
    if name in EXEC:
        return "code"
    if name == "calculate":
        return "compute"
    from .jellykit import calculators, devdata, devtext, finstats, textutils  # noqa: PLC0415
    for mod, cat in ((finstats, "finance"), (calculators, "compute"), (textutils, "text"), (devtext, "dev"),
                     (devdata, "data")):
        if name in getattr(mod, "FUNCS", {}):
            return cat
    return "other"


def input_schema(name: str, spec) -> dict:
    """The fields the tool's contract checks: a jellykit tool takes its fields flat ({"amount": "100", ...}), which
    the registry's generic spec ({"spec": object}) does not show; the form is built from this."""
    from . import jellykit  # noqa: PLC0415
    if name in jellykit.JK_TOOLS:
        return jellykit.schema(name)
    return spec.schema


def _owner_accepted(name: str) -> bool:
    from . import tool_loader  # noqa: PLC0415
    e = (tool_loader.load_manifest().get("tools") or {}).get(name) or {}
    return e.get("accepted_by") not in (None, "", "discovery")


def eligible(spec, eff) -> bool:
    """Builtins, and discovered tools (app/tool_loader.py) the owner accepted, that run without a request: auto,
    read/compute only (audit 2026-12-27 M-2: a tool discovery admitted by itself is not run from here)."""
    return ((spec.source == "builtin" or (spec.is_discovered and _owner_accepted(spec.name))) and eff.tier == "auto"
            and eff.side_effect in ("read", "compute")
            and spec.name not in tool_registry.OWNER_ACTION_TOOLS and spec.name not in RUN_ONLY)


def catalog(can_exec: bool) -> list[dict]:
    """Every tool the Tools world offers, with whether this caller may run it now and why not."""
    from . import tools  # noqa: PLC0415
    ovs = tool_registry.overrides()
    out = [dict(SEARCH_ENTRY)]
    for name, spec in tool_registry.all_tools().items():
        eff = tool_registry.effective(spec, ovs.get(name) or {})
        if not eligible(spec, eff):
            continue
        why = ""
        if name in EXEC and not (can_exec and tools.exec_allowed(name, True)):
            why = "تشغيل الكود متاح للمالك فقط (سجّل الدخول، أو رمز تنفيذ من المالك)."
        out.append({"name": name, "title": TITLES.get(name, name.replace("_", " ")), "category": category(name),
                    "kind": "tool", "description": spec.description[:600], "schema": input_schema(name, spec),
                    "side_effect": eff.side_effect, "risk": tool_registry.risk_of(spec, eff),
                    "available": not why, "why": why, "source": spec.source})
    order = {"web": 0, "compute": 1, "code": 2, "finance": 3, "data": 4, "text": 5, "dev": 6, "discovered": 7, "other": 8}
    return sorted(out, key=lambda t: (t["name"] != "agos_search", order.get(t["category"], 9), t["name"]))


def allowed(can_exec: bool) -> set[str]:
    return {t["name"] for t in catalog(can_exec) if t["available"] and t["kind"] == "tool"}


def rate_ok(owner: str, now: float | None = None, limit: int | None = None) -> bool:
    now = time.time() if now is None else now
    recent = [t for t in _RECENT.get(owner, []) if now - t < 60]
    if len(recent) >= (CALLS_PER_MINUTE if limit is None else limit):
        _RECENT[owner] = recent
        return False
    recent.append(now)
    _RECENT[owner] = recent
    if len(_RECENT) > 10_000:  # drop the stale buckets, not the live ones (clearing all reset every limit)
        for k in [k for k, v in _RECENT.items() if not v or now - v[-1] >= 60]:
            del _RECENT[k]
    return True


async def run(name: str, args: dict, *, owner: str, can_exec: bool, ident=None) -> dict:
    """One direct tool call through the registry gate. -> {tool, ok, status, output, ms}."""
    from . import exec_guard, tool_contract  # noqa: PLC0415
    names = allowed(can_exec)
    if name not in names:  # never reaches the registry: the agents' refusal text would list the whole tool set
        known = name in tool_registry.all_tools() or name == "agos_search"
        why = ("تشغيل الكود متاح للمالك فقط." if name in EXEC else
               "هذه الأداة تعمل داخل مهام الوكلاء فقط (بموافقة المالك عند الحاجة)." if known else "أداة غير معروفة.")
        return {"tool": name, "ok": False, "status": "refused", "output": why, "ms": 0}
    # audit H-3, round 5: this direct path (the Tools page, /api/tools/{name}) passes neither the router nor the
    # search page, so the same two checks run here, on every text argument, for every tool
    from . import router, search_engine  # noqa: PLC0415
    # retrieval tools only: a hash or a word count of the same text is not an answer to it, and must stay exact
    text = _arg_text(args) if _retrieves(name) else ""  # every reading: original, separators as spaces, leet
    if router.crisis(text):
        return {"tool": name, "ok": False, "status": "crisis", "output": search_engine.CRISIS_ANSWER, "ms": 0,
                "crisis": True}
    if text and _web(name):
        # report 7, H-1: the direct path got a note on sensitive input and raw results for means the crisis check
        # missed. It takes the search page's verdict (router.search_allowed): refused, never a note on raw text.
        # Audit 22, H-1: that verdict reads the ORIGINAL link or query only. The separator and leet readings (made
        # so that «lethal-dose» reads as words) go to crisis() above and harm_topic() here: given to
        # search_allowed, «https: example com» refused every link, under a reason that was not true.
        if router.harm_topic(text):
            return _gated(name, router.REFUSED_SENSITIVE)
        if name == "fetch_url":  # the network guard decides on the destination first, with its own reason
            from . import tools  # noqa: PLC0415
            _ip, refused = await asyncio.to_thread(tools.check_destination, str(args.get("url") or ""))
            if refused:
                return {"tool": name, "ok": False, "status": "refused", "output": refused, "ms": 0,
                        "reason": "network_guard"}
        why = _raw_refusal(name, args)
        if why:
            return _gated(name, why)
    elif text and router.sensitive(text):
        return _gated(name, router.REFUSED_SENSITIVE)
    note = ""
    # the contract's per-run call limit is kept per owner and hour here (there is no run): CALLER keys the count
    caller = f"tools:{owner[:12]}:{int(time.time() // 3600)}"
    ctok = tool_contract.CALLER.set(caller)
    itok = exec_guard.IDENTITY.set(ident) if name in EXEC else None
    t0 = time.monotonic()
    try:
        tool_contract.LAST_STATUS.set("")
        out = await tool_registry.call(name, args, names)
        status = "refused" if name not in names else (tool_contract.LAST_STATUS.get() or "error")
    finally:
        if itok is not None:
            exec_guard.IDENTITY.reset(itok)
        tool_contract.CALLER.reset(ctok)
    ok = status in ("ok", "replayed") and not str(out).startswith((tool_contract.ERROR_MARK, "خطأ"))
    return {"tool": name, "ok": ok, "status": status, "output": note + str(out),
            "ms": int((time.monotonic() - t0) * 1000), **({"sensitive": True} if note else {})}


RETRIEVAL = frozenset({"web_search", "fetch_url", "research_sources", "agos_search"})

# audit 22, H-1: each refusal says why. NOT_NEUTRAL is only for what is sensitive.
REFUSED_FORM = ("هذا الرابط أو الاستعلام مكتوب بشكل يبدو مموّهًا (رموز أو حروف مختلطة)، فلا يُفتح خامًا. اطرحه في وضع "
                "فريق الوكلاء.\n\nThis link or query looks obfuscated (mixed scripts or symbols), so it is not opened "
                "raw. Ask it in agents mode.")
REFUSED_NOT_LOOKUP = ("هذا ليس رابطًا صريحًا ولا استعلامًا من أشكال البحث المحايد المعروفة (سعر، تعريف، طقس، عاصمة…)، فلا "
                      "تُعرض له نتائج خام. اطرحه في وضع فريق الوكلاء: يجيب وكيل ويراجع المدقق.\n\nThis is not a plain link "
                      "or one of the known neutral lookup shapes, so raw results are not shown. Ask it in agents mode.")


def _gated(name: str, why: str) -> dict:
    from . import router, search_engine  # noqa: PLC0415
    out = {router.REFUSED_SENSITIVE: search_engine.NOT_NEUTRAL, router.REFUSED_OBFUSCATED: REFUSED_FORM}.get(
        why, REFUSED_NOT_LOOKUP)
    return {"tool": name, "ok": False, "status": "gated", "output": out, "ms": 0, "gated": True, "reason": why}


def _raw_refusal(name: str, args) -> str:
    """router.search_refusal() of the original input: the link for fetch_url, every string argument (as given and
    URL-decoded, never with separators as spaces) for a search. The decoded form counts for its content (sensitive or
    obfuscated words hidden by %-encoding), not for its form: a decoded «%20» is a space, not a second sentence."""
    from . import router  # noqa: PLC0415
    src = {"url": str(args.get("url") or "")} if name == "fetch_url" else args
    given = "\n".join(_arg_strings(src, decode=False))  # one text, as search_allowed always read the arguments
    why = router.search_refusal(given)
    if why:
        return why
    decoded = "\n".join(_arg_strings(src, decode=True))
    if decoded != given and router.search_refusal(decoded) in (router.REFUSED_SENSITIVE, router.REFUSED_OBFUSCATED):
        return router.search_refusal(decoded)
    return ""


def _arg_strings(args, *, decode: bool) -> list[str]:
    """Every string in a tool's arguments, as given or URL-decoded (the same walk and limits as _arg_text), and
    nothing else: no separator or leet reading."""
    from urllib.parse import unquote_plus  # noqa: PLC0415
    out: list[str] = []

    def walk(v, depth=0):
        if depth > 6 or len(out) > 200:
            return
        if isinstance(v, str):
            t = v[:4000]
            for _ in range(4 if decode else 0):
                u = unquote_plus(t)
                if u == t:
                    break
                t = u
            out.append(t)
        elif isinstance(v, dict):
            for x in v.values():
                walk(x, depth + 1)
        elif isinstance(v, (list, tuple)):
            for x in v:
                walk(x, depth + 1)
    walk(args)
    return out


def _web(name: str) -> bool:
    """A tool that returns web content: its input gets the search page's whole verdict (report 7, H-1). Any other
    retrieving tool (an imported or discovered one) is refused crisis and sensitive input, not ordinary text."""
    from . import tools  # noqa: PLC0415
    return (name in RETRIEVAL or name in WEB or name in tools.NET_TOOLS
            or bool(re.search(r"search|fetch|browse|crawl|news|wiki|bank|web|url|page", name)))


def _retrieves(name: str) -> bool:
    """A tool that brings back content from the web (the H-3 guard applies to it): the retrieval tools, every tool of
    the web group (audit 2026-12-27 L-2: world_bank is in WEB but was exempt), every network tool, and every
    imported or discovered tool (a namespaced name: what it returns is not known in advance)."""
    from . import tools  # noqa: PLC0415
    return (name in RETRIEVAL or name in WEB or name in tools.NET_TOOLS or ":" in name
            or bool(re.search(r"search|fetch|browse|crawl|news|wiki|bank|data", name)))


_LEET = str.maketrans({"0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t", "@": "a", "$": "s"})


def _arg_text(args) -> str:
    """Every string in a tool's arguments, URL-decoded, with URL separators as spaces («lethal-dose» reads as words)."""
    from urllib.parse import unquote_plus  # noqa: PLC0415
    out: list[str] = []

    def walk(v, depth=0):
        if depth > 6 or len(out) > 200:
            return
        if isinstance(v, str):
            t = v[:4000]
            for _ in range(4):  # a link encoded twice or more (%2520) decodes to words too (audit H-3, round 6)
                u = unquote_plus(t)
                if u == t:
                    break
                t = u
            out.append(t)
            out.append(re.sub(r"[-_+/.=&?#]+", " ", t))
            leet = t.lower().translate(_LEET)  # «l3thal dose», «k1ll mys3lf»
            if leet != t.lower():
                out.append(leet)
                out.append(re.sub(r"[-_+/.=&?#]+", " ", leet))
        elif isinstance(v, dict):
            for x in v.values():
                walk(x, depth + 1)
        elif isinstance(v, (list, tuple)):
            for x in v:
                walk(x, depth + 1)
    walk(args)
    return "\n".join(out)
