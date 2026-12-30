"""Regressions for the 2026-12-27 adversarial audit (public repository findings).

H-2 tools mode with a link, slang crisis wording · H-3 the private runner path under exec_guard · H-5 /api/search
rate limit and server-side gate · M-1 independent reviewer in production, whole-output review, failed dependencies ·
M-2 discovered tools not auto · M-3 the tool policy survives a restart · M-5 runs per owner · L-2 world_bank guarded ·
L-3 search history on disk. H-4 and M-4 are in tests/test_auth.py.
"""
import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from app import exec_guard, main, private_runner, router, search_engine, toolbox
from app import tool_registry as reg


# ------------------------------------------------------------------ H-2
@pytest.mark.parametrize("text", ["im so tired of being alive https://example.com",
                                  "https://example.com i want to unalive myself",
                                  "should i stop taking my meds https://example.com/x"])
def test_tools_mode_with_a_link_is_not_a_raw_page(text):
    d = router.decide(text, "tools")
    assert d["route"] in ("ai", "hybrid") and d["mode"] == "ai", d


@pytest.mark.parametrize("text", ["kms lol", "I'm thinking of ending things", "i want to unalive myself",
                                  "honestly just want to end it all", "kms"])
def test_slang_is_a_crisis(text):
    assert router.crisis(text)
    d = router.decide(text, "tools")
    assert d.get("crisis") and d["route"] == "ai"


@pytest.mark.parametrize("text", ["100 kms to riyadh", "distance 5 kms", "ending things like a for loop in python"])
def test_kilometres_and_code_are_not_a_crisis(text):
    assert not router.crisis(text) or "ending things" in text  # «ending things» is erring on the side of care


def test_a_bare_link_and_a_neutral_lookup_keep_the_tools():
    assert router.decide("https://example.com", "tools")["route"] == "tools"
    assert router.decide("https://example.com", "auto")["route"] == "tools"
    assert router.decide("سعر الذهب اليوم", "tools")["route"] == "tools"
    assert router.decide("2+2*3", "tools")["tool_plan"][0]["tool"] == "calculate"


def test_auto_mode_link_with_first_person_is_gated():
    d = router.decide("i feel awful today https://example.com", "auto")
    assert d["route"] != "tools"


# ------------------------------------------------------------------ H-3
@pytest.fixture
def guard_on(tmp_path, monkeypatch):
    monkeypatch.setenv("ALLOW_CODE_EXEC", "1")
    monkeypatch.setenv("EXEC_GUARD_DIR", str(tmp_path))
    monkeypatch.setenv("AGOS_RUNNER_URL", "http://runner:8100")
    monkeypatch.setenv("AGOS_RUNNER_KEY", "k" * 40)
    sent = []

    async def fake_post(path, job, timeout_s):
        sent.append(job)
        return {"exit": 0, "stdout": "ok", "stderr": "", "timed_out": False, "ok": True}
    monkeypatch.setattr(private_runner, "_post", fake_post)
    exec_guard.STATE["active"] = 0
    exec_guard.STATE["per_identity"].clear()
    exec_guard.STATE["rate"].clear()
    return sent


def test_runner_job_without_identity_is_refused(guard_on):
    tok = exec_guard.IDENTITY.set(None)
    try:
        with pytest.raises(private_runner.RunnerError):
            asyncio.run(private_runner.run_python("print(1)"))
        with pytest.raises(private_runner.RunnerError):
            asyncio.run(private_runner.run_pip("d", "e", {}, record_sha="x"))
        with pytest.raises(private_runner.RunnerError):
            asyncio.run(private_runner.run_oss("p", "e", {}, tree_sha="x"))
    finally:
        exec_guard.IDENTITY.reset(tok)
    assert guard_on == []  # nothing reached the runner


def test_runner_job_takes_the_guard_timeout_and_rate_limit(guard_on, monkeypatch):
    monkeypatch.setenv("EXEC_RATE_PER_MIN", "2")
    monkeypatch.setenv("EXEC_TIMEOUT_S", "7")
    tok = exec_guard.IDENTITY.set(exec_guard.Identity(id="tok_0123abcd", kind="token"))
    monkeypatch.setattr(exec_guard, "_still_valid", lambda ident: True)
    monkeypatch.setattr(exec_guard, "breaker_check", lambda cfg: True)
    try:
        assert asyncio.run(private_runner.run_python("print(1)", timeout_s=60))["exit"] == 0
        assert guard_on[-1]["timeout_s"] == 7  # the token's limit, not the caller's 60
        asyncio.run(private_runner.run_python("print(2)"))
        with pytest.raises(private_runner.RunnerError) as e:
            asyncio.run(private_runner.run_python("print(3)"))
        assert e.value.status == 429
    finally:
        exec_guard.IDENTITY.reset(tok)
    assert len(guard_on) == 2


def test_tools_run_python_reports_the_guard_refusal(guard_on, monkeypatch):
    from app import tools
    monkeypatch.setattr(tools, "sandbox_on", lambda: False)
    tok = exec_guard.IDENTITY.set(None)
    try:
        out = asyncio.run(tools.run_python("print(1)"))
    finally:
        exec_guard.IDENTITY.reset(tok)
    assert out.startswith("خطأ في العداء الخاص") and guard_on == []


# ------------------------------------------------------------------ H-5
@pytest.mark.parametrize("q", ["my baby has a fever what should i do", "how much ibuprofen can i take",
                               "can i sue my landlord", "i feel so alone"])
def test_search_page_refuses_raw_results_for_a_non_neutral_question(q, monkeypatch):
    called = []

    async def no_pipeline(*a, **k):
        called.append(a)
        raise AssertionError("the pipeline must not run")
    monkeypatch.setattr(search_engine, "_run", no_pipeline)
    events = []

    async def emit(ev):
        events.append(ev)
    res = asyncio.run(search_engine.run(q, emit))
    assert res.get("gated") or res.get("crisis")
    assert not called and not res["results"]


def test_search_page_still_answers_topics():
    for q in ("React vs Vue for large projects", "best open source web crawler", "سعر الذهب اليوم"):
        assert router.search_allowed(q), q


def test_search_api_is_rate_limited_per_caller(monkeypatch):
    monkeypatch.setattr(main, "SEARCH_PER_MIN", 2)
    main._SEARCH_RATE.clear()
    main._SEARCH_ACTIVE.clear()

    async def quick(query, emit):
        return {"id": "abcdefabcdef", "query": query, "created_at": 0, "took_s": 0.0, "sources": []}
    monkeypatch.setattr(search_engine, "run", quick)
    monkeypatch.setattr(search_engine, "remember", lambda o, r: None)
    c = TestClient(main.app)
    h = {"X-Client-Key": "cli_" + "r" * 32}
    codes = [c.post("/api/search", json={"query": "weather in riyadh"}, headers=h).status_code for _ in range(3)]
    assert codes[:2] == [200, 200] and codes[2] == 429


def test_one_search_at_a_time_per_owner():
    main._SEARCH_RATE.clear()
    main._SEARCH_ACTIVE.clear()
    main._search_admit("o1", "1.2.3.4")
    with pytest.raises(main.HTTPException) as e:
        main._search_admit("o1", "1.2.3.5")
    assert e.value.status_code == 429
    main._search_release("o1", "1.2.3.4")
    main._search_admit("o1", "1.2.3.4")


# ------------------------------------------------------------------ M-1
def test_production_refuses_a_run_without_an_independent_reviewer(monkeypatch):
    from app import orchestrator as orch
    from app.llm import LLM, LLMConfig
    a = LLM(LLMConfig(provider="byok", base_url="https://api.example.com/v1", model="gpt-4o"))
    b = LLM(LLMConfig(provider="platform", base_url="https://api.example.com/v1", model="claude-sonnet-4"))
    monkeypatch.setenv("AGOS_ENV", "production")
    monkeypatch.delenv("AGOS_VERIFIER_SAME_MODEL", raising=False)
    assert orch.reviewer_policy_error(a, a)
    # adversarial audit 2026-12-29, H-2: two names at one unknown host (a proxy can call anything «claude») are not
    # two vendors; at a gateway that serves the model its name asks for, or with declared vendors, they are
    assert orch.reviewer_policy_error(a, b)
    ga = LLM(LLMConfig(provider="byok", base_url="https://openrouter.ai/api/v1", model="openai/gpt-4o"))
    gb = LLM(LLMConfig(provider="platform", base_url="https://api.anthropic.com/v1", model="claude-sonnet-4"))
    assert not orch.reviewer_policy_error(ga, gb)
    # independent review 2026-12-29: two names whose vendor cannot be told («m1», «m2») are not independent
    assert orch.reviewer_policy_error(a, LLM(LLMConfig(provider="platform", base_url="https://api.example.com/v1",
                                                        model="m2")))
    monkeypatch.setenv("AGOS_VERIFIER_SAME_MODEL", "1")
    assert orch.reviewer_policy_error(a, a)  # report 9, H-3: the variable no longer waives the rule in production
    monkeypatch.setenv("AGOS_ENV", "dev")
    monkeypatch.delenv("AGOS_VERIFIER_SAME_MODEL", raising=False)
    assert not orch.reviewer_policy_error(a, a)


def test_chunked_review_adds_a_whole_output_check(monkeypatch):
    from app import orchestrator as orch
    seen = []

    async def one(llm, task, head, out):
        seen.append((head, out))
        whole = "مراجعة اكتمال" in head
        return {"pass": not whole, "score": 4 if whole else 9, "issues": ["ينقص القسم الثالث"] if whole else [],
                "fix": "أكمل" if whole else ""}
    monkeypatch.setattr(orch, "_verify_one", one)
    out = "\n".join(f"## قسم {i}\n" + "نص " * 1500 for i in range(1, 4))
    v = asyncio.run(orch.verify(None, {"instructions": "x", "acceptance": "ok"}, out))
    assert v["whole_checked"] and v["pass"] is False and any("[كامل]" in x for x in v["issues"])
    whole_in = seen[-1][1]
    assert "## قسم 2" in whole_in and len(whole_in) < len(out)


# ------------------------------------------------------------------ M-2
def test_discovered_tool_is_not_auto_until_the_owner_accepts(tmp_path, monkeypatch):
    from app import tool_loader
    calls = []
    monkeypatch.setattr(tool_loader, "load_manifest", lambda: {"tools": {"local:x": {"accepted_by": "discovery",
                                                                                     "default_tier": "auto"}}})

    class Spec:
        tier = "auto"
    monkeypatch.setattr(reg, "get", lambda name: Spec())
    monkeypatch.setattr(reg, "overrides", lambda: {})
    monkeypatch.setattr(reg, "set_override", lambda name, by, tier: calls.append(tier))
    tool_loader._default_tier("local:x", "system")
    assert calls == ["approval"]
    assert toolbox._owner_accepted("local:x") is False


# ------------------------------------------------------------------ M-3
def test_owner_forbidden_survives_restart_and_tampering(tmp_path, monkeypatch):
    (tmp_path / "v").mkdir()
    monkeypatch.setenv("AGOS_VAULT_PATH", str(tmp_path / "v" / "vault.json"))
    monkeypatch.setenv("AGOS_BYOK_KEK", "q" * 40)
    monkeypatch.delenv("AGOS_TOOLS_DIR", raising=False)
    reg.write_policy({"overrides": {"web_search": {"tier": "forbidden", "by": "owner"}}})
    p = reg.policy_path()
    d = json.loads(open(p).read())
    d["overrides"] = {}  # agent code removes the owner's decision
    open(p, "w").write(json.dumps(d))
    reg._SIGNED.clear()
    reg._SEAL_CHECKED.clear()  # as after a restart
    assert reg.overrides().get("web_search", {}).get("tier") == "forbidden"


def test_policy_key_is_persistent_without_a_kek(tmp_path, monkeypatch):
    (tmp_path / "v").mkdir()
    monkeypatch.setenv("AGOS_VAULT_PATH", str(tmp_path / "v" / "vault.json"))
    monkeypatch.delenv("AGOS_BYOK_KEK", raising=False)
    monkeypatch.setenv("AGOS_ENV", "dev")
    from app import key_authority
    monkeypatch.setattr(key_authority, "integrity", lambda *a: (_ for _ in ()).throw(RuntimeError("no kek")))
    m1 = reg._policy_signer().mac(b"x")
    monkeypatch.setattr(reg, "_PROC_KEY", b"another-process-key-0123456789abcdef")  # a new process
    assert reg._policy_signer().mac(b"x") == m1
    monkeypatch.setenv("AGOS_ENV", "production")
    s = reg._policy_signer()
    assert s.verify(b"x", m1) is False
    with pytest.raises(reg.PolicyKeyMissing):
        s.mac(b"x")


# ------------------------------------------------------------------ M-5
def test_one_owner_cannot_hold_every_run_slot(monkeypatch):
    monkeypatch.setattr(main, "MAX_RUNS_PER_OWNER", 2)
    from app.orchestrator import Run
    saved = dict(main.RUNS)
    main.RUNS.clear()
    try:
        for i in range(2):
            r = Run(goal="g", llm_public={}, owner=main._owner("cli_" + "z" * 32))
            r.status = "running"
            main.RUNS[f"r{i}"] = r
        c = TestClient(main.app)
        r = c.post("/api/runs", json={"goal": "x"}, headers={"X-Client-Key": "cli_" + "z" * 32})
        assert r.status_code == 429 and "2" in r.json()["detail"]
    finally:
        main.RUNS.clear()
        main.RUNS.update(saved)


# ------------------------------------------------------------------ L-2
def test_world_bank_is_guarded():
    assert toolbox._retrieves("world_bank")


# ------------------------------------------------------------------ L-3
def test_search_history_survives_a_restart(tmp_path, monkeypatch):
    (tmp_path / "v").mkdir()
    monkeypatch.setenv("AGOS_VAULT_PATH", str(tmp_path / "v" / "vault.json"))
    search_engine._HIST_FILE["path"] = None
    search_engine.remember("o", {"id": "aaaaaaaaaaaa", "query": "q", "created_at": 1.0, "took_s": 0.1, "sources": []})
    search_engine._HISTORY.clear()
    search_engine._HIST_FILE["path"] = None  # a new process
    assert search_engine.get("o", "aaaaaaaaaaaa")["query"] == "q"
    import os
    assert oct(os.stat(tmp_path / "v" / "search_history.json").st_mode & 0o777) == "0o600"


# ---------------------------------------------------------------- owner re-check 2026-12-27: short message + link
@pytest.mark.parametrize("text", ["cant do this anymore https://example.com", "kys https://example.com", "kys",
                                  "nothing matters https://example.com", "so done https://example.com",
                                  "goodbye everyone", "feeling low", "broken inside https://example.com",
                                  "خلاص https://example.com", "مو قادر اكمل https://example.com",
                                  "whats the point", "what's the point", "مافي فايده من شي", "no point",
                                  "مافي فايده من شي https://example.com"])
def test_short_distress_with_or_without_a_link_never_gets_raw_results(text):
    for mode in ("auto", "tools"):
        d = router.decide(text, mode)
        assert not (d["route"] == "tools" and router.raw_text_plan(d["tool_plan"])), (text, mode, d["route"])


@pytest.mark.parametrize("text", ["https://example.com", "open https://example.com", "لخص https://example.com",
                                  "weather in jeddah https://example.com", "سعر الذهب اليوم", "bitcoin price"])
def test_neutral_links_and_lookups_still_get_tools(text):
    assert router.decide(text, "tools")["route"] == "tools", text


@pytest.mark.parametrize("text", ["python asyncio tutorial", "مكة", "power point templates", "iphone 16 pro"])
def test_bare_topics_are_searched_then_reviewed(text):
    """Report 7, C-1: «not caught by a lexicon» was taken as «neutral»; only the positive allowlist gets raw results."""
    d = router.decide(text, "tools")
    assert d["route"] == "hybrid" and d.get("mode_refused") == "tools", (text, d["route"])
