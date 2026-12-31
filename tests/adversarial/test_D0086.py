"""D-0086 (audit report 20, H-1): one market line with a number of 310+ digits made the Chief Auditor's eval() raise
NameError ('inf' is not defined), outside the handled exceptions; the task failed and _dag_loop re-raised it, which
cancelled the sibling agents and failed the run. Full set: tests/test_verification_chain_robust.py."""

from app import verification_chain as vc

LONG = "market size: " + "9" * 400 + " + 1 = 2 million"


def test_long_number_is_an_unverifiable_claim():
    out = vc.audit(LONG, [])
    assert not out["pass"] and any(c.get("unverifiable") for c in out["claims"])


def test_evaluator_refuses_code():
    for e in ("__import__('os')", "().__class__", "1e999", "10**10**10", "(1,)*10**9"):
        assert vc.safe_arith(e) is None


async def test_siblings_complete():
    import json
    from tests.test_core import FakeLLM, T, plan_of, run_with

    def agent(messages):
        user = "\n".join(m["content"] for m in messages[1:] if m.get("role") == "user")
        return json.dumps({"action": "final", "output": LONG if "do a" in user else "ناتج", "confidence": 0.9})
    run = await run_with(FakeLLM(plan_of(T("a"), T("b")), agent=agent))
    assert run.status != "failed" and run.tasks["b"]["status"] == "done"
