"""A one-task simple plan skips the LLM Supervisor but never the deterministic levels (finding F1 in
docs/readiness/ARCHITECTURE_AUDIT.md): a claim without a receipt must not end the run 'done'."""
import json

from app import verification_chain as chain
from app.orchestrator import Orchestrator, Run, SIMPLE_SUPERVISOR
from tests.test_core import FakeLLM, T, plan_of, run_with as _run_with

# Only small talk may take the simple path now (audit H-3, round 2: default-deny), so these runs greet.
SMALLTALK = "مرحبا"


async def run_with(fake, goal=SMALLTALK, **kw):
    return await _run_with(fake, goal=goal, **kw)

FALSE_CLAIM = "كتبت الملف app/x.py وشغلت الاختبارات: 12 passed."
FINAL_OK = {"pass": True, "chain": {"supervisor": {"pass": True}, "chief_auditor": {"pass": True},
                                    "inspector_general": {"pass": True}}}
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
    run = Run(goal=SMALLTALK, llm_public={"provider": "fake"}, can_exec=True)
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
    assert chain.inspect_run("done", tasks, FINAL_OK, {"chain_ok": True}) == ("done", [])


def test_inspect_run_delegated_parent_without_subtasks_is_partial():
    tasks = {"a": {"status": "done", "decompose": True, "attempts": []}}
    status, why = chain.inspect_run("done", tasks, {}, {"chain_ok": True})
    assert status == "partial" and "a" in why[0]


def test_inspect_run_without_ledger_summary_fails_closed():
    assert chain.inspect_run("done", {}, {}, {})[0] == "partial"


# 572-H1: the final answer is judged fail closed by every level, the Inspector General included.
_DONE_TASK = {"a": {"status": "done", "attempts": [{"verdict": FINAL_OK}]}}
_LEDGER_OK = {"chain_ok": True}


def _final_shape(**levels):
    return {"pass": True, "chain": {k: v for k, v in levels.items()}}


def test_final_verdict_full_chain_is_done():
    assert chain.inspect_run("done", _DONE_TASK, FINAL_OK, _LEDGER_OK) == ("done", [])


def test_final_verdict_without_chain_is_partial():
    for v in ({}, {"pass": True}, {"pass": True, "chain": None}, {"pass": True, "chain": {}}, None):
        status, why = chain.inspect_run("done", _DONE_TASK, v, _LEDGER_OK)
        assert status == "partial" and any("الجواب النهائي" in w for w in why), v


def test_final_verdict_inspector_general_rejection_is_partial():
    v = _final_shape(supervisor={"pass": True}, chief_auditor={"pass": True}, inspector_general={"pass": False})
    status, why = chain.inspect_run("done", _DONE_TASK, v, _LEDGER_OK)
    assert status == "partial" and any("المفتش العام" in w for w in why)


def test_final_verdict_chief_auditor_without_pass_key_and_ig_false_is_partial():
    # the exact shape of 572-H1: chief_auditor has no `pass` key, inspector_general says False
    v = _final_shape(supervisor={"pass": True}, chief_auditor={}, inspector_general={"pass": False})
    status, why = chain.inspect_run("done", _DONE_TASK, v, _LEDGER_OK)
    assert status == "partial" and len([w for w in why if "الجواب النهائي" in w]) == 2


def test_final_verdict_missing_level_is_partial():
    for missing in ("supervisor", "chief_auditor", "inspector_general"):
        levels = {"supervisor": {"pass": True}, "chief_auditor": {"pass": True}, "inspector_general": {"pass": True}}
        del levels[missing]
        assert chain.inspect_run("done", _DONE_TASK, _final_shape(**levels), _LEDGER_OK)[0] == "partial", missing


def test_final_verdict_truthy_non_true_pass_is_partial():
    for bad in (1, "true", "yes", [1], {"x": 1}, None):
        v = _final_shape(supervisor={"pass": True}, chief_auditor={"pass": bad}, inspector_general={"pass": True})
        assert chain.inspect_run("done", _DONE_TASK, v, _LEDGER_OK)[0] == "partial", bad
        v = _final_shape(supervisor={"pass": True}, chief_auditor={"pass": True}, inspector_general={"pass": bad})
        assert chain.inspect_run("done", _DONE_TASK, v, _LEDGER_OK)[0] == "partial", bad


def test_final_verdict_non_dict_level_is_partial():
    v = _final_shape(supervisor={"pass": True}, chief_auditor=True, inspector_general={"pass": True})
    assert chain.inspect_run("done", _DONE_TASK, v, _LEDGER_OK)[0] == "partial"


def test_task_level_truthy_non_true_pass_is_partial():
    tasks = {"a": {"status": "done", "attempts": [{"verdict": {"pass": True, "chain": {
        "chief_auditor": {"pass": 1}, "inspector_general": {"pass": True}}}}]}}
    assert chain.inspect_run("done", tasks, FINAL_OK, _LEDGER_OK)[0] == "partial"


async def test_simple_plan_final_verdict_carries_the_task_chain():
    fake = FakeLLM(plan_of(T("a", role="assistant"), simple=True))
    run = await run_with(fake)
    assert run.status == "done"
    ch = run.verdict["chain"]
    assert ch["chief_auditor"]["pass"] is True and ch["inspector_general"]["pass"] is True
