"""Found on production (run 9658eefdff3f): a long calculate call was cut off, was not valid JSON, and the
raw tool call was handed in as the task's output. And a per-task verifier judged one subtask against the
whole request ("no competitor analysis" in the financial task)."""
import asyncio
import json

from app import orchestrator
from app.agents import ROLES, _looks_like_call, run_agent


def test_looks_like_call():
    assert _looks_like_call('{"action":"tool","tool":"calculate","input":{"program":"a = 1\\nb = ')
    assert _looks_like_call('```json\n{"action": "tool", "tool": "x"')
    assert not _looks_like_call("# تقرير\nنص عادي")
    assert not _looks_like_call('{"action": "final", "output": "x"')


def test_truncated_tool_call_is_not_the_answer():
    replies = ['{"action":"tool","tool":"calculate","input":{"program":"a = 1\\nb = ',  # chat_json fails
               '{"action":"tool","tool":"calculate","input":{"program":"a = 1\\nb = ',  # raw retry: still a call
               json.dumps({"action": "final", "output": "التقرير الكامل", "confidence": 0.8})]

    class L:
        async def chat_json(self, messages, **k):
            r = replies.pop(0)
            return json.loads(r)  # raises ValueError on the cut-off call

        async def chat(self, messages, **k):
            return replies.pop(0)

    async def emit(*a):
        pass

    res = asyncio.run(run_agent(L(), ROLES["writer"], "t", "", emit, False))
    assert res["output"] == "التقرير الكامل"


def test_per_task_verifier_is_scoped_to_its_task():
    seen = []

    class L:
        async def chat_json(self, messages, **k):
            seen.append(messages[-1]["content"])
            return {"pass": True, "score": 8, "issues": []}

    asyncio.run(orchestrator.verify(L(), {"instructions": "احسب التكاليف", "acceptance": "جدول"}, "x", goal="ادرس السوق"))
    assert "مهمة فرعية واحدة" in seen[0]


def test_follow_up_of_a_draft_says_it_is_unverified():
    from app.main import follow_up_context
    ctx = follow_up_context({"id": "x", "goal": "g", "status": "failed", "result": "مسودة",
                             "verdict": {"draft": True}})
    assert "لم يتحقق منها المدقق" in ctx


def test_unparsable_final_uses_the_received_text_and_completes_it():
    """Production b6634b2bb202 (t5): chat_json could not parse a long final answer; the fallback sent a new plain
    request with a smaller limit and handed in its text cut at «لذلك لا»."""
    sent = []
    cut = '{"action":"final","output":"## الخطة المالية\\n\\nلا توجد أسعار فعلية؛ لذلك لا'

    class L:
        last_text = ""

        async def chat_json(self, messages, **k):
            self.last_text = cut  # what the provider really sent (continuations included)
            raise ValueError("not json")

        async def chat(self, messages, **k):
            sent.append(messages[-1]["content"])
            return " يمكن حساب الربحية قبل عروض التصنيع."

    async def emit(*a):
        pass

    res = asyncio.run(run_agent(L(), ROLES["writer"], "t", "", emit, False))
    assert res["output"] == "## الخطة المالية\n\nلا توجد أسعار فعلية؛ لذلك لا يمكن حساب الربحية قبل عروض التصنيع."
    assert len(sent) == 1 and "أكمل نص الناتج" in sent[0]  # one continuation, no fresh re-ask


def test_cut_table_is_continued_on_a_new_row():
    from app.agents import _complete

    class L:
        async def chat(self, messages, **k):
            return "| امتثال | 10,000 |\n| الإجمالي | 200,000 |"

    out = asyncio.run(_complete(L(), [], "| البند | المبلغ |\n|---|---|\n| تسويق | 20,000 |", cut=True))
    assert out.endswith("| تسويق | 20,000 |\n| امتثال | 10,000 |\n| الإجمالي | 200,000 |")


def test_complete_answer_is_not_continued():
    from app.agents import _complete

    class L:
        async def chat(self, messages, **k):
            raise AssertionError("must not be called")

    assert asyncio.run(_complete(L(), [], "نص كامل.")) == "نص كامل."
