"""M-1 (audit 22, all-us 2026-12-31; ledger D-0094): calculate wrote a failed line as «1/0 → خطأ: قسمة على صفر», so
the output did not start with the error mark; toolbox.run derived ok from that prefix and answered ok=True, status
«ok», for a calculation that produced no value (the receipt said success too: gates.post_tool reads the same prefix).

Now: tools.calculate_lines() returns {ok, lines: [{expr, value} | {expr, error}]}; calculate() renders it, and a
program with any failed line starts with the error mark (tool_contract.ERROR_MARK) on its own line, so every reader of
the prefix (toolbox.run, tool_contract.classify, gates.post_tool) derives the same ok from the structured result."""
import asyncio

import pytest

from app import gates, tool_contract, toolbox, tools

OWNER = "o" * 16


def direct(program):
    return asyncio.run(toolbox.run("calculate", {"program": program}, owner=OWNER, can_exec=False))


@pytest.mark.parametrize("program", ["1/0", "hello", "10**10**10"])
def test_a_failed_calculation_is_not_ok(program):
    r = direct(program)
    assert r["ok"] is False and r["status"] == "error", r
    assert r["output"].startswith(tool_contract.ERROR_MARK), r


def test_a_correct_calculation_is_ok():
    r = direct("2+2")
    assert r["ok"] is True and r["status"] == "ok" and r["output"] == "2+2 = 4", r


def test_one_failed_line_in_a_program_makes_it_not_ok_and_keeps_the_good_lines():
    r = direct("a = 2+2\n1/0\na * 3")
    assert r["ok"] is False and r["status"] == "error", r
    assert "a = 4" in r["output"] and "a * 3 = 12" in r["output"] and "قسمة على صفر" in r["output"], r


def test_the_structured_result_is_the_source_of_ok():
    res = tools.calculate_lines("2+2\n1/0\nhello")
    assert res["ok"] is False
    assert res["lines"][0] == {"expr": "2+2", "value": "4"}
    assert set(res["lines"][1]) == {"expr", "error"} and "قسمة على صفر" in res["lines"][1]["error"]
    assert set(res["lines"][2]) == {"expr", "error"}
    assert tools.calculate_lines("2+2") == {"ok": True, "lines": [{"expr": "2+2", "value": "4"}]}


def test_the_post_tool_check_agrees():
    out = asyncio.run(tools.calculate("1/0"))
    assert tool_contract.classify(out) == "error" and gates.post_tool("calculate", {}, out)["ok"] is False
    out = asyncio.run(tools.calculate("2+2"))
    assert tool_contract.classify(out) == "ok" and gates.post_tool("calculate", {}, out)["ok"] is True
