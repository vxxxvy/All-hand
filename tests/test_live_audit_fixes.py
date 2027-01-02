"""Regressions found by the live audit of all 200 compute tools through the production gateway."""
import pytest

from tests.test_jellykit_batch3 import raw

CASES = [
    ("proportion_calculator", {"a": "2", "b": "4", "c": "10"}, "d = 20"),
    ("csv_split_column", {"text": "1,Ali Hasan", "column": "2", "separator": " "}, "1,Ali,Hasan"),
    ("csv_split_column", {"text": "a,bc", "column": "2", "separator": ""}, "a,b,c"),
    ("yaml_to_json", {"text": "a: 1\nb: [x, y, 3]", "indent": "0"}, '{"a":1,"b":["x","y",3]}'),
    ("json_to_tsv", {"json": '[{"a":1,"b":2}]'}, "a\tb\n1\t2"),
    ("json_path", {"json": '{"a":{"b":1}}', "path": "$.a.b"}, "1"),
    ("percentile_calculator", {"numbers": "1,2,3,4,5,6,7,8,9,10", "percentile": "90"}, "9"),
    ("speed_converter", {"value": "36", "from": "km/h", "to": "m/s"}, "= 10"),
    ("case_convert", {"text": "Hello World AGOS", "case": "snake"}, "hello_world_agos"),
    ("case_convert", {"text": "hello big world", "case": "camel"}, "helloBigWorld"),
    ("github_url_parser", {"url": "https://github.com/vxxxvy/All-hand/blob/main/app/main.py"}, "المسار: app/main.py"),
    # minify was documented and read but ignored: nested cells were always compact
    ("json_to_csv", {"json": '[{"a":{"x":1,"y":[1,2]}}]'}, '"{""x"":1,""y"":[1,2]}"'),
    ("json_to_csv", {"json": '[{"a":{"x":1,"y":[1,2]}}]', "minify": "no"}, '"{""x"": 1, ""y"": [1, 2]}"'),
    ("json_to_tsv", {"json": '[{"a":{"x":1}}]'}, 'a\n{"x":1}'),
    ("json_to_tsv", {"json": '[{"a":{"x":1}}]', "minify": "no"}, 'a\n{"x": 1}'),
]


@pytest.mark.parametrize("name,args,needle", CASES)
def test_live_audit_fix(name, args, needle):
    out = raw(name, args)
    assert needle in out, (name, out)


def test_report_nests_task_heading_and_links_restated_figures():
    from app import report
    secs = [{"kind": "summary", "text": "# T\n\n## الملخص\n- السعر بين 9 ريال و20 ريال.\n- هامش 35% مقترح."},
            {"kind": "task", "status": "verified", "title": "جمع البيانات", "text":
             "## مقارنة الأسعار\n| مقهى | 9 ريال | [E2](https://a.example/x) |\n| مقهى | 20 ريال | [E2](https://a.example/x) |\n"
             "### المصادر\n- منيو 2024: https://b.example/2022/10/m.html"}]
    out = report.assemble(secs)
    assert "## جمع البيانات" not in out and "## مقارنة الأسعار" in out and "#### المصادر" in out
    assert "- السعر بين 9 ريال و20 ريال. ([E2](https://a.example/x))" in out
    assert "- هامش 35% مقترح." in out and "35% مقترح. (" not in out  # 35 is not a cited figure: never attributed
    assert "الرابط مؤرخ 2022، لا 2024" in out


def test_paid_platform_model_has_free_chain_behind_it(monkeypatch):
    from app import llm as llm_mod, providers
    monkeypatch.setenv("APP_ACCESS_CODE", "c")
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("AGOS_ALLOW_PAID_MODELS", "1")
    monkeypatch.setenv("LLM_MODEL", "openai/gpt-4.1-mini")
    cfg = llm_mod.resolve_config("platform", None, None, None, "c")
    assert isinstance(cfg, providers.RouterConfig) and cfg.lead.model == "openai/gpt-4.1-mini" and cfg.api_key == "k"

    async def free_members():
        return [llm_mod.LLMConfig("free", "https://free.example", "m", None)]
    monkeypatch.setattr(providers, "members", free_members)
    import asyncio
    r = providers.RouterLLM(cfg)
    asyncio.run(r._ensure())
    assert [m.provider for m in r.chain] == ["platform", "free"] and r.cfg.provider == "platform"


def test_paid_credit_hold_does_not_hold_free_models_of_the_same_key():
    from app import llm as llm_mod
    paid = llm_mod.LLMConfig("platform", "https://openrouter.ai/api/v1", "openai/gpt-4.1-mini", "k")
    free = llm_mod.LLMConfig("openrouter", "https://openrouter.ai/api/v1", "x/y:free", "k")
    assert llm_mod.hold_key(paid) != llm_mod.hold_key(free)


def test_a_sourced_study_is_never_a_simple_plan():
    from app.orchestrator import simple_allowed
    study = "ادرس أسعار القهوة المختصة في جدة وقارن بين ثلاثة خيارات في جدول مع ذكر المصادر."
    assert not simple_allowed(study, [{"role": "researcher"}], True)
    assert not simple_allowed(study, [{"role": "assistant"}], True)
    assert not simple_allowed("x" * 201, [{"role": "assistant"}], True)
    assert simple_allowed("مرحبا، كيف حالك؟", [{"role": "assistant"}], True)
    assert not simple_allowed("مرحبا", [{"role": "assistant"}], False)


# --- no-model research and the free provider's local fallback (owner screenshot 2026-12-21)
def test_offline_open_source_goal_searches_code_in_english():
    import asyncio
    from app.research import manager as m
    r = m.ResearchManager("وكيل ذكاء اصطناعي مفتوح المصدر")
    asyncio.run(r.plan())
    assert r.state["facets"] == {"technology": "critical"}
    assert r.state["subject"]["en"] == "AI agent"
    qs = r._round_queries("technology", 1)
    assert ("AI agent open source", ("web", "code")) in qs
    # re-audit 4, N-10: the goal's own words are added as a query only when search_allowed() accepts the goal
    from app import router
    assert any(q == "وكيل ذكاء اصطناعي مفتوح المصدر" for q, _ in qs) == router.search_allowed("وكيل ذكاء اصطناعي مفتوح المصدر")


def test_english_subject_glossary():
    from app.research import manager as m
    assert m.english_subject("محرك بحث") == "search engine"
    assert m.english_subject("القهوة المختصة جدة") == "specialty coffee Jeddah"
    assert m.english_subject("تحميص القهوة") == ""  # one unknown word: no half name
    assert m.english_subject("كلمات غير معروفة") == ""


def test_free_provider_falls_back_to_local_model(monkeypatch):
    import asyncio
    from app import llm, providers
    monkeypatch.setenv("LOCAL_LLM_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test")
    cfg = llm.resolve_config("free", None, None, None, None)
    client = providers.make_llm(cfg)
    assert isinstance(client, providers.RouterLLM)
    assert client.router.public()["provider"] == "free"

    async def fake_members():
        return [llm.LLMConfig("openrouter", llm.OPENROUTER_BASE, "x:free", "sk-test"),
                llm.LLMConfig("local", "http://127.0.0.1:11434/v1", "agos-qwen3b", None)]
    monkeypatch.setattr(providers, "members", fake_members)
    asyncio.run(client._ensure())
    assert [c.provider for c in client.chain] == ["free", "local"]  # the owner's OpenRouter quota is not spent


def test_free_provider_without_local_stays_plain(monkeypatch):
    from app import llm, providers
    monkeypatch.delenv("LOCAL_LLM_URL", raising=False)
    cfg = llm.resolve_config("free", None, None, None, None)
    assert not isinstance(providers.make_llm(cfg), providers.RouterLLM)


def test_open_source_goal_reads_repositories_first():
    from app.research import manager as m
    r = m.ResearchManager("وكيل ذكاء اصطناعي مفتوح المصدر")
    r.state["facets"] = {"technology": "critical"}
    for i, u in enumerate(["https://agent.sa/", "https://github.com/a/one", "https://github.com/b/two", "https://github.com/topics/x"]):
        r.state["candidates"][m.normalize_url(u)] = {"url": u, "title": u, "snippet": "", "provider": "x", "also": [],
            "published": "", "publisher": "", "hint": "", "abstract": "", "fulltext": [], "doi": "", "facets": ["technology"],
            "rank": i, "headline_only": False}
    got = [c["url"] for c in r.pick("technology", 3)]
    assert got[:2] == ["https://github.com/a/one", "https://github.com/b/two"]


def test_code_host_file_listing_is_not_a_fact_table():
    from app.research import manager as m
    listing = [["Name", "Name", "Last commit message", "Last commit date"], [".github", ".github", "", ""]]
    facts = [["Project", "Stars"], ["eliza", "17000"]]
    assert m.relevant_tables([listing, facts], ["eliza"]) == [facts]


# --- production 650454fbeaf4: a topic goal, a meta plan, an invented draft and unrelated team notes ---

def test_meta_plan_becomes_research_task():
    from app import orchestrator as o
    goal = "وكيل ذكاء اصطناعي مفتوح المصدر"
    meta = [{"id": "t1", "title": "فهم الهدف والتفاصيل الأساسية من المشروع", "role": "assistant", "instructions": "",
             "acceptance": "", "depends_on": [], "decompose": False}]
    out = o.ground_meta(goal, meta)
    assert len(out) == 1 and out[0]["role"] == "researcher" and goal in out[0]["instructions"]
    real = [{"id": "t1", "title": "قارن أطر الوكلاء", "role": "analyst", "depends_on": []}]
    assert o.ground_meta("قارن بين أطر وكلاء الذكاء الاصطناعي مفتوحة المصدر في جدول", real) is real


def test_recent_tasks_only_for_follow_up():
    from app import memory
    items = [{"id": "a", "kind": "task", "content": "طلب المستخدم الاتصال بموصل GitHub", "created_at": 1}]
    assert not memory.recall("وكيل ذكاء اصطناعي مفتوح المصدر", items)
    assert memory.recall("كمّل المهمة السابقة", items)


def test_all_rejected_with_readings_returns_sources(monkeypatch):
    import asyncio
    from app import offline, orchestrator as o
    monkeypatch.setattr(offline, "ENABLED", True)  # off by default (F-15); this test is about the draft when on

    class RM:
        state = {"facets": {}, "readings": {}}
        def gaps(self):
            return []
    reading = {"id": "S1", "url": "https://github.com/x/agent", "title": "Agent", "useful": True, "facets": [],
               "excerpt": "An open source agent."}
    monkeypatch.setattr(o.research_manager if hasattr(o, "research_manager") else __import__("app.research.manager", fromlist=["x"]),
                        "unique_readings", lambda st: [reading])
    orch = o.Orchestrator.__new__(o.Orchestrator)
    orch.rm = RM()
    tasks = [{"id": "t1", "title": "x", "status": "failed", "output": "Spotify December 2023",
              "attempts": [{"verdict": {"issues": ["مختلق"]}}]}]
    text = orch._evidence_draft("وكيل ذكاء اصطناعي مفتوح المصدر", tasks)
    assert "https://github.com/x/agent" in text and "Spotify" not in text and "مختلق" in text


def test_bare_topic_becomes_research_task():
    from app import orchestrator as o
    launch = [{"id": f"t{i}", "title": x, "role": "writer", "depends_on": []}
              for i, x in enumerate(["تحليل السوق", "تحديد الأسعار الأولية للخدمة", "تحديد التسويق الأولي"], 1)]
    out = o.ground_meta("وكيل ذكاء اصطناعي مفتوح المصدر", launch)
    assert len(out) == 1 and out[0]["role"] == "researcher"
    assert o.is_topic("أسعار القهوة المختصة في جدة") is True
    for g in ("اكتب خطة تسويق لمقهى", "كم سعر القهوة؟", "قارن بين أطر الوكلاء", "مرحبا", "مرحبا كيف حالك"):
        assert o.ground_meta(g, launch) is launch
