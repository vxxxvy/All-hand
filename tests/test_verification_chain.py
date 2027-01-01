"""Receipt Ledger, deterministic gates, Chief Auditor and Inspector General (no model, no network)."""
import pytest

from app import gates, receipts
from app import verification_chain as chain


def ledger_with(*items):
    led = receipts.Ledger("run1")
    for tool, args, out in items:
        f = gates.post_tool(tool, args, out)
        led.add("tool", tool, f["ok"], args, out, f, task="t")
    return led


PYTEST_FAIL = "exit=1 — 0.2s\n--- stdout ---\n..F\nFAILED test_a.py::test_x\n2 failed, 1 passed in 0.05s\n"
PYTEST_OK = "exit=0 — 0.2s\n--- stdout ---\n...\n3 passed in 0.02s\n--- ملفات مساحة العمل ---\ncalc.py (30 B)\ntest_calc.py (90 B)"


# ---- ledger

def test_ledger_chain_verifies_and_detects_tampering():
    led = ledger_with(("write_file", {"path": "a.py", "content": "x"}, "كُتب a.py (1 B)."),
                      ("run_shell", {"script": "pytest"}, PYTEST_OK))
    assert led.verify() == (True, None) and len(led) == 2
    stored = led.export()
    assert receipts.Ledger("run1", stored).head == led.head  # survives a restart
    stored[0]["facts"]["files"][0]["path"] = "b.py"
    with pytest.raises(receipts.LedgerBroken):
        receipts.Ledger("run1", stored)
    assert not hasattr(led, "update") and not hasattr(led, "delete")
    view = led.all()[0]
    with pytest.raises(TypeError):
        view["ok"] = False  # read-only view


def test_ledger_masks_secrets_but_keeps_digest():
    led = receipts.Ledger("r")
    rec = led.add("tool", "run_python", True, {"code": "".join(["key='", "sk-or-v1-", "abcdef1234567890" * 2, "'"])}, "exit=0", {})
    assert "sk-or-v1" not in rec["input"] and len(rec["input_sha256"]) == 64


# ---- gates

@pytest.mark.parametrize("tool,args,ok", [
    ("write_file", {"path": "src/app.py", "content": "x"}, True),
    ("write_file", {"path": "../x.py", "content": "x"}, False),
    ("write_file", {"path": "/etc/passwd", "content": "x"}, False),
    ("write_file", {"path": "/workspace/app.py", "content": "x"}, True),
    ("read_file", {"path": "a\x00b"}, False),
    ("fetch_url", {"url": "file:///etc/passwd"}, False),
    ("fetch_url", {"url": "https://example.com/a"}, True),
    ("web_search", {"query": ""}, False),
    ("run_python", {"code": "   "}, False),
    ("run_python", {"code": "print(1)"}, True),
])
def test_pre_tool_gate(tool, args, ok):
    assert gates.pre_tool(tool, args)[0] is ok


def test_post_tool_facts():
    f = gates.post_tool("run_shell", {"script": "pytest"}, PYTEST_FAIL)
    assert not f["ok"] and f["exit"] == 1 and f["tests"]["failed"] == 2 and f["tests"]["passed"] == 1
    f = gates.post_tool("run_python", {"code": "import pandas, os\nfrom yaml import safe_load"},
                        "exit=1 — 0.1s\n--- stderr ---\nModuleNotFoundError: No module named 'pandas'")
    assert f["imports_failed"] == ["pandas"] and f["imports_ok"] == []
    f = gates.post_tool("run_python", {"code": "import json"}, "exit=0 — 0.1s\n--- stdout ---\nok")
    assert f["ok"] and f["imports_ok"] == ["json"]
    f = gates.post_tool("run_python", {"code": "x"}, "Ran 4 tests in 0.001s\n\nFAILED (failures=1)")
    assert f["tests"] == {"passed": 3, "failed": 1, "errors": 0, "skipped": 0, "runner": "pytest/unittest"}
    assert gates.post_tool("write_file", {}, "خطأ: بيئة التنفيذ غير مفعلة")["ok"] is False
    assert gates.post_tool("run_python", {"code": "x"}, "خطأ: تشغيل الكود معطل")["ok"] is False


# ---- chief auditor

def test_file_and_test_claims_match_receipts():
    led = ledger_with(("write_file", {"path": "calc.py", "content": "x"}, "كُتب calc.py (1 B)."),
                      ("run_shell", {"script": "pytest"}, PYTEST_OK))
    good = chain.audit("أنشأت `calc.py` و`test_calc.py`. نجحت 3 اختبارات (3 passed).", led.all())
    assert good["pass"], good["unsupported"]
    bad = chain.audit("أنشأت `calc.py` و`server.py`. نجحت 5 اختبارات.", led.all())
    whys = " ".join(c["why"] for c in bad["unsupported"])
    assert "server.py" in whys and "5" in whys and "calc.py" not in whys.replace("server.py", "")


def test_negated_future_and_code_blocks_are_not_claims():
    out = ("لم أنشئ الملف `x.py` لأن البيئة معطلة. سأنشئ `y.py` لاحقًا. يمكنك كتابة `z.py`.\n"
           "```\n# created file w.py, all tests passed\nimport pandas\n```\nالاختبارات لم تنجح.")
    assert chain.audit(out, []) == {**chain.audit(out, []), "pass": True}


def test_research_prose_is_not_audited_as_code():
    text = "مكتبة جرير متاحة في 50 فرعًا. اجتاز المنتج اختبارات الجودة بنجاح. Jarir library is available nationwide."
    assert chain.audit(text, [], code=False)["pass"]
    assert not chain.audit("all unit tests passed", [], code=False)["pass"]  # software tests stay audited


def test_library_claims():
    led = ledger_with(("run_python", {"code": "import pandas"},
                       "exit=1 — 0.1s\n--- stderr ---\nModuleNotFoundError: No module named 'pandas'"),
                      ("run_python", {"code": "import json"}, "exit=0 — 0.1s\n--- stdout ---\n"))
    a = chain.audit("مكتبة pandas متوافقة. استوردت مكتبة json بنجاح. مكتبة requests متاحة.", led.all(), code=True)
    kinds = {c["claim"].split(":")[0]: c["ok"] for c in a["claims"] if c["kind"] == "library"}
    assert kinds == {"pandas": False, "json": True, "requests": False}


def test_sources_and_figures():
    page = "Revenue was 1,250 million in 2025."
    led = ledger_with(("fetch_url", {"url": "https://ex.com/r"}, page))
    assert chain.audit("الإيرادات 1,250 مليون (المصدر: https://ex.com/r)", led.all())["pass"]
    a = chain.audit("الإيرادات 9,999 مليون (المصدر: https://ex.com/r)", led.all())
    assert not a["pass"] and "9,999" in a["unsupported"][0]["why"]
    a = chain.audit("السوق 40 مليار (المصدر: https://never-read.com/x)", led.all())
    assert not a["pass"] and a["unsupported"][0]["kind"] == "source"
    assert chain.audit("انظر https://never-read.com/x", led.all())["warnings"]  # a bare link is only a warning
    # read by the research manager (not an agent fetch): D-0078, its figures are checked against the saved text the
    # manager passes in `pages`; with no saved text at all they are not supported (no ledger checked them)
    assert chain.audit("السوق 40 مليار (المصدر: https://rm.com/a)", [], run_read=["https://rm.com/a"],
                       pages={"https://rm.com/a": "حجم السوق 40 مليار ريال"})["pass"]
    assert not chain.audit("السوق 40 مليار (المصدر: https://rm.com/a)", [], run_read=["https://rm.com/a"])["pass"]


def test_exec_and_search_claims_need_receipts():
    assert not chain.audit("شغّلت الكود وظهرت النتيجة 42.", [], code=True)["pass"]
    assert not chain.audit("بحثت في الويب عن الأسعار.", [])["pass"]
    led = ledger_with(("web_search", {"query": "q"}, "1. t\n   https://a.com\n"))
    assert chain.audit("بحثت في الويب عن الأسعار.", led.all())["pass"]


# ---- inspector general

def test_inspector_rules():
    led = ledger_with(("run_shell", {"script": "pytest"}, PYTEST_FAIL))
    aud = chain.audit("انتهى العمل.", led.all())
    i = chain.inspect({"pass": True}, aud, led.all(), True, None, "تم التنفيذ بنجاح وكل شيء يعمل.")
    assert not i["pass"] and "فشل" in i["violations"][0]
    i = chain.inspect({"pass": True}, {"pass": True}, [], chain_ok=False)
    assert not i["pass"] and i["halt"]
    lie = chain.audit("أنشأت `ghost.py`.", [])
    i = chain.inspect({"pass": True}, lie, [], True, [lie])
    assert i["halt"] and any("تكرر" in v for v in i["violations"])
    v = chain.combine({"pass": True, "score": 9, "issues": []}, lie, i)
    assert not v["pass"] and v["score"] <= 4 and v["halt"] and v["issues"][0].startswith("المدقق الرئيسي")


def test_inspect_run_downgrades_unproven_done():
    tasks = {"a": {"status": "done", "attempts": [{"verdict": {"pass": True, "chain": {
        "chief_auditor": {"pass": True}, "inspector_general": {"pass": True}}}}]}}
    final = {"chain": {"supervisor": {"pass": True}, "chief_auditor": {"pass": True}, "inspector_general": {"pass": True}}}
    assert chain.inspect_run("done", tasks, final, {"chain_ok": True}) == ("done", [])
    status, why = chain.inspect_run("done", tasks, final, {"chain_ok": False, "broken_at": 2})
    assert status == "partial" and why
    status, why = chain.inspect_run("done", tasks, {"chain": {"chief_auditor": {"pass": False}}}, {"chain_ok": True})
    assert status == "partial" and "الجواب النهائي" in why[0]
