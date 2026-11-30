"""Final review in parts (app/final_review.py).

Production b6634b2bb202: a ~23k-character report was clipped to ~12k for the single final reviewer, which then judged
the report "cut off at the budget table" (2/10). The judge must see every character; the pass rule must not change."""
import asyncio
import json

from app import final_review, report as report_mod
from app.llm import FREE_PROMPT_CHARS, Usage, extract_json
from app.orchestrator import Orchestrator, Run, VERIFIER, review_room, verify

CLIP_MARK = "اختُصر هنا"


def sec(sid, title, text, kind="task", status="verified", sources=()):
    return {"id": sid, "kind": kind, "title": title, "status": status, "text": text, "sources": list(sources),
            "by": "code" if kind in ("limits", "sources") else "model"}


def table(rows, tag):
    head = "| البند | المبلغ (ريال) |\n|---|---|\n"
    return head + "\n".join(f"| {tag} بند {i} | {1000 + i} |" for i in range(rows))


def a3_like():
    """Sizes of the real b6634b2bb202 sections: summary 2.4k, five tasks 1.7k-4.7k, limits 2.8k, sources 1.2k."""
    para = "فقرة تحليلية عن سوق القهوة الباردة المعلبة في السعودية مع أرقام موسومة 12 ريالًا (محسوب: 288 / 24). "
    return [
        sec("summary", "الملخص", "# تقرير\n## الملخص التنفيذي\n" + para * 20, kind="summary"),
        sec("task:t1", "بحث المنافسين", (para * 20 + "\n\n") * 2, status="unverified",
            sources=["https://a.example/1", "https://b.example/2"]),
        sec("task:t2", "تحليل الأسعار", para * 15, sources=["https://camelstep.com/p"]),
        sec("task:t3", "تقدير الطلب والسوق", (para * 18 + "\n\n") * 2, status="unverified"),
        sec("task:t4", "التقرير المالي", para * 5 + "\n\n" + table(40, "مالي"), status="unverified"),
        sec("task:t5", "خطة التنفيذ", para * 10 + "\n\n" + table(60, "تنفيذ") + "\n\nامتثال وفحوص… 10 والختام.",
            status="unverified"),
        sec("limits", "حدود الدراسة", "- " + para * 25, kind="limits"),
        sec("sources", "المصادر وربطها بالأقسام", "1. https://camelstep.com/p — قرأه النظام", kind="sources"),
    ]


CHECK = {"id": "final", "instructions": "ادرس إطلاق قهوة باردة معلبة في السعودية بميزانية 200,000 ريال. " * 20
         + "\n\n" + report_mod.SYSTEM_NOTE, "acceptance": "يجيب عن طلب المستخدم كاملًا ومتسقًا"}


class Judge:
    """Records every review prompt; fails the part or the integrated view that contains `bad`."""

    def __init__(self, bad=None, whole_pass=True):
        self.usage = Usage()
        self.prompts, self.bad, self.whole_pass = [], bad, whole_pass

    async def chat_json(self, messages, *a, **k):
        assert messages[0]["content"] == VERIFIER
        p = messages[1]["content"]
        self.prompts.append(p)
        if "مراجعة متكاملة" in p:
            return {"pass": self.whole_pass, "score": 9 if self.whole_pass else 4,
                    "issues": [] if self.whole_pass else ["تناقض بين الأقسام: 80,000 مقابل 0"]}
        if self.bad and self.bad in p:
            return {"pass": False, "score": 3, "issues": ["رقم غير مثبت"], "fix": "احذفه"}
        return {"pass": True, "score": 8, "issues": []}


def run_review(judge, secs, reviews=None):
    reviews = {} if reviews is None else reviews
    room = review_room(CHECK)

    async def one(task, output, ctx):
        return await verify(judge, task, output, context=ctx)

    return asyncio.run(final_review.review(
        CHECK, secs, set(["https://camelstep.com/p"]), room(final_review.part_context(secs, 99, 99)) - 100, one,
        lambda k: reviews.get(k), lambda k, v: reviews.__setitem__(k, v),
        whole_budget=room(final_review.WHOLE_NOTE) - 200)), reviews


def test_every_character_reaches_a_reviewer_unclipped():
    secs = a3_like()
    answer = report_mod.assemble(secs)
    assert len(answer) > review_room(CHECK)("")  # the old single review would have clipped it
    judge = Judge()
    v, _ = run_review(judge, secs)
    parts = [p for p in judge.prompts if "مراجعة على أجزاء" in p]
    assert len(parts) == v["sectioned"]["parts"] >= 2
    assert all(CLIP_MARK not in p for p in judge.prompts)  # nothing hidden from any judge
    assert all(len(VERIFIER) + len(p) <= FREE_PROMPT_CHARS for p in judge.prompts)  # fits the free model
    seen = "\n".join(parts)
    for s in secs:  # every line of every section is in some part, including the table rows the old clip cut
        for ln in report_mod.assemble([s]).splitlines():
            assert ln in seen, ln[:60]
    assert "امتثال وفحوص… 10 والختام." in seen
    assert v["pass"] and v["score"] == 8


def test_table_rows_are_never_split():
    t = "مقدمة\n\n" + table(400, "كبير")
    pieces = final_review._split_long(t, 3000)
    assert len(pieces) > 1 and all(len(p) <= 3000 for p in pieces)
    rows = [ln for p in pieces for ln in p.splitlines() if ln.startswith("|")]
    assert all(r.endswith("|") for r in rows) and len(rows) == 402


def test_integrated_review_sees_full_summary_figures_and_part_verdicts():
    secs = a3_like()
    judge = Judge(bad="مالي بند 3 ")
    v, _ = run_review(judge, secs)
    whole = next(p for p in judge.prompts if "مراجعة متكاملة" in p)
    assert secs[0]["text"].strip() in whole  # the executive summary in full
    assert "| مالي بند 7 | 1007 |" in whole  # figure lines of each task section
    assert "رقم غير مثبت" in whole and "3.0/10" in whole  # the failed part's verdict
    assert "روابط: 1 مقروءة، 0 غير مقروءة" in whole and "روابط: 0 مقروءة، 2 غير مقروءة" in whole
    assert not v["pass"] and v["score"] == 3  # one failed part fails the report; score is the lowest
    assert "task:t4" in v["failed_sections"]
    assert any(i.startswith("[") and "التقرير المالي" in i.split("]")[0] for i in v["issues"])
    assert "task:t4" in report_mod.locate(v["issues"], v, [s for s in secs if s["kind"] == "task"])


def test_failed_part_names_the_section_its_issues_mention():
    parts = [{"ids": ["task:t3", "task:t4"], "titles": ["تقدير الطلب", "التقرير المالي"], "k": 1, "n": 1}]
    v = final_review.combine(parts, [{"pass": False, "score": 4, "issues": ["التقرير المالي متناقض"]}],
                             {"pass": True, "score": 9, "issues": []})
    assert v["failed_sections"] == ["task:t4"]


def test_integrated_rejection_fails_even_when_every_part_passes():
    v, _ = run_review(Judge(whole_pass=False), a3_like())
    assert not v["pass"] and v["score"] == 4 and "تناقض" in v["issues"][0]


def test_pass_rule_unchanged_score_six_fails():
    class Six(Judge):
        async def chat_json(self, messages, *a, **k):
            self.prompts.append(messages[1]["content"])
            return {"pass": True, "score": 6.5, "issues": []}
    v, _ = run_review(Six(), a3_like())
    assert not v["pass"]


def test_only_changed_parts_are_reviewed_again():
    secs = a3_like()
    j1 = Judge()
    v1, reviews = run_review(j1, secs)
    n = v1["sectioned"]["parts"]
    secs[4] = {**secs[4], "text": secs[4]["text"] + "\n\nتصحيح: التكاليف الثابتة 80,000 ريال في الجدول والسرد."}
    j2 = Judge()
    v2, _ = run_review(j2, secs, reviews)
    assert len(j1.prompts) == n + 1
    assert len(j2.prompts) == 2  # the part holding the revised section, and the integrated verdict


def test_unreviewable_part_is_not_a_pass_and_not_cached():
    class Broken(Judge):
        async def chat_json(self, messages, *a, **k):
            raise ValueError("bad json")
    v, reviews = run_review(Broken(), a3_like())
    assert not v["pass"] and v.get("unreviewed") and reviews == {}


class OrchJudge(Judge):
    async def chat(self, messages, *a, **k):
        return json.dumps(await self.chat_json(messages))


def test_short_report_keeps_the_single_review():
    o = Orchestrator(Run(goal="g", llm_public={}), Judge())
    secs = [sec("summary", "الملخص", "ملخص قصير", kind="summary"), sec("task:t1", "قسم", "نص قصير 12 ريالًا")]
    v = asyncio.run(o._model_review(CHECK, report_mod.assemble(secs), secs, set()))
    assert len(o.llm.prompts) == 1 and "sectioned" not in v and v["pass"]


def test_orchestrator_long_report_goes_through_parts():
    o = Orchestrator(Run(goal="g", llm_public={}), Judge())
    secs = a3_like()
    v = asyncio.run(o._model_review(CHECK, report_mod.assemble(secs), secs, set()))
    assert v["sectioned"]["parts"] >= 2 and len(o.llm.prompts) == v["sectioned"]["parts"] + 1
    assert any(e["type"] == "final_review_parts" for e in o.run.events)
    assert all(CLIP_MARK not in p for p in o.llm.prompts)
    assert len(o.run.reviews) == v["sectioned"]["parts"]  # parts cached on the run (survive a resume)
