"""P1-1 against a real Postgres + PostgREST 12.2.3 (the production combination), started by tests/pg_stack.py.

Covers what a mock cannot prove: the migration applies, is idempotent and rolls back without touching other tables;
conditional updates are atomic under real concurrent transactions; a real database outage fails closed and the
service reconnects; and the full lifecycle Telegram -> Orchestrator -> Agent -> result persisted in public.runs ->
Telegram, including a restart of the app in the middle.
"""
import asyncio
import json
import os
import time

import pytest
from fastapi.testclient import TestClient

from app import main, store, telegram, tg_state
from app.llm import Usage, extract_json
from app.main import app
from tests import pg_stack
from tests.test_telegram import _pair, _setup, _update, bot  # noqa: F401 (bot is a fixture)

PG_BIN, REST_BIN = pg_stack.binaries()
if not (PG_BIN and REST_BIN):
    if os.environ.get("AGOS_REQUIRE_PG_IT") == "1":
        raise RuntimeError("AGOS_REQUIRE_PG_IT=1 but Postgres/PostgREST binaries were not found")
    pytest.skip("Postgres/PostgREST binaries not available", allow_module_level=True)


@pytest.fixture(scope="module")
def pg(tmp_path_factory):
    s = pg_stack.Stack(str(tmp_path_factory.mktemp("pgit")))
    s.init()
    s.migrate("003_telegram_state.sql")
    s.start_rest()
    yield s
    s.stop()


@pytest.fixture
def use_pg(pg, monkeypatch):
    """The app's store (runs) and Telegram state both on the real database."""
    monkeypatch.setattr(store, "URL", pg.url)
    monkeypatch.setattr(store, "KEY", pg.key)
    pg.psql("delete from public.telegram_state")
    tg_state.reset()
    main.RUNS.clear()
    main.TASKS.clear()
    yield pg
    main.RUNS.clear()
    main.TASKS.clear()
    tg_state.reset()


def _rows(pg, where="true"):
    out = pg.psql(f"select coalesce(json_agg(t order by created_at), '[]') from public.telegram_state t where {where}")
    return json.loads(out)


def _wait(cond, timeout=15.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


# ------------------------------------------------------------------ migration up / idempotent / down / up
def test_migration_up_twice_down_keeps_other_tables_then_up_again(pg):
    pg.psql("insert into public.runs (id, goal, status, data) values ('mig-run', 'g', 'done', '{}'::jsonb) "
            "on conflict (id) do nothing")
    n_mem = pg.psql("select count(*) from public.memories")
    pg.migrate("003_telegram_state.sql")  # second application: no error, no change
    pg.migrate("003_telegram_state.sql")
    assert pg.psql("select relrowsecurity from pg_class where relname = 'telegram_state'") == "t"
    cols = pg.psql("select string_agg(column_name, ',' order by ordinal_position) from information_schema.columns "
                   "where table_name = 'telegram_state'")
    assert cols.split(",") == list(tg_state.COLS)
    pg.psql("insert into public.telegram_state (key, kind, status, rev) values ('mig-k', 'update', 'claimed', 'r1')")
    with pytest.raises(Exception):  # the kind is constrained
        pg.psql("insert into public.telegram_state (key, kind, status, rev) values ('mig-bad', 'other', 'x', 'r')")

    pg.migrate("003_telegram_state.down.sql")
    pg.migrate("003_telegram_state.down.sql")  # rollback is idempotent too
    assert pg.psql("select to_regclass('public.telegram_state') is null") == "t"
    assert pg.psql("select count(*) from public.runs where id = 'mig-run'") == "1"  # other tables untouched
    assert pg.psql("select count(*) from public.memories") == n_mem
    pg.wait_status("telegram_state", 404)  # PostgREST reloaded its schema (notify pgrst)
    r = pg.get("telegram_state")
    assert r.json().get("code") in ("42P01", "PGRST205")

    pg.migrate("003_telegram_state.sql")
    pg.wait_status("telegram_state", 200)
    assert pg.psql("select count(*) from public.telegram_state") == "0"
    pg.psql("delete from public.runs where id = 'mig-run'")


def test_app_without_migration_003_falls_back_to_sqlite_and_says_why(pg, monkeypatch):
    """Version compatibility: new code on a database that does not have 003 yet keeps working (SQLite, reported)."""
    monkeypatch.setattr(store, "URL", pg.url)
    monkeypatch.setattr(store, "KEY", pg.key)
    pg.migrate("003_telegram_state.down.sql")
    pg.wait_status("telegram_state", 404)
    try:
        tg_state.reset()
        assert asyncio.run(tg_state.claim_update("b", 1, "message")) is True
        assert tg_state.health()["backend"] == "sqlite"
        assert tg_state.health()["reason"] == "migration_003_not_applied"
    finally:
        pg.migrate("003_telegram_state.sql")
        pg.wait_status("telegram_state", 200)
        tg_state.reset()


# ------------------------------------------------------------------ atomicity under real concurrent transactions
def test_concurrent_claims_and_answers_have_exactly_one_winner(use_pg, bot):  # bot: vault key for sealing
    async def go():
        claims = await asyncio.gather(*[tg_state.claim_update("bot1", 77, "message") for _ in range(25)])
        await tg_state.open_ask("q1", "runA", "ownerA", 555, "ما اسم المورد؟", None, 600)
        answers = await asyncio.gather(*[tg_state.answer_ask("q1", "ownerA", f"جواب {i}") for i in range(25)])
        return claims, answers
    claims, answers = asyncio.run(go())
    assert tg_state.health()["backend"] == "postgres"
    assert claims.count(True) == 1 and answers.count(True) == 1
    row = _rows(use_pg, "key = 'ask:q1'")[0]
    assert row["status"] == "answered" and row["sealed"].startswith("v1:")
    assert "جواب" not in json.dumps(row, ensure_ascii=False)  # the answer is ciphertext in the database
    winner = answers.index(True)
    assert asyncio.run(tg_state.get_ask("q1", "ownerA"))["answer"] == f"جواب {winner}"
    assert asyncio.run(tg_state.get_ask("q1", "ownerB")) is None  # another owner cannot read it
    assert asyncio.run(tg_state.answer_ask("q1", "ownerB", "x")) is False


# ------------------------------------------------------------------ real outage: Postgres stopped, then started
def test_database_outage_fails_closed_and_reconnects_without_duplicates(use_pg, bot, monkeypatch):
    c = TestClient(app)
    secret = _setup(c, bot)
    _pair(c, secret)
    started = []

    async def fake_launch(req, owner, cfg, ident=None, prior=None, prev=None, source="web", llm_factory=None):
        started.append(req.goal)

        class R:
            id = f"runO{len(started)}"
        return R()
    monkeypatch.setattr(main, "launch", fake_launch)
    use_pg.stop_pg()  # kill -9 equivalent for the database (immediate shutdown)
    try:
        r = _update(c, secret, 300, "حلل مبيعات الأسبوع")
        assert r.status_code == 503 and started == []  # Telegram will redeliver; nothing ran
        assert tg_state.health()["last_error"]
    finally:
        use_pg.start_pg()
    use_pg.wait_ready("telegram_state")  # PostgREST reconnects by itself
    assert _update(c, secret, 300, "حلل مبيعات الأسبوع").status_code == 200
    assert _update(c, secret, 300, "حلل مبيعات الأسبوع").status_code == 200  # redelivery
    assert started == ["حلل مبيعات الأسبوع"] and tg_state.health()["backend"] == "postgres"
    upd = _rows(use_pg, "kind = 'update' and key like '%:300'")
    assert len(upd) == 1 and upd[0]["status"] == "done" and upd[0]["run_id"] == "runO1"


# ------------------------------------------------------------------ full lifecycle with a real Orchestrator
ANSWER = "مورد الشرق للتمور"
QUESTION = "ما اسم المورد الذي تريد ذكره في الرسالة؟"


class ScriptLLM:
    """A deterministic model: plan with one writer task; the writer asks the owner, then writes with the answer."""

    def __init__(self, *_):
        self.usage = Usage()
        self.agent_calls = 0

    async def chat(self, messages, *a, **k):
        sys = messages[0]["content"]
        seen = "\n".join(str(m.get("content")) for m in messages)
        if sys.startswith("أنت المنسق الرئيسي"):
            return json.dumps({"simple": True, "summary": "رسالة ترحيب", "tasks": [
                {"id": "t1", "title": "رسالة ترحيب", "role": "writer", "instructions": "اكتب رسالة ترحيب",
                 "acceptance": "رسالة قصيرة", "depends_on": []}]})
        if sys.startswith("أنت مدقق"):
            return json.dumps({"pass": True, "score": 9, "issues": []})
        if sys.startswith("أنت المنسق. اجمع"):
            return f"أهلًا بكم في متجرنا، بالتعاون مع {ANSWER}."
        self.agent_calls += 1
        if ANSWER in seen:
            return json.dumps({"action": "final", "output": f"أهلًا بكم في متجرنا، بالتعاون مع {ANSWER}.",
                               "confidence": 0.9, "sources": []})
        return json.dumps({"action": "tool", "tool": "ask_owner", "input": {"spec": {"question": QUESTION}},
                           "why": "اسم المورد لا يعرفه إلا المالك"})

    async def chat_json(self, messages, *a, **k):
        return extract_json(await self.chat(messages))

    async def chat_long(self, messages, *a, **k):
        return await self.chat(messages)

    async def close(self):
        pass


def _scripted(monkeypatch):
    real = main.launch

    async def launch(*a, **k):
        k["llm_factory"] = ScriptLLM
        return await real(*a, **k)
    monkeypatch.setattr(main, "launch", launch)
    monkeypatch.setattr(telegram, "_cfg", lambda lk: type("C", (), {"provider": "platform", "owner": True,
                                                                     "public": lambda s: {"provider": "script"}})())


def _stored(rid):
    return asyncio.run(store.load(rid)) or {}


def test_full_lifecycle_telegram_orchestrator_agent_persisted_result_telegram(use_pg, bot, monkeypatch):
    _scripted(monkeypatch)
    with TestClient(app) as c:
        secret = _setup(c, bot)
        _pair(c, secret)
        assert _update(c, secret, 400, "اكتب رسالة ترحيب قصيرة لعملاء المتجر").status_code == 200
        assert _wait(lambda: QUESTION in bot.texts()), bot.texts()
        rid = _rows(use_pg, "kind = 'update' and key like '%:400'")[0]["run_id"]
        assert _rows(use_pg, f"kind = 'ask' and run_id = '{rid}'")[0]["status"] == "open"
        assert _update(c, secret, 401, ANSWER).status_code == 200  # the owner's reply: an answer, not a new task
        assert _wait(lambda: _stored(rid).get("status") == "done"), _stored(rid).get("status")
        assert _wait(lambda: (_rows(use_pg, f"key = 'watch:{rid}'") or [{}])[0].get("status") == "delivered")
    data = _stored(rid)
    assert ANSWER in json.dumps(data.get("result"), ensure_ascii=False)  # the result is in public.runs
    assert any(ANSWER in m.get("text", "") for m in bot.sent() if "أهلًا" in m.get("text", ""))  # and was sent to Telegram
    upd = {r["key"].rsplit(":", 1)[1]: r for r in _rows(use_pg, "kind = 'update'")}
    assert upd["400"]["run_id"] == rid and upd["401"]["run_id"] is None  # one task only
    assert _rows(use_pg, f"kind = 'ask' and run_id = '{rid}'")[0]["status"] == "answered"


def test_full_lifecycle_across_an_app_restart(use_pg, bot, monkeypatch):
    """The agent asks; the app restarts (graceful shutdown -> run saved as interrupted); the owner answers after the
    restart (saved, not a new task); resume reuses the plan, the agent gets the saved answer without asking again,
    the result is persisted and delivered once."""
    _scripted(monkeypatch)
    with TestClient(app) as c:
        secret = _setup(c, bot)
        _pair(c, secret)
        assert _update(c, secret, 500, "اكتب رسالة ترحيب قصيرة لعملاء المتجر").status_code == 200
        assert _wait(lambda: QUESTION in bot.texts())
        rid = _rows(use_pg, "kind = 'update' and key like '%:500'")[0]["run_id"]
    # ---- the process is gone: only Postgres (runs + telegram_state) and the vault file remain
    for t in list(telegram._WATCH.values()):
        t.cancel()
    telegram._WAITERS.clear()
    telegram._WATCH.clear()
    telegram._PRIOR.clear()
    main.RUNS.clear()
    main.TASKS.clear()
    tg_state.reset()
    assert _stored(rid)["status"] == "interrupted"
    monkeypatch.setattr(telegram, "STARTED_AT", time.time())
    n_q = bot.texts().count(QUESTION)
    with TestClient(app) as c:  # new process: recovery tells the owner the run stopped
        assert _wait(lambda: f"توقفت المهمة {rid}" in bot.texts()), bot.texts()[-600:]
        assert _update(c, secret, 501, ANSWER).status_code == 200  # answered after the restart
        assert _wait(lambda: "حفظتُ إجابتك" in bot.texts())
        assert not [r for r in _rows(use_pg, "kind = 'update' and key like '%:501'") if r["run_id"]]  # no new task
        cq = {"update_id": 502, "callback_query": {"id": "cb", "data": f"rs:{rid}", "from": {"id": 555},
                                                   "message": {"message_id": 9, "chat": {"id": 555, "type": "private"}}}}
        assert c.post("/api/telegram/webhook", headers={"X-Telegram-Bot-Api-Secret-Token": secret}, json=cq).status_code == 200
        assert _wait(lambda: _stored(rid).get("resumed_by")), _stored(rid)
        new = _stored(rid)["resumed_by"]
        assert _wait(lambda: _stored(new).get("status") == "done"), _stored(new).get("status")
        assert _wait(lambda: (_rows(use_pg, f"key = 'watch:{new}'") or [{}])[0].get("status") == "delivered")
        assert c.post("/api/telegram/webhook", headers={"X-Telegram-Bot-Api-Secret-Token": secret}, json=cq).status_code == 200
    assert bot.texts().count(QUESTION) == n_q  # not asked again
    data = _stored(new)
    assert ANSWER in json.dumps(data.get("result"), ensure_ascii=False)
    assert any(e.get("type") == "owner_answer_restored" for e in data.get("events") or [])
    assert sum(ANSWER in m.get("text", "") and "أهلًا" in m.get("text", "") for m in bot.sent()) == 1  # delivered once
    assert [r["run_id"] for r in _rows(use_pg, "kind = 'update' and run_id is not null")] == [rid]  # one new task
    assert use_pg.psql(f"select count(*) from public.runs where data->>'resumed_from' = '{rid}'") == "1"  # one resume
    assert [r["status"] for r in _rows(use_pg, "kind = 'update' and key like '%:502'")] == ["done"]
