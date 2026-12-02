"""A4 gaps found by reading the code after #501: a budget follow-up that pauses on quota and resumes must keep what
the delta decided (which tasks are reused, which recomputed task is not a financial-model task), and the new budget
must be read from the common ways an owner phrases it."""
import asyncio

import pytest

from app import assumptions as A
from app import finmodel
from tests.test_budget_delta import BUDGET_PLAN, PLAN, Budgeted, Judged, _run, first_study
from tests.test_lifecycle import stored


def test_resumed_delta_keeps_an_unaffected_failed_task_reused_not_researched_again():
    prev = first_study()
    # the independent competitor task ended unverified after one genuine attempt (e.g. agent budget spent)
    a = prev["tasks"]["a"]
    a.update(status="failed", attempts=[{"agent": "writer#1", "output": a["output"],
                                         "verdict": {"pass": False, "score": 4, "issues": ["x"]}}])
    m = Budgeted(PLAN, quota=2)
    first = asyncio.run(_run(m, "غيّر الميزانية إلى 300 ألف ريال", prev=prev))
    assert first.status == "paused_quota" and "a" in first.delta["reused"]
    m2 = Budgeted(PLAN)
    second = asyncio.run(_run(m2, first.goal, prior=stored(first)))
    agents = [k for k in m2.kinds if k.startswith("agent")]
    assert "agent:a" not in agents, agents  # the delta reused it; a resume must not research it again
    assert second.tasks["a"]["reused"] and second.tasks["a"]["output"]
    assert set(second.delta["reused"]) >= {"a", "d"}


def test_resumed_delta_keeps_the_launch_plan_out_of_the_financial_model():
    m = Judged(BUDGET_PLAN)
    run = asyncio.run(_run(m, "ادرس فرصة إطلاق منتج بميزانية 200 ألف ريال"))
    m1 = Judged(BUDGET_PLAN, quota=1)  # paused before the recomputed task runs
    first = asyncio.run(_run(m1, "عدّل الدراسة على أساس ميزانية جديدة 300 ألف ريال بدل 200 ألف ريال", prev=stored(run)))
    assert first.status == "paused_quota" and first.tasks["b"]["financial"] is False
    m2 = Judged(BUDGET_PLAN)
    second = asyncio.run(_run(m2, first.goal, prior=stored(first)))
    b = second.tasks["b"]
    assert finmodel.is_financial(b) is False and b.get("budget_dependent") is True
    assert b["acceptance"] == "تلتزم بميزانية 300,000 ريال."
    assert "300,000" in b["output"] and second.status == "done"


@pytest.mark.parametrize("goal", [
    "زد الميزانية لـ 300 ألف ريال",
    "ماذا لو كانت الميزانية 300 ألف ريال بدل 200 ألف؟",
    "الميزانية: 300000 ريال (كانت 200000 ريال)",
    "نفس الدراسة لكن بميزانية 300 ألف ريال بدلًا من 200 ألف",
    "لو صارت الميزانية ٣٠٠ ألف ريال بدال ٢٠٠ ألف",
    "Increase the budget to 300,000 SAR",
    "what if the budget were SAR 300k instead of 200k",
])
def test_the_new_budget_is_read_from_common_follow_up_phrasings(goal):
    ch = A.budget_change(goal)
    assert ch and ch["new"] == 300000, (goal, ch)


@pytest.mark.parametrize("goal", ["ما رأيك في الميزانية؟", "اشرح بنود الميزانية 200 ألف ريال", "أضف قسمًا عن الموردين"])
def test_a_question_about_the_budget_is_not_a_change(goal):
    assert A.budget_change(goal) is None


def test_delta_stopped_before_its_tasks_were_saved_resumes_as_the_same_delta(monkeypatch):
    from app import store
    prev = first_study()
    prev["owner"] = "o1"
    m = Budgeted(PLAN, quota=0)
    first = asyncio.run(_run(m, "غيّر الميزانية إلى 300 ألف ريال", prev=prev))
    assert first.status == "paused_quota" and first.delta["change"]["new"] == 300000

    async def load(run_id):
        return dict(prev) if run_id == prev["id"] else None
    monkeypatch.setattr(store, "load", load)
    # the server stopped after the run row was written with its delta but before its tasks were (interrupted)
    saved = {**stored(first), "tasks": {}, "status": "interrupted"}
    m2 = Budgeted(PLAN)
    second = asyncio.run(_run(m2, first.goal, prior={**saved, "owner": "o1"}, owner="o1"))
    assert "plan" not in m2.kinds  # no new plan and no new research: the same delta is rebuilt from the base
    assert sorted(k for k in m2.kinds if k.startswith("agent")) == ["agent:b", "agent:c"]
    assert set(second.delta["reused"]) == {"a", "d"} and second.status == "done"
    assert not any(e["type"] == "research_round" for e in second.events)


def test_delta_never_rebuilds_from_another_owners_study(monkeypatch):
    from app import store
    from app.orchestrator import Orchestrator, Run
    prev = {**first_study(), "owner": "someone-else"}

    async def load(run_id):
        return dict(prev)
    monkeypatch.setattr(store, "load", load)
    run = Run(goal="x", llm_public={}, owner="o1")
    assert asyncio.run(Orchestrator(run, Budgeted(PLAN))._load_base(prev["id"])) is None


@pytest.mark.parametrize("run_owner,base_owner", [
    ("o1", None),   # the stored study has no owner: nothing proves it is this owner's
    ("o1", ""),
    (None, "o1"),   # the follow-up run has no owner: nothing proves who is asking
    ("", "o1"),
    (None, None),   # neither side known
    ("o1", "o2"),   # different owners
])
def test_delta_base_is_reloaded_only_when_both_owners_are_known_and_equal(monkeypatch, run_owner, base_owner):
    from app import store
    from app.orchestrator import Orchestrator, Run
    prev = first_study()
    if base_owner is None:
        prev.pop("owner", None)
    else:
        prev["owner"] = base_owner

    async def load(run_id):
        return dict(prev)
    monkeypatch.setattr(store, "load", load)
    run = Run(goal="x", llm_public={}, owner=run_owner)
    assert asyncio.run(Orchestrator(run, Budgeted(PLAN))._load_base(prev["id"])) is None
    assert any(e["type"] == "budget_delta_base" and e.get("reloaded") is False for e in run.events)


def test_delta_base_is_reloaded_for_the_same_owner(monkeypatch):
    from app import store
    from app.orchestrator import Orchestrator, Run
    prev = {**first_study(), "owner": "o1"}

    async def load(run_id):
        return dict(prev)
    monkeypatch.setattr(store, "load", load)
    run = Run(goal="x", llm_public={}, owner="o1")
    base = asyncio.run(Orchestrator(run, Budgeted(PLAN))._load_base(prev["id"]))
    assert base and base["id"] == prev["id"]
