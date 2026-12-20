"""Free-first model router (app/providers.py) and the auto-resumer (app/resumer.py)."""
import asyncio
import time

import httpx
import pytest

from app import llm as llm_mod
from app import main, providers, resumer, store


@pytest.fixture(autouse=True)
def clean(monkeypatch, tmp_path):
    llm_mod._HOLDS.clear()
    llm_mod._PACERS.clear()
    providers._MODELS.update(at=0.0, free=[])
    for k in ("OPENROUTER_API_KEY", "GEMINI_API_KEY", "GROQ_API_KEY", "AGOS_ALLOW_PAID_MODELS"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AGOS_VAULT_PATH", str(tmp_path / "vault.json"))
    monkeypatch.setenv("FREE_LLM_INTERVAL", "0")
    yield
    providers.TRANSPORT = None
    llm_mod._HOLDS.clear()


def _models_transport(ids):
    def h(req):
        return httpx.Response(200, json={"data": [
            {"id": i, "context_length": 128000, "pricing": {"prompt": "0" if i.endswith(":free") else "0.000001",
                                                            "completion": "0" if i.endswith(":free") else "0.000002"}}
            for i in ids]})
    return httpx.MockTransport(h)


def test_free_model_discovery_keeps_only_free_and_prefers_strong():
    providers.TRANSPORT = _models_transport(["openai/gpt-4.1-mini", "some/tiny:free", "deepseek/deepseek-chat-v3:free"])
    got = asyncio.run(providers.free_openrouter_models())
    assert got == ["deepseek/deepseek-chat-v3:free", "some/tiny:free"]  # the paid model is never listed


def test_free_model_discovery_drops_audio_and_image_generators():
    """Production 2026-12-20: OpenRouter listed google/lyria-4 (music) as free; in the chain it failed every
    planning call (HTTP 400: requires modalities audio). Only text-in/text-out models may enter the chain."""
    rows = [
        {"id": "google/lyria-4", "pricing": {"prompt": "0", "completion": "0"}, "context_length": 131072,
         "architecture": {"input_modalities": ["text"], "output_modalities": ["text", "audio"]}},
        {"id": "img/gen:free", "pricing": {"prompt": "0", "completion": "0"}, "context_length": 64000,
         "architecture": {"modality": "text->image"}},
        {"id": "deepseek/deepseek-chat-v3:free", "pricing": {"prompt": "0", "completion": "0"}, "context_length": 128000,
         "architecture": {"input_modalities": ["text", "image"], "output_modalities": ["text"]}},
        {"id": "some/tiny:free", "pricing": {"prompt": "0", "completion": "0"}, "context_length": 64000},
    ]
    providers.TRANSPORT = httpx.MockTransport(lambda req: httpx.Response(200, json={"data": rows}))
    got = asyncio.run(providers.free_openrouter_models(limit=10))
    assert got == ["deepseek/deepseek-chat-v3:free", "some/tiny:free"]


def test_platform_paid_model_is_refused_without_owner_approval(monkeypatch):
    monkeypatch.setenv("APP_ACCESS_CODE", "c")
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("LLM_MODEL", "openai/gpt-4.1-mini")
    cfg = llm_mod.resolve_config("platform", None, None, None, "c")
    assert isinstance(cfg, providers.RouterConfig) and cfg.public()["refused_paid_model"] == "openai/gpt-4.1-mini"
    monkeypatch.setenv("AGOS_ALLOW_PAID_MODELS", "1")
    assert llm_mod.resolve_config("platform", None, None, None, "c").model == "openai/gpt-4.1-mini"


def test_auto_needs_the_owner_code(monkeypatch):
    monkeypatch.setenv("APP_ACCESS_CODE", "c")
    with pytest.raises(llm_mod.LLMError):
        llm_mod.resolve_config("auto", None, None, None, "wrong")
    with pytest.raises(llm_mod.LLMError):
        llm_mod.resolve_config("auto", None, None, None, "رمز")  # non-ASCII must not crash the comparison
    assert llm_mod.resolve_config("auto", None, None, None, "c").provider == "auto"


def _chain_llm(monkeypatch, answers: dict):
    """A router whose providers answer from `answers`: provider base_url -> list of (status, body)."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-key")
    monkeypatch.setenv("GROQ_API_KEY", "gq-key")
    monkeypatch.setenv("AGOS_GROQ_INTERVAL", "0")
    providers.TRANSPORT = _models_transport(["deepseek/deepseek-chat-v3:free"])
    seen = []

    def h(req: httpx.Request):
        host = req.url.host
        seen.append((host, req.headers.get("authorization", "")))
        status, body = answers[host].pop(0) if len(answers[host]) > 1 else answers[host][0]
        if status == 200:
            return httpx.Response(200, json={"choices": [{"message": {"content": body}, "finish_reason": "stop"}]})
        return httpx.Response(status, text=body)

    r = providers.RouterLLM(providers.router_config())
    r._client = httpx.AsyncClient(transport=httpx.MockTransport(h))
    return r, seen


def test_quota_spent_switches_to_next_free_provider_and_keeps_counting(monkeypatch):
    r, seen = _chain_llm(monkeypatch, {
        "openrouter.ai": [(429, "Rate limit exceeded: free-models-per-day. Resets in 10 hours")],
        "api.groq.com": [(200, "جواب من groq")],
        "text.pollinations.ai": [(200, "x")],
    })
    switches = []

    async def on(sw):
        switches.append(sw)
    r.on_switch = on

    async def go():
        a = await r.chat([{"role": "user", "content": "مرحبا"}])
        b = await r.chat([{"role": "user", "content": "ثانية"}])
        return a, b
    a, b = asyncio.run(go())
    assert a == b == "جواب من groq"
    assert switches and switches[0]["reason"] == "quota_exhausted" and switches[0]["to"].startswith("groq:")
    assert r.usage.calls == 2 and r.usage.by_provider == {"groq:llama-3.3-70b-versatile": 2}
    assert sum(1 for h, _ in seen if h == "openrouter.ai") == 1  # the spent provider is not asked again
    assert all(("or-key" in a) == (h == "openrouter.ai") for h, a in seen)  # each key only goes to its own provider


def test_all_providers_spent_pauses_with_the_earliest_return(monkeypatch):
    r, _ = _chain_llm(monkeypatch, {
        "openrouter.ai": [(429, "free-models-per-day. Resets in 2 hours")],
        "api.groq.com": [(429, "tokens per day limit reached. Resets in 5 hours")],
        "text.pollinations.ai": [(402, "FREE_LIMIT daily quota")],
    })
    with pytest.raises(llm_mod.ModelPaused) as e:
        asyncio.run(r.chat([{"role": "user", "content": "x"}]))
    assert e.value.kind == "quota_exhausted"
    assert e.value.resume_after and e.value.resume_after < time.time() + 3 * 3600  # OpenRouter's 2 hours, the earliest


def test_bad_request_is_tried_on_one_more_model_only(monkeypatch):
    """Refused by two models: the request is at fault, it is not sent to every provider."""
    r, seen = _chain_llm(monkeypatch, {"openrouter.ai": [(400, "bad request")], "api.groq.com": [(400, "bad request")],
                                        "text.pollinations.ai": [(200, "no")]})
    with pytest.raises(llm_mod.LLMError):
        asyncio.run(r.chat([{"role": "user", "content": "x"}]))
    assert {h for h, _ in seen} == {"openrouter.ai", "api.groq.com"}


def test_model_that_refuses_plain_chat_switches(monkeypatch):
    """Production 2026-12-20: a tools-only free model answered 400 to every plain chat request and the run failed."""
    r, seen = _chain_llm(monkeypatch, {
        "openrouter.ai": [(400, "The toolcall model requires a non-empty 'tools' array")],
        "api.groq.com": [(200, "جواب")], "text.pollinations.ai": [(200, "no")]})
    switches = []

    async def on(sw):
        switches.append(sw)
    r.on_switch = on
    assert asyncio.run(r.chat([{"role": "user", "content": "x"}])) == "جواب"
    assert switches and switches[0]["reason"] == "model_refused_request" and switches[0]["to"].startswith("groq:")


def test_free_model_discovery_drops_tool_only_routers():
    rows = [{"id": i, "pricing": {"prompt": "0", "completion": "0"}, "context_length": 100000,
             "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]}}
            for i in ("scaledown/toolcall-fast:free", "openrouter/free", "some/new-model:free")]
    providers.TRANSPORT = httpx.MockTransport(lambda req: httpx.Response(200, json={"data": rows}))
    assert asyncio.run(providers.free_openrouter_models(limit=10)) == ["openrouter/free", "some/new-model:free"]


# ------------------------------------------------------------------ auto-resume
NOW = 1_800_000_000.0


def _row(**kw):
    return {"id": "abcabcabcabc", "status": "paused_quota", "llm": {"provider": "free"},
            "pause": {"resume_after": NOW - 3600, "at": NOW - 7200}, **kw}


def test_due_rules():
    assert resumer.due(_row(), NOW) == (True, "due")
    assert resumer.due(_row(pause={"resume_after": NOW - 60}), NOW)[1] == "not_yet"  # waits DELAY after the reset
    assert resumer.due(_row(resumed_by="ffffffffffff"), NOW)[1] == "already_resumed"
    assert resumer.due(_row(auto_resume=False), NOW)[1] == "opted_out"
    assert resumer.due(_row(llm={"provider": "byok"}), NOW)[1] == "needs_user_key"  # the user's key is never stored
    assert resumer.due(_row(status="done"), NOW)[1] == "not_paused"


def test_check_once_resumes_once_and_marks_the_prior(monkeypatch):
    owner = "o" * 64
    prior = {"id": "abcabcabcabc", "goal": "دراسة", "status": "paused_quota", "owner": owner, "llm": {"provider": "free"},
             "pause": {"resume_after": NOW - 3600}, "tasks": {}, "events": []}
    db = {"abcabcabcabc": dict(prior)}

    async def list_paused(limit=20, interrupted=False):
        return [{"id": k, "status": v["status"], "pause": v.get("pause"), "llm": v.get("llm"),
                 "resumed_by": v.get("resumed_by")} for k, v in db.items() if v["status"].startswith("paused")]

    async def load(i):
        return dict(db[i]) if i in db else None

    async def save(d):
        db[d["id"]] = {**db.get(d["id"], {}), **d}
        return True

    async def claim(prior_id, new_id):  # the conditional update of store.claim_continuation
        if db[prior_id].get("resumed_by") not in (None, new_id):
            return False
        db[prior_id]["resumed_by"] = new_id
        return True
    monkeypatch.setattr(store, "claim_continuation", claim)
    monkeypatch.setattr(store, "list_paused", list_paused)
    monkeypatch.setattr(store, "load", load)
    monkeypatch.setattr(store, "load_checked", load)  # the API reads through load_checked (F4: unreadable != missing)
    monkeypatch.setattr(store, "save", save)
    monkeypatch.setattr(store, "enabled", lambda: True)
    started = []

    class Orch:
        def __init__(self, run, llm, persist=None, prior=None):
            started.append(prior["id"])

        async def execute(self):
            self_run = None  # noqa: F841

    monkeypatch.setattr(main, "Orchestrator", Orch)
    monkeypatch.setattr(main, "LLM", lambda cfg: type("L", (), {"close": lambda s: asyncio.sleep(0)})())
    main.RUNS.clear()

    async def go():
        a = await resumer.check_once(NOW)
        await asyncio.sleep(0.05)
        b = await resumer.check_once(NOW)  # the prior now says resumed_by: not resumed twice
        return a, b
    a, b = asyncio.run(go())
    assert len(a) == 1 and b == [] and started == ["abcabcabcabc"]
    assert db["abcabcabcabc"]["resumed_by"] == a[0]
    assert main.RUNS[a[0]].source == "auto_resume" and main.RUNS[a[0]].auto_resumes == 1
    assert main.RUNS[a[0]].owner == owner  # same owner: it appears in the owner's history


def test_free_hold_is_read_back_from_stored_pauses():
    rows = [_row(id="old000000001", pause={"resume_after": NOW - 86400, "at": NOW - 90000, "kind": "quota_exhausted"}),
            _row(id="new000000001", pause={"resume_after": NOW + 3600, "at": NOW - 60, "kind": "quota_exhausted"})]
    assert resumer.free_hold_until(rows, NOW) == NOW + 3600
    # a router run is not held by the free (Pollinations) quota
    assert resumer.free_hold_until([_row(llm={"provider": "auto"}, pause={"resume_after": NOW + 9, "kind": "quota_exhausted"})], NOW) == 0


def test_order_prefers_fresh_work():
    rows = [_row(id="a", auto_resumes=2, pause={"at": NOW}), _row(id="b", auto_resumes=0, pause={"at": NOW - 100}),
            _row(id="c", auto_resumes=0, pause={"at": NOW - 10})]
    assert [r["id"] for r in resumer._order(rows)] == ["c", "b", "a"]


def test_check_once_skips_old_free_runs_while_quota_is_held_and_starts_one(monkeypatch):
    rows = [_row(id="old000000001", pause={"resume_after": NOW - 86400, "at": NOW - 90000, "kind": "quota_exhausted"}),
            _row(id="new000000001", pause={"resume_after": NOW + 3600, "at": NOW - 60, "kind": "quota_exhausted"}),
            _row(id="rtr000000001", llm={"provider": "auto"}, pause={"resume_after": NOW - 86400, "at": NOW - 90000}),
            _row(id="rtr000000002", llm={"provider": "auto"}, pause={"resume_after": NOW - 86400, "at": NOW - 80000})]

    async def list_paused(limit=20):
        return rows
    launched = []

    async def load(i):
        return {"id": i, "owner": "o" * 64, "llm": next(r["llm"] for r in rows if r["id"] == i)}

    async def resumable(i, owner):
        return {"id": i, "goal": "x"}

    async def launch(req, owner, cfg, prior=None, source=""):
        launched.append(prior["id"])
        return type("R", (), {"id": "run" + prior["id"][-9:]})()
    monkeypatch.setattr(store, "list_paused", list_paused)
    monkeypatch.setattr(store, "load", load)
    monkeypatch.setattr(store, "load_checked", load)  # the API reads through load_checked (F4: unreadable != missing)
    monkeypatch.setattr(main, "_resumable", resumable)
    monkeypatch.setattr(main, "launch", launch)
    monkeypatch.setattr(resumer, "server_config", lambda llm: object())
    main.RUNS.clear()
    started = asyncio.run(resumer.check_once(NOW))
    assert launched == ["rtr000000002"]  # one only, the most recent router pause; free runs wait for the quota
    assert len(started) == 1
    assert resumer.status()["free_hold_until"] == int(NOW + 3600)
    # only free runs: the old one is due by its own time, but the stored hold of the newer pause keeps it waiting
    del rows[2:]
    launched.clear()
    assert asyncio.run(resumer.check_once(NOW)) == [] and launched == []
    assert resumer.STATE["skipped"]["old000000001"] == "quota_hold"
    assert resumer.STATE["skipped"]["new000000001"] == "not_yet"
