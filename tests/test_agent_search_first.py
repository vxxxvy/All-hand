"""Production run a99c63c14d19: the prices researcher handed in «غير متاح في الأدلة» twice, in one step each,
without a single search, although web_search and fetch_url were available and the reviewer asked for Saudi stores."""
import asyncio
import json

from app.agents import ROLES, SEARCH_FIRST, run_agent


def _run(replies, role="researcher"):
    seen = []

    class L:
        async def chat_json(self, messages, **k):
            seen.append(messages[-1]["content"])
            return json.loads(replies.pop(0))

    async def emit(*a):
        pass

    async def tool(name, args, allowed):
        return "نتائج: متجر سعودي، قهوة باردة 250 مل 10.50 ر.س", []

    return asyncio.run(run_agent(L(), ROLES[role], "ابحث عن الأسعار", "", emit, False, tool=tool)), seen


GAP = json.dumps({"action": "final", "output": "| قهوة باردة معلبة | غير متاح في الأدلة المقروءة |"})
CALL = json.dumps({"action": "tool", "tool": "web_search", "input": {"query": "قهوة باردة معلبة سعر"}})
DONE = json.dumps({"action": "final", "output": "قهوة باردة 250 مل 10.50 ر.س"})


def test_a_researcher_that_admits_gaps_without_searching_is_sent_to_search_once():
    res, seen = _run([GAP, CALL, DONE])
    assert res["output"] == "قهوة باردة 250 مل 10.50 ر.س"
    assert SEARCH_FIRST in seen


def test_the_push_happens_once_only():
    res, seen = _run([GAP, GAP])
    assert seen.count(SEARCH_FIRST) == 1 and "غير متاح" in res["output"]


def test_an_agent_that_searched_may_report_gaps():
    res, seen = _run([CALL, GAP])
    assert SEARCH_FIRST not in seen and "غير متاح" in res["output"]


def test_a_complete_first_answer_is_accepted():
    res, seen = _run([DONE])
    assert SEARCH_FIRST not in seen and res["steps"] == 1
