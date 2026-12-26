"""Final review of a report longer than one reviewer request can hold.

Production run b6634b2bb202: the report was about 23k characters, the free model takes about 16k per request, so the
single final reviewer saw a clipped middle and judged the report "cut off" (2/10). Clipping hides content from the
judge; a looser judge is not the fix.

This module keeps the standard and changes only what the judge can see:
1. The report is split at its own section boundaries into parts that each fit one request (a section longer than a
   part is split between paragraphs, never inside a table row).
2. Every part is reviewed by the same verifier with the same pass rule (score >= 7, no material issue), with the full
   context of the report: the user's request, a map of all sections and their review status, and the executive
   summary as written.
3. An integrated review then judges the report as a whole from the full summary, each section's figures and source
   counts, and every part's verdict: does it answer the request, do the same figures agree across sections, does a
   conclusion rest on a section that failed review.
4. The report passes only if every part and the integrated review pass. Its score is the lowest of them.

Parts are cached by their own content, so after a revision only changed parts and the integrated review run again.
"""
from __future__ import annotations

import re
from typing import Awaitable, Callable

from . import report as report_mod

PART_NOTE = (
    "مراجعة على أجزاء: هذا الجواب تقرير نهائي طويل لا يتسع له طلب مراجعة واحد، فقُسّم عند حدود أقسامه. "
    "أنت تراجع الجزء {k} من {n} بالمعايير نفسها كاملة.\n"
    "سياق التقرير كله:\n{map}\n\nالملخص التنفيذي كما ورد في التقرير:\n{summary}\n\n"
    "قيّم هذا الجزء: صحة أرقامه وحساباته، ووسوم مصادره، وخلوه من الاختلاق، واتساقه مع الملخص ومع خريطة التقرير. "
    "لا تعدّ غياب ما يقع في أجزاء أخرى من التقرير نقصًا، ولا تعدّ بداية الجزء أو نهايته عند حدود قسم انقطاعًا؛ "
    "اكتمال التقرير كله يُحكم عليه في المراجعة المتكاملة، وانقطاع النص الفعلي يفحصه النظام آليًا على التقرير كاملًا."
)
PART_ACCEPT = "هذا الجزء صحيح الحساب، موثق بوسوم مصادره، متسق مع بقية التقرير، بلا ادعاءات مختلقة"

WHOLE_NOTE = (
    "مراجعة متكاملة: روجع كل جزء من نص هذا التقرير كاملًا في مراجعات منفصلة بالمعايير نفسها، وأحكامها مرفقة. "
    "الناتج أدناه عرض متكامل للتقرير: الملخص التنفيذي كاملًا، ولكل قسم حالته وأسطره التي فيها أرقام وعدد روابطه "
    "المقروءة وغير المقروءة وحكم مراجعة جزئه. أصدر حكمًا نهائيًا واحدًا على التقرير كله: هل يجيب عن طلب المستخدم "
    "كاملًا؟ هل الأرقام نفسها متسقة بين الأقسام (قارن كل رقم يتكرر)؟ هل يُبنى استنتاج أو توصية حاسمة على قسم لم "
    "يجتز المراجعة؟ هل الملخص أمين لما في الأقسام؟ هذا العرض مختصر عمدًا، فلا تحكم بأن التقرير مقطوع بسبب الاختصار؛ "
    "إن أشار حكم جزء إلى انقطاع فعلي فاعتمده."
)

DIGIT = re.compile(r"[0-9\u0660-\u0669]")


def render(sec: dict) -> str:
    return report_mod.assemble([sec])


def _split_long(text: str, budget: int) -> list[str]:
    """Split one section between paragraphs; a paragraph (or table) longer than the budget is split between lines."""
    out, cur = [], ""
    for para in re.split(r"(\n\s*\n)", text):
        if len(cur) + len(para) <= budget:
            cur += para
            continue
        if cur.strip():
            out.append(cur)
        cur = ""
        while len(para) > budget:
            cut = para.rfind("\n", 0, budget)
            cut = cut if cut > budget // 3 else budget
            out.append(para[:cut])
            para = para[cut:]
        cur = para
    if cur.strip():
        out.append(cur)
    return out


def split(secs: list[dict], budget: int) -> list[dict]:
    """Consecutive sections grouped into parts of at most `budget` characters each."""
    parts: list[dict] = []
    cur = {"ids": [], "titles": [], "text": ""}

    def flush():
        if cur["text"].strip():
            parts.append(dict(cur))
        cur.update(ids=[], titles=[], text="")

    for s in secs:
        t = render(s)
        if len(t) > budget:
            flush()
            pieces = _split_long(t, budget)
            for i, p in enumerate(pieces):
                tail = f" (الجزء {i + 1} من {len(pieces)} من هذا القسم)" if len(pieces) > 1 else ""
                parts.append({"ids": [s["id"]], "titles": [s.get("title", s["id"]) + tail], "text": p})
            continue
        if len(cur["text"]) + len(t) + 2 > budget:
            flush()
        cur["ids"].append(s["id"])
        cur["titles"].append(s.get("title", s["id"]))
        cur["text"] += ("\n\n" if cur["text"] else "") + t
    flush()
    n = len(parts)
    for k, p in enumerate(parts, 1):
        p["k"], p["n"] = k, n
    return parts


def _status(s: dict) -> str:
    if s.get("kind") != "task":
        return "يكتبه النظام" if s.get("by") == "code" else "ملخص"
    return "اجتاز المراجعة" if s.get("status") == "verified" else "لم يجتز المراجعة"


def report_map(secs: list[dict]) -> str:
    # titles and review status only: a revised section must not invalidate the cached review of the others
    return "\n".join(f"- {s.get('title', s['id'])} — {_status(s)}" for s in secs)


def summary_of(secs: list[dict]) -> str:
    return next((s.get("text") or "" for s in secs if s.get("kind") == "summary"), "")


def figure_lines(text: str, cap: int) -> str:
    """The lines of a section that carry figures: what a cross-section consistency check needs."""
    out, n = [], 0
    for ln in (text or "").splitlines():
        ln = ln.strip()
        if not ln or not DIGIT.search(ln):
            continue
        ln = ln[:300]
        if n + len(ln) > cap:
            out.append("…")
            break
        out.append(ln)
        n += len(ln) + 1
    return "\n".join(out) or "(لا أرقام)"


def whole_view(secs: list[dict], parts: list[dict], verdicts: list[dict], read: set[str], budget: int) -> str:
    summary = summary_of(secs)
    body = [s for s in secs if s.get("kind") != "summary"]
    by_id: dict[str, list[str]] = {}
    for p, v in zip(parts, verdicts):
        line = f"الجزء {p['k']}/{p['n']}: {v.get('score')}/10" + (" — " + " ؛ ".join(v.get("issues") or [])[:600]
                                                                  if v.get("issues") else "")
        for sid in p["ids"]:
            by_id.setdefault(sid, []).append(line)
    fixed = len(summary) + sum(150 + sum(len(x) for x in by_id.get(s["id"], [])) for s in body)
    share = max(300, (budget - fixed) // max(1, len(body)))
    out = ["## الملخص التنفيذي (كاملًا)", summary or "(لا ملخص)"]
    for s in body:
        src = s.get("sources") or []
        unread = [u for u in src if u not in read and u.rstrip("/") not in read]
        out.append(f"### {s.get('title', s['id'])} — {_status(s)} — {len(s.get('text') or '')} حرفًا — "
                   f"روابط: {len(src) - len(unread)} مقروءة، {len(unread)} غير مقروءة")
        if s.get("kind") == "task":
            out.append(figure_lines(s.get("text") or "", share))
        out += [f"حكم المراجعة: {x}" for x in by_id.get(s["id"], [])]
    return "\n".join(out)


def _score(x) -> float:
    """C-5: a score from 0 to 10; text, a bool, NaN or out of range is 0."""
    if isinstance(x, bool):
        return 0.0
    try:
        f = float(x)
    except (TypeError, ValueError):
        return 0.0
    return f if 0.0 <= f <= 10.0 else 0.0


def combine(parts: list[dict], verdicts: list[dict], whole: dict) -> dict:
    if whole.get("unreviewed") or any(v.get("unreviewed") for v in verdicts):
        bad = next(v for v in [whole, *verdicts] if v.get("unreviewed"))
        return {**bad, "pass": False, "unreviewed": True}
    scores = [_score(v.get("score")) for v in [*verdicts, whole]]
    issues = list(whole.get("issues") or [])
    failed: list[str] = []
    for p, v in zip(parts, verdicts):
        if not v.get("pass"):  # a part holding several sections: the ones its issues name, else all of them
            named = [sid for sid, t in zip(p["ids"], p["titles"])
                     if len(p["ids"]) > 1 and any(t in str(i) for i in v.get("issues") or [])]
            failed += named or p["ids"]
        for i in v.get("issues") or []:
            issues.append(f"[{'، '.join(p['titles'])}] {i}")
    fixes = [whole.get("fix") or ""] + [f"[{'، '.join(p['titles'])}] {v['fix']}" for p, v in zip(parts, verdicts)
                                        if v.get("fix") and not v.get("pass")]
    return {"pass": whole.get("pass") is True and all(v.get("pass") is True for v in verdicts), "score": min(scores),
            "issues": issues[:10], "fix": "\n".join(f for f in fixes if f).strip(),
            "failed_sections": list(dict.fromkeys(failed)),
            "sectioned": {"parts": len(parts), "part_scores": [v.get("score") for v in verdicts],
                          "part_titles": [p["titles"] for p in parts], "integrated": whole.get("score")}}


Review = Callable[[dict, str, str], Awaitable[dict]]  # (task, output, context) -> verdict
SUMMARY_CONTEXT = 1500


def part_context(secs: list[dict], k: int, n: int) -> str:
    return PART_NOTE.format(k=k, n=n, map=report_map(secs), summary=summary_of(secs)[:SUMMARY_CONTEXT])


async def review(check: dict, secs: list[dict], read: set[str], budget: int, verify: Review,
                 cached: Callable[[str], dict | None], keep: Callable[[str, dict], None],
                 whole_budget: int | None = None) -> dict:
    """verify(task, output, context) is the ordinary verifier; cached/keep read and store part verdicts by fingerprint.
    budget: characters of report text one review request can hold besides its fixed parts."""
    parts = split(secs, budget)
    verdicts = []
    for p in parts:
        task = {"id": f"final:part{p['k']}", "acceptance": PART_ACCEPT, "instructions": check["instructions"]}
        ctx = part_context(secs, p["k"], p["n"])
        key = report_mod.fp("final-part", task, ctx, p["text"])
        v = cached(key)
        if v is None:
            v = await verify(task, p["text"], ctx)
            if not v.get("unreviewed"):
                keep(key, v)
        verdicts.append(v)
    whole_task = {"id": "final:whole", "acceptance": check["acceptance"], "instructions": check["instructions"]}
    whole = await verify(whole_task, whole_view(secs, parts, verdicts, read, whole_budget or budget), WHOLE_NOTE)
    return combine(parts, verdicts, whole)
