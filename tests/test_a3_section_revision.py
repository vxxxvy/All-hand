"""A3.5: a rejected report section is revised without losing what it holds. Before this, fix_section sent the
model a clipped copy of any section over 9,000 characters (head and tail, middle dropped) and stored the model's
rewrite of that copy as the whole section, so revising one figure could drop pages of reviewed content and the read
sources they cite. A revision is now made on the parts the reviewer's issues are about, and is kept only if it
keeps every read source and is not cut off; otherwise the reviewed section stays as it was."""
import asyncio

from app import report as report_mod
from app.orchestrator import Orchestrator, Run


class Reviser:
    """Fake model for section revisions: returns what it was given with one fix, or a scripted reply."""

    def __init__(self, reply=None):
        self.seen, self.reply = [], reply

    async def chat(self, messages, temperature=0.3, max_tokens=2000):
        body = messages[-1]["content"]
        self.seen.append(body)
        if self.reply is not None:
            return self.reply(body)
        text = body.split("»:\n\n", 1)[1].rsplit("\n\nملاحظات المدقق:", 1)[0]
        return text.replace("75,000 دولار", "53,333.33 دولار")


def _para(i: int) -> str:
    return (f"### البند {i}\nفقرة عملية رقم {i} تشرح خطوة تنفيذ محددة بتفاصيلها وتكلفتها {1000 + i} ريال، "
            f"ومصدرها [E{i}](https://example.com/source-{i}). " + "تفصيل إضافي مفيد للقارئ. " * 12)


def _sec(n=60, bad_at=55):
    paras = [_para(i) for i in range(1, n + 1)]
    paras[bad_at - 1] += "\nتحويل الميزانية: 75,000 دولار."
    text = "\n\n".join(paras)
    return {"id": "task:t4", "kind": "task", "title": "الخطة المالية", "status": "verified", "text": text,
            "sources": report_mod.urls(text), "fp": report_mod.fp("t", text), "by": "agent"}


ISSUES = ["القسم «الخطة المالية»: «75,000 دولار» خطأ؛ الصحيح 53,333.33 دولار."]


def _fix(model, sec, read=None):
    run = Run(goal="دراسة", llm_public={"provider": "fake"})
    o = Orchestrator(run, model)
    return asyncio.run(o.fix_section(sec, ISSUES, read=read)), run


def test_a_long_section_is_revised_in_full_not_from_a_clipped_copy():
    sec = _sec()
    assert len(sec["text"]) > 20000
    m = Reviser()
    new, _ = _fix(m, sec)
    assert all("اختُصر هنا" not in s for s in m.seen)  # the model never gets a clipped copy
    assert "53,333.33 دولار" in new["text"] and "75,000 دولار" not in new["text"]
    for i in range(1, 61):  # every reviewed paragraph and its source is still there
        assert f"فقرة عملية رقم {i} " in new["text"] and f"https://example.com/source-{i}" in new["text"]
    assert len(m.seen) == 1  # only the part the issue is about went to the model


def test_a_revision_that_drops_a_read_source_is_not_kept():
    sec = _sec(n=4, bad_at=2)
    read = {"https://example.com/source-1", "https://example.com/source-3"}
    m = Reviser(reply=lambda body: "تحويل الميزانية: 53,333.33 دولار.")  # the fix, but everything else is gone
    new, run = _fix(m, sec, read=read)
    assert new["text"] == sec["text"] and new.get("revision_rejected")
    assert "https://example.com/source-3" in new["text"]
    ev = [e for e in run.events if e["type"] == "section_revision_rejected"]
    assert ev and "https://example.com/source-1" in ev[0]["lost_sources"]


def test_a_cut_off_revision_is_not_kept():
    sec = _sec(n=3, bad_at=2)
    m = Reviser(reply=lambda body: body.split("»:\n\n", 1)[1].rsplit("\n\nملاحظات المدقق:", 1)[0][:900] + "\n| بند | ")
    new, _ = _fix(m, sec)
    assert new["text"] == sec["text"] and new.get("revision_rejected")


def test_a_short_section_is_still_revised_in_one_request():
    sec = _sec(n=3, bad_at=2)
    m = Reviser()
    new, _ = _fix(m, sec)
    assert len(m.seen) == 1 and "53,333.33 دولار" in new["text"] and new["by"] == "model:revised"
    assert new["revised_from"] == sec["fp"]
