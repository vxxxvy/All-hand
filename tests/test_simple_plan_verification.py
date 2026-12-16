"""A one-task simple plan skips the LLM Supervisor but never the deterministic levels (finding F1 in
docs/readiness/ARCHITECTURE_AUDIT.md): a claim without a receipt must not end the run 'done'."""
import json

from app import verification_chain as chain
from app.orchestrator import Orchestrator, Run, SIMPLE_SUPERVISOR
from tests.test_core import FakeLLM, T, plan_of, run_with

FALSE_CLAIM = "كتبت الملف app/x.py وشغلت الاختبارات: 12 passed."
UNREAD_URL = "وفق التقرير المنشور في https://example.com/report فإن حجم السوق 5 مليار دولار."


def _final(text):
    return lambda m: json.dumps({"action": "final", "output": text, "confidence": 0.9}, ensure_ascii=False)


def _supervisor_calls(fake):
    return [c for c in fake.calls if c.startswith("أنت مدقق")]


async def test_simple_plan_false_claim_is_not_done():
    fake = FakeLLM(plan_of(T("a", role="writer"), simple=True), agent=_final(FALSE_CLAIM))
    run = await run_with(fake)
    v = run.tasks["a"]["attempts"][-1]["verdict"]
    assert run.status != "done" and run.tasks["a"]["status"] == "failed"
    assert v["pass"] is False and v["chain"]["chief_auditor"]["pass"] is False
    assert _supervisor_calls(fake) == []  # the LLM Supervisor is still skipped on this path, by design
    assert v["chain"]["supervisor"]["score"] is None


async def test_simple_plan_unread_url_is_not_done():
    fake = FakeLLM(plan_of(T("a", role="writer"), simple=True), agent=_final(UNREAD_URL))
    run = await run_with(fake)
    v = run.tasks["a"]["attempts"][-1]["verdict"]
    assert run.status != "done"
    assert v["pass"] is False and v["chain"]["chief_auditor"]["unsupported"]


async def test_simple_plan_with_real_evidence_is_done():
    steps = iter([{"action": "tool", "tool": "run_python", "input": {"code": "print(6*7)"}},
                  {"action": "final", "output": "شغّلت الكود بـ run_python ونجح التنفيذ وطبع 42.", "confidence": 0.9}])
    fake = FakeLLM(plan_of(T("a", role="coder"), simple=True),
                   agent=lambda m: json.dumps(next(steps), ensure_ascii=False))
    run = Run(goal="هدف", llm_public={"provider": "fake"}, can_exec=True)
    await Orchestrator(run, fake).execute()
    v = run.tasks["a"]["attempts"][-1]["verdict"]
    assert run.status == "done", run.verdict
    assert v["pass"] and v["chain"]["chief_auditor"]["pass"] and v["chain"]["inspector_general"]["pass"]
    assert v["chain"]["claims_checked"] >= 1 and len(run.tasks["a"]["attempts"]) == 1  # the claim was checked, first try
    assert v.get("deterministic_only") is True and v.get("supervisor") == SIMPLE_SUPERVISOR["supervisor"]


async def test_simple_plan_plain_answer_is_done():
    fake = FakeLLM(plan_of(T("a", role="assistant"), simple=True))
    run = await run_with(fake)
    assert run.status == "done" and "chain" in run.tasks["a"]["attempts"][-1]["verdict"]


async def test_two_task_plan_false_claim_unchanged():
    fake = FakeLLM(plan_of(T("a", role="writer"), T("b", role="writer")), agent=_final(FALSE_CLAIM))
    run = await run_with(fake)
    assert run.status != "done"
    assert _supervisor_calls(fake)  # the multi-task path still asks the LLM Supervisor


def test_inspect_run_rejects_done_task_without_chain():
    tasks = {"a": {"status": "done", "attempts": [{"verdict": {"pass": True, "score": None, "issues": []}}]}}
    status, why = chain.inspect_run("done", tasks, {}, {"chain_ok": True})
    assert status == "partial" and "a" in why[0]
    tasks = {"a": {"status": "done", "attempts": []}}
    assert chain.inspect_run("done", tasks, {}, {"chain_ok": True})[0] == "partial"


def test_inspect_run_delegated_parent_is_judged_by_its_subtasks():
    ok = {"pass": True, "chain": {"chief_auditor": {"pass": True}, "inspector_general": {"pass": True}}}
    tasks = {"a": {"status": "done", "decompose": True, "attempts": []},
             "a.1": {"status": "done", "attempts": [{"verdict": ok}]}}
    assert chain.inspect_run("done", tasks, {}, {"chain_ok": True}) == ("done", [])


def test_inspect_run_delegated_parent_without_subtasks_is_partial():
    tasks = {"a": {"status": "done", "decompose": True, "attempts": []}}
    status, why = chain.inspect_run("done", tasks, {}, {"chain_ok": True})
    assert status == "partial" and "a" in why[0]


def test_inspect_run_without_ledger_summary_fails_closed():
    assert chain.inspect_run("done", {}, {}, {})[0] == "partial"
