"""No-model mode: when every model is unavailable, AGOS keeps working instead of only waiting.

Why: a run used to stop at the first model refusal (quota spent, provider down, a model that rejects the request) and
the owner got nothing until the model came back. Most of what a study needs does not need a model at all: the
research manager (app/research/manager.py) chooses facets from the goal's words, searches with fixed query
templates through every search provider (SearXNG, DuckDuckGo, Google News, Wikipedia, Crossref, arXiv, World Bank,
GitHub), opens and reads the pages (trafilatura, pypdf, pdfplumber, the browser worker), ranks them, judges their
relevance, extracts figures, offers and tables, and measures what is missing. All of it is deterministic.

So when the model stops, `draft()` runs that research with no model (if the run had not finished it), and writes an
interim report from what was really read: every figure and table exactly as it appeared, with its source link, the
facets that are covered and those that are not, and the conflicts. Nothing in it is written or inferred by a model,
and it says so. The run keeps its paused status, so app/resumer.py still resumes it (plan, agents, review) when a
model is back; the draft is replaced by the verified result then.
"""
from __future__ import annotations

import asyncio
import os
import re
import time

from . import receipts
from . import report as report_mod
from .research import manager as research_manager

# F-15 (audit 23 A-C3, review 12 §8-4): the draft is raw web text no verifier read, so it is off unless the owner
# sets AGOS_OFFLINE_DRAFT=1, and even then never for a sensitive goal (refused() below).
ENABLED = os.environ.get("AGOS_OFFLINE_DRAFT", "0") == "1"
BUDGET_S = float(os.environ.get("AGOS_OFFLINE_BUDGET_S", "420"))  # research time when the model is gone
STATUS_AR = {"sufficient": "كافٍ", "useful": "مفيد دون حد الكفاية", "insufficient_evidence": "ذو صلة لا يثبت المطلوب",
             "opened_not_useful": "فُتح ولم يفد", "refused": "رفضت المواقع الوصول", "headlines_only": "عناوين أخبار فقط",
             "not_opened": "روابط لم تُفتح", "failed": "فشل الفتح", "no_results": "لا نتائج"}
TITLE = "مسودة آلية بلا ذكاء اصطناعي"


def _clean(s: str, n: int) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip()[:n]


def compose(goal: str, rm, reason: str = "", resume_after: float | None = None, intro: str | None = None,
            title: str | None = None) -> str:
    """The interim report from the research manager's state alone (pure: no network, no model)."""
    st = rm.state
    facets = st.get("facets") or {}
    status = st.get("status") or {f: rm.facet_status(f) for f in facets}
    reads = [r for r in research_manager.unique_readings(st) if not r.get("failure") and r.get("useful")]
    order = {f: i for i, f in enumerate(facets)}
    reads.sort(key=lambda r: (min([order.get(f, 99) for f in r.get("facets", [])] or [99]),
                              -len(r.get("figures") or []) - len(r.get("tables") or []), r.get("id", "")))
    when = ""
    if resume_after:
        when = " (أقرب موعد متوقع: " + time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(resume_after)) + ")"
    first = goal.strip().splitlines()[0][:120] if goal.strip() else "المهمة"
    out = [f"# {title or TITLE}: {first}", "",
           intro or ("> توقف مزود النماذج" + (f" ({reason})" if reason else "") + ". لم يتوقف AGOS: جمع المصادر وقرأها بمحركات البحث "
           "وأدوات الاستخراج مفتوحة المصدر، وهذه حصيلتها كما وردت في المصادر حرفيًا، بلا صياغة ولا استنتاج من نموذج. "
           "تُستكمل المهمة تلقائيًا (تخطيط ووكلاء ومراجعة) عند عودة النموذج" + when + "، وتحل النتيجة المراجعة محل هذه المسودة."),
           "", "## الطلب", "", goal.strip()[:3000], ""]
    subj = st.get("subject") or {}
    if subj.get("ar") or subj.get("en"):
        out += [f"الموضوع كما فهمه النظام من كلمات الطلب: {subj.get('ar') or ''}" + (f" / {subj['en']}" if subj.get("en") else ""), ""]
    if facets:
        out += ["## تغطية المحاور", "", "| المحور | الأهمية | الحالة | مصادر مفيدة | نطاقات | أرقام وجداول |", "|---|---|---|---|---|---|"]
        for f, s in status.items():
            out.append(f"| {research_manager.FACETS.get(f, {}).get('ar', f)} | {'حرج' if s.get('critical') else 'داعم'} | "
                       f"{STATUS_AR.get(s['status'], s['status'])} | {s.get('useful', 0)} | {s.get('domains', 0)} | {s.get('figures', 0)} |")
        out.append("")
    if reads:
        out += ["## ما وُجد في المصادر المقروءة", ""]
        for r in reads:
            names = "، ".join(research_manager.FACETS.get(f, {}).get("ar", f) for f in r.get("facets", []))
            head = f"### [{r.get('id') or '-'}] {_clean(r.get('title') or r.get('domain'), 160)}"
            meta = " | ".join(x for x in (r.get("publisher") or r.get("domain"), r.get("published"), names) if x)
            out += [head, "", f"[{r['url']}]({r['url']})" + (f" — {meta}" if meta else ""), ""]
            if r.get("figures"):
                out += ["أرقام كما وردت:", ""] + [f"- {_clean(x, 400)}" for x in r["figures"][:8]] + [""]
            if r.get("offers"):
                out += ["عروض منظمة في الصفحة:", ""] + [f"- {_clean(o.get('name'), 80)}: {o.get('price')} {o.get('currency', '')}"
                                                       for o in r["offers"][:10]] + [""]
            if r.get("tables"):
                try:
                    out += [rm.tools.rx.tables_markdown(r["tables"][:2], 2500), ""]
                except Exception:  # noqa: BLE001  a table that cannot be rendered is left out, not guessed
                    pass
            if r.get("excerpt"):
                out += ["مقتطف:", "", "> " + _clean(r["excerpt"], 1200), ""]
    else:
        out += ["## ما وُجد في المصادر المقروءة", "", "لم يُقرأ أي مصدر مفيد في الوقت المتاح.", ""]
    gaps = rm.gaps()
    if gaps:
        out += ["## ما لم يُعثر عليه (لا يُملأ بتخمين)", ""] + [f"- {g}" for g in gaps] + [""]
    conf = [x for x in st.get("conflicts") or [] if not x.get("resolved")]
    if conf:
        out += ["## تعارضات بين المصادر", ""] + [f"- {x['note']} ({x['low']['id']} مقابل {x['high']['id']})" for x in conf] + [""]
    used = st.get("used") or {}
    out += ["## كيف أُعدّت", "",
            f"- البحث: {used.get('searches', 0)} عملية بحث، {len(reads)} مصدرًا مقروءًا مفيدًا، "
            f"{used.get('seconds', 0)} ثانية.",
            "- الأرقام والجداول منسوخة من نص المصدر كما هو. لا مقارنة ولا توصية في هذه المسودة: هذا عمل الوكلاء والمراجعة.", ""]
    return "\n".join(out)


def refused(goal: str) -> str:
    """Why no extractive draft may be delivered for this goal ("" = allowed): a crisis, a possible crisis, a method of
    harm, or a goal the raw-search gate refuses as sensitive or obfuscated (F-15). REFUSED_SHAPE is not a reason: it
    only says the goal is not a lookup. Fail-closed: a check that raises refuses."""
    try:
        from . import router
        g = goal or ""
        if router.crisis(g) or router.crisis_possible(g):
            return "crisis"
        if router.harm_topic(g):
            return "harm"
        why = router.search_refusal(g)
        return why if why in (router.REFUSED_SENSITIVE, router.REFUSED_OBFUSCATED) else ""
    except Exception as e:  # noqa: BLE001  fail-closed
        return f"check_failed:{type(e).__name__}"


async def draft(orch, reason: str = "", resume_after: float | None = None) -> bool:
    """Research without a model (if not done) and attach the interim report to the run. Never raises."""
    r = orch.run
    if not ENABLED or not research_manager.ENABLED:
        return False
    why = refused(r.goal)
    if why:
        await r.emit("offline_refused", {"reason": why})
        return False
    try:
        if orch.rm is None:
            prior = r.research_state or ((orch.prior or {}).get("research_state") if orch.prior else None)
            orch.rm = research_manager.ResearchManager(r.goal, emit=r.emit, llm=None, budget=research_manager.Budget(),
                                                        state=prior, persist=(lambda: orch.persist()) if orch.persist else None)
        orch.rm.llm = None  # the model is gone: fixed query templates, nothing waits on it
        await r.emit("offline_started", {"reason": reason, "research_done": bool(orch.rm.state.get("done"))})
        if not orch.rm.state.get("done"):
            try:
                await asyncio.wait_for(orch.rm.run(), timeout=BUDGET_S)
            except asyncio.TimeoutError:
                orch.rm.state["status"] = {f: orch.rm.facet_status(f) for f in orch.rm.state["facets"]}
        r.research_state = orch.rm.to_dict()
        content = compose(r.goal, orch.rm, reason, resume_after)
        name = f"agos-draft-{r.id}.md"
        rec = report_mod.file_record(name, content)
        ok = report_mod.verify_file(rec, content, [content.splitlines()[0], r.goal.splitlines()[0][:80] if r.goal else ""])
        rec.update(verified=ok, kind="offline_draft")
        receipts.record("deliverable", "offline_draft", ok, name, content,
                        {"ok": ok, "files": [{"path": name, "bytes": rec.get("bytes")}], "sha256": rec.get("sha256")})
        r.files = [f for f in r.files if f.get("kind") != "offline_draft"] + [rec]
        if ok:
            r.result, r.deliverable = content, content
        await r.emit("offline_draft", {k: rec.get(k) for k in ("name", "bytes", "sha256", "verified")}
                     | {"readings": len(research_manager.unique_readings(orch.rm.state))})
        return ok
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001  the draft is a bonus: the paused run must stay resumable whatever happens
        await r.emit("offline_failed", {"error": f"{type(e).__name__}: {str(e)[:200]}"})
        return False
