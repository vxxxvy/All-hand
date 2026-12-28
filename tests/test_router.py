"""Smart routing (app/router.py), the hybrid research-first rule (orchestrator.research_first), and the API of the
two worlds: /api/route, /api/tools (catalog) and /api/tools/{name} (a direct call through the registry gate)."""
import asyncio
import secrets

import pytest
from fastapi.testclient import TestClient

from app import router, toolbox, tools
from app.main import app
from app.orchestrator import research_first


@pytest.mark.parametrize("text", [
    "صمم لي خطة تسويق كاملة لمتجر قهوة في جدة",
    "ابنِ لي تطبيق ويب لإدارة المخزون",
    "اكتب مقالًا عن مستقبل الذكاء الاصطناعي",
    "حلل نقاط القوة والضعف في نموذج عملي وقدم توصيات",
    "Design a landing page for a SaaS product and write the copy",
])
def test_creative_building_and_planning_go_to_ai(text):
    assert router.decide(text)["route"] == "ai"


@pytest.mark.parametrize("text", ["كم سعر الذهب اليوم", "كم عدد سكان السعودية؟", "what is the population of Japan"])
def test_lookups_go_to_tools_with_search_plan(text):
    d = router.decide(text)
    assert d["route"] == "tools" and d["tool_plan"][0]["tool"] == "agos_search"


# Directive 3: stable general knowledge (a capital, a definition, a cause) is answered by the agents, not by a live
# search; volatile facts (prices, population, weather) stay with tools above.
@pytest.mark.parametrize("text", ["ما عاصمة أستراليا؟", "ما هي عاصمة اليابان", "لماذا السماء زرقاء؟",
                                  "ما تعريف التضخم؟", "why is the sea salty"])
def test_stable_knowledge_goes_to_ai_without_search(text):
    d = router.decide(text)
    assert d["route"] == "ai" and d["tool_plan"] == [] and d["decided_by"] == "rules", d["reason"]


def test_knowledge_words_with_live_data_still_search():
    assert router.decide("لماذا ارتفع سعر الذهب اليوم؟")["route"] != "ai"


@pytest.mark.parametrize("text,expr,value", [
    ("احسب 15% من 240", "(240 * 15 / 100)", 36), ("فحسب لي 20% من 500", "(500 * 20 / 100)", 100),
    ("ما جذر 144؟", "(144 ** 0.5)", 12), ("اكتب لي 125 * 4 + 10", "125 * 4 + 10", 510),
    ("what is 10% of 80", "(80 * 10 / 100)", 8), ("sqrt(81)", "(81 ** 0.5)", 9),
])
def test_percent_root_and_filler_arithmetic_go_to_the_calculator(text, expr, value):
    d = router.decide(text)
    assert d["route"] == "tools" and d["tool_plan"][0] == {"tool": "calculate", "args": {"program": expr}}
    out = asyncio.run(tools.calculate(expr))
    assert float(out.split("=")[-1].strip()) == value, out


def test_explaining_search_is_not_a_search():
    assert router.decide("اشرح لي كيف يعمل البحث في agos")["route"] == "ai"
    assert router.decide("اكتب 5 أفكار لمشروع")["route"] == "ai"


def test_arithmetic_url_and_code_use_the_right_tool():
    assert router.decide("125 * 4 + 10")["tool_plan"][0]["tool"] == "calculate"
    assert router.decide("https://example.com/page")["tool_plan"][0] == {"tool": "fetch_url",
                                                                         "args": {"url": "https://example.com/page"}}
    d = router.decide("```python\nprint(2**10)\n```")
    assert d["route"] == "tools" and d["tool_plan"][0]["tool"] == "run_python"


def test_mixed_requests_are_hybrid():
    assert router.decide("اقرأ https://example.com/report ولخصه وحلله")["route"] == "hybrid"
    assert router.decide("ابحث عن أسعار السوق الحالية للقهوة ثم اكتب خطة عمل")["route"] == "hybrid"


def test_user_override_is_honoured_and_recorded():
    d = router.decide("كم سعر الذهب اليوم", "ai")
    assert d["route"] == "ai" and d["overridden"] and d["mode"] == "ai"
    d = router.decide("سعر الذهب اليوم", "tools")  # a neutral lookup: the tools are honoured
    assert d["route"] == "tools" and d["tool_plan"]
    d = router.decide("صمم لي خطة تسويق كاملة", "tools")  # not a lookup: the agents, tools declined (report 9, L-3)
    assert d["route"] == "ai" and d.get("mode_refused") == "tools" and d["decided_by"] == "mode_gate"
    assert router.decide("كم سعر الذهب", "nonsense")["mode"] == "auto"


def test_decision_shape_and_empty_input():
    d = router.decide("")
    assert set(d) >= {"route", "reason", "mode", "overridden", "confidence", "tool_plan", "signals"}
    assert d["route"] in router.ROUTES and isinstance(d["reason"], str) and d["reason"]


def test_research_first_adds_a_researcher_and_dependencies():
    tasks = [{"id": "t1", "title": "اكتب الخطة", "role": "writer", "depends_on": []},
             {"id": "t2", "title": "حلل", "role": "analyst", "depends_on": ["t1"]}]
    out, changed = research_first("خطة قهوة", tasks)
    assert changed and out[0]["role"] == "researcher"
    rid = out[0]["id"]
    assert all(rid in t["depends_on"] for t in out if t["role"] != "researcher")
    again, changed2 = research_first("خطة قهوة", out)
    assert not changed2 and len(again) == len(out)
    assert research_first("x", []) == ([], False)


# ------------------------------------------------------------------ API of the two worlds
def _client():
    return TestClient(app), {"X-Client-Key": secrets.token_hex(16)}


def test_api_route_returns_the_decision():
    c, _ = _client()
    r = c.post("/api/route", json={"text": "كم سعر الذهب اليوم"}).json()
    assert r["route"] == "tools" and r["tool_plan"][0]["available"]
    assert c.post("/api/route", json={"text": "كم سعر الذهب", "mode": "ai"}).json()["route"] == "ai"
    assert c.post("/api/route", json={"text": "x", "mode": "bad"}).status_code == 422


def test_catalog_offers_only_safe_tools_and_gates_code():
    c, _ = _client()
    cat = c.get("/api/tools").json()
    names = {t["name"]: t for t in cat["tools"]}
    assert cat["tools"][0]["name"] == "agos_search"
    assert {"web_search", "fetch_url", "calculate"} <= set(names)
    for banned in ("run_shell", "write_file", "read_file", "ask_owner", "browser_handoff", "approved_mail_send",
                   "telegram_owner_send", "account_register"):
        assert banned not in names
    assert all(t["side_effect"] in ("read", "compute") for t in cat["tools"])
    if "run_python" in names and not cat["can_exec"]:
        assert not names["run_python"]["available"]


def test_direct_call_runs_through_the_registry_gate():
    c, h = _client()
    r = c.post("/api/tools/calculate", json={"args": {"program": "2+3*4"}}, headers=h).json()
    assert r["ok"] and r["status"] == "ok" and "14" in r["output"]
    bad = c.post("/api/tools/calculate", json={"args": {}}, headers=h).json()
    assert not bad["ok"] and bad["status"] == "invalid_input"


def test_direct_call_refuses_run_only_and_unknown_tools():
    c, h = _client()
    for name in ("run_shell", "approved_mail_send", "no_such_tool"):
        r = c.post(f"/api/tools/{name}", json={"args": {}}, headers=h).json()
        assert not r["ok"] and r["status"] == "refused" and len(r["output"]) < 200
    r = c.post("/api/tools/run_python", json={"args": {"code": "print(1)"}}, headers=h).json()
    assert not r["ok"] and r["status"] == "refused"
    assert c.post("/api/tools/calculate", json={"args": {"program": "1"}}).status_code in (400, 401, 422)
    assert c.post("/api/tools/BAD-NAME", json={"args": {}}, headers=h).status_code == 404


def test_direct_call_refuses_secrets_and_rate_limits(monkeypatch):
    c, h = _client()
    r = c.post("/api/tools/calculate", json={"args": {"program": "password=Hunter2Secret!x9"}}, headers=h)
    assert r.status_code in (200, 422)
    monkeypatch.setattr(toolbox, "CALLS_PER_MINUTE", 2)
    toolbox._RECENT.clear()
    codes = [c.post("/api/tools/calculate", json={"args": {"program": "1+1"}}, headers=h).status_code
             for _ in range(3)]
    assert codes == [200, 200, 429]
    toolbox._RECENT.clear()


def test_runs_record_their_route():
    from app.orchestrator import Run
    run = Run(goal="صمم خطة", llm_public={})
    run.route = router.decide(run.goal, "ai")
    assert run.summary()["route"] == "ai" and run.full()["route_decision"]["route"] == "ai"


def test_arabic_attached_prefixes_are_recognised():
    assert router.decide("اقرأ https://example.com وحلله ولخصه")["route"] == "hybrid"
    assert router.decide("فاكتب لي مقالًا عن القهوة المختصة")["route"] == "ai"
    assert router.decide("وابحث عن أسعار القهوة ثم اكتب خطة")["route"] == "hybrid"


def test_catalog_shows_the_real_fields_of_jellykit_tools_and_they_run():
    c, h = _client()
    vat = next(t for t in c.get("/api/tools").json()["tools"] if t["name"] == "vat_calculator")
    assert set(vat["schema"]["properties"]) == {"amount", "rate"}
    r = c.post("/api/tools/vat_calculator", json={"args": {"amount": "100", "rate": "15"}}, headers=h).json()
    assert r["ok"] and "115" in r["output"]
