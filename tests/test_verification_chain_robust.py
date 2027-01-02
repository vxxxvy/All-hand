"""H-1 (AUDIT_REPORT.md, all-us 2026-12-31; D-0086): the deterministic verification chain evaluated market arithmetic
with eval(). A number of 310+ digits became float('inf'), whose repr `inf` is a NameError for eval, outside the
handled exceptions: one web page or agent output with a long number failed the whole task, and _dag_loop re-raised
it and cancelled the sibling agents. The evaluator is now ast-based (int/float constants, + - * /, unary -), with a
digit and depth limit; anything else, inf or nan is an unverifiable claim, never an exception."""

import asyncio
import random

import pytest

from app import orchestrator as orch
from app import verification_chain as vc
from tests.cpu_clock import cpu_seconds  # D-0156: a time bound is CPU seconds (tests/cpu_clock.py)

LONG = "market size: " + "9" * 400 + " + 1 = 2 million"


def test_a_400_digit_number_is_unverifiable_not_an_exception():
    out = vc.audit(LONG, [])
    assert out["pass"] is False
    tagged = [c for c in out["claims"] if c.get("unverifiable")]
    assert tagged and tagged[0]["kind"] == "market", out["claims"]


@pytest.mark.parametrize("expr", ["__import__('os')", "().__class__", "1e999", "10**10**10", "(1,)*10**9",
                                  "1/0", "-(" * 200 + "1" + ")" * 200, "9" * 31 + "+1", "float('nan')",
                                  "1e308*10", "x", "[1]", "1 if 1 else 2", "'a'*3", "1<2", "~1", "+1"])
def test_anything_but_plain_arithmetic_is_refused_fast(expr):
    t = cpu_seconds()
    assert vc.safe_arith(expr) is None
    assert cpu_seconds() - t < 0.1


@pytest.mark.parametrize("expr,want", [("(12000.0)/(400000.0)", 0.03), ("(50000.0)*(24.0)", 1.2e6),
                                       ("-(2.0)+(3.0)", 1.0), ("1-2*3", -5.0)])
def test_plain_arithmetic_still_evaluates(expr, want):
    assert vc.safe_arith(expr) == pytest.approx(want)


def test_market_arithmetic_is_still_checked():
    assert vc.calculations("12,000 ÷ 400,000 = 3%")
    assert vc.calculations("50,000 × 24 = 1.2 مليون")
    assert not vc.calculations("1000 × 1,000 = 1.2 مليار")
    long = vc.calculations("9" * 400 + " + 1 = 2")
    assert long and all(c.get("unverifiable") and not c["ok"] for c in long)


def test_fuzz_10000_inputs_never_raise():
    rnd = random.Random(20261231)
    parts = ["9" * 400, "9" * 309, "9" * 31, "1,000", "0", "0.5", "1e5", "%", "٪", "مليون", "billion", "×", "x",
             "*", "÷", "/", "+", "-", "=", " ", "(", ")", "inf", "nan", "market size", "حجم السوق", "|", "\n",
             "٣٠٠", "1.2", ".", ",", "e", "**"]
    for _ in range(10000):
        s = "".join(rnd.choice(parts) for _ in range(rnd.randint(1, 14)))
        vc.calculations(s)
        vc.audit("market size: " + s, [])
        vc.safe_arith(s)


@pytest.mark.parametrize("line", ["9" * 20000, "9," * 10000, "1 + " * 5000 + "= 2 million", "1+" * 10000 + "1",
                                  ("9" * 400 + " + 1 = 2 million ") * 500, "٩" * 20000, "9 مليون " * 3000])
def test_long_lines_are_linear(line):
    """The scan of a long line is linear: on 9a7701d1 the regexes were quadratic in a run of digits (a 64000-digit
    line held the event loop 173 s) and in a chain of operators."""
    t = cpu_seconds()
    vc.calculations(line)
    vc.audit("market size: " + line, [])
    assert cpu_seconds() - t < 1.0


def test_a_chain_longer_than_the_limit_is_unverifiable():
    n = vc._MAX_OPS + 5
    calcs = vc.calculations("1 + " * n + f"1 = {n + 1}")
    assert calcs and all(c.get("unverifiable") for c in calcs)
    assert vc.calculations("1 + 2 + 3 = 6") == [{"inputs": ["1", "2", "3"], "result": "6", "ok": True}]


# ---- integration: a long number in one agent's output fails nothing, the siblings complete ----

def _agent_with_long_number(messages):
    import json
    user = "\n".join(m["content"] for m in messages[1:] if m.get("role") == "user")
    out = LONG if "do a" in user else "ناتج الوكيل"
    return json.dumps({"action": "final", "output": out, "confidence": 0.9}, ensure_ascii=False)


async def test_a_long_number_in_an_agent_output_does_not_fail_the_run():
    from tests.test_core import FakeLLM, T, plan_of, run_with
    run = await run_with(FakeLLM(plan_of(T("a"), T("b"), T("c")), agent=_agent_with_long_number))
    assert run.status != "failed", (run.status, run.error)
    assert run.tasks["b"]["status"] == "done" and run.tasks["c"]["status"] == "done"
    assert not any(e["type"] == "run_error" for e in run.events)


async def test_an_exception_in_chain_audit_stays_on_its_task(monkeypatch):
    """chain_review catches any exception of chain.audit: that task's part is unverifiable, the run goes on."""
    from tests.test_core import FakeLLM, T, plan_of, run_with
    real = vc.audit

    def audit(output, *a, **k):
        if "BOOM" in output:
            raise RuntimeError("audit exploded")
        return real(output, *a, **k)

    monkeypatch.setattr(orch.chain, "audit", audit)

    def agent(messages):
        import json
        user = "\n".join(m["content"] for m in messages[1:] if m.get("role") == "user")
        return json.dumps({"action": "final", "output": "BOOM" if "do a" in user else "ناتج", "confidence": 0.9})
    run = await run_with(FakeLLM(plan_of(T("a"), T("b")), agent=agent))
    assert run.status != "failed", (run.status, run.error)
    assert run.tasks["b"]["status"] == "done"
    verdicts = [e for e in run.events if e["type"] == "chain_verdict" and e.get("task") == "a"]
    assert verdicts and not verdicts[0]["chief_auditor"]
    assert any("غير قابل للتحقق" in u for u in verdicts[0]["unsupported"])


async def test_a_failing_node_is_recorded_on_the_node_and_siblings_complete(monkeypatch):
    """_dag_loop: a node's exception (other than a model pause) marks that node failed; siblings are not
    cancelled, and its dependents are skipped as for any failed task."""
    from tests.test_core import FakeLLM, T, plan_of, run_with
    real = orch.Orchestrator.run_task

    async def run_task(self, t, context, verify_it=True):
        if t["id"] == "a":
            await asyncio.sleep(0)
            raise ValueError("node a broke")
        return await real(self, t, context, verify_it)

    monkeypatch.setattr(orch.Orchestrator, "run_task", run_task)
    run = await run_with(FakeLLM(plan_of(T("a"), T("b"), T("c", ["a"]))))
    assert run.status != "failed", (run.status, run.error)
    assert run.tasks["a"]["status"] == "failed"
    assert run.tasks["b"]["status"] == "done"
    assert run.tasks["c"]["status"] == "skipped"
    err = [e for e in run.events if e["type"] == "task_error"]
    assert err and err[0]["task"] == "a" and "ValueError" in err[0]["error"]


def test_no_eval_left_in_app():
    import pathlib
    import re
    root = pathlib.Path(__file__).resolve().parents[1] / "app"
    hits = [f"{p}:{i}" for p in root.rglob("*.py") for i, line in enumerate(p.read_text().splitlines(), 1)
            if re.search(r"\beval\(", line)]
    assert hits == []


async def test_a_run_level_error_in_a_node_still_stops_the_run(monkeypatch):
    """Only task-level failures stay on the node: storage or receipt-ledger errors still stop the whole run."""
    from tests.test_core import FakeLLM, T, plan_of, run_with
    real = orch.Orchestrator.run_task

    async def run_task(self, t, context, verify_it=True):
        if t["id"] == "a":
            raise OSError("disk full")
        return await real(self, t, context, verify_it)

    monkeypatch.setattr(orch.Orchestrator, "run_task", run_task)
    run = await run_with(FakeLLM(plan_of(T("a"), T("b"))))
    assert run.status == "failed" and "disk full" in (run.error or "")


def test_a_correct_chain_of_30_operations_is_still_checked():
    # review of #641 (all-us, 2026-12-31): «1 + 1 + … = 31» (30 operations) passed on main and was unverifiable at
    # _MAX_OPS = 20; a chain up to _MAX_OPS operators is evaluated, and a longer one stays unverifiable
    ok = vc.calculations("market size: " + " + ".join(["1"] * 31) + " = 31")
    assert ok and ok[0]["ok"] is True and not ok[0].get("unverifiable"), ok
    long = vc.calculations("market size: " + " + ".join(["1"] * (vc._MAX_OPS + 2)) + f" = {vc._MAX_OPS + 2}")
    assert long and all(not c["ok"] for c in long), long
