"""P1-1 against a real Postgres + PostgREST 12.2.3 (the production combination), started by tests/pg_stack.py.

Covers what a mock cannot prove: the migration applies, is idempotent and rolls back without touching other tables;
conditional updates are atomic under real concurrent transactions; a real database outage fails closed and the
service reconnects; and the full lifecycle Telegram -> Orchestrator -> Agent -> result persisted in public.runs ->
Telegram, including a restart of the app in the middle.
"""
import asyncio
import json
import os
import subprocess
import time

import httpx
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


def test_app_without_migration_003_falls_back_to_sqlite_and_says_why(pg, bot, monkeypatch):  # bot: vault key
    """Version compatibility: new code on a database that does not have 003 yet keeps working (SQLite, reported)."""
    monkeypatch.setattr(store, "URL", pg.url)
    monkeypatch.setattr(store, "KEY", pg.key)
    pg.migrate("003_telegram_state.down.sql")
    pg.wait_status("telegram_state", 404)
    try:
        tg_state.reset()
        assert asyncio.run(tg_state.receive_update("b", 1, "message", {"update_id": 1})) is True
        assert tg_state.health()["backend"] == "sqlite"
        assert tg_state.health()["reason"] == "migration_003_not_applied"
    finally:
        pg.migrate("003_telegram_state.sql")
        pg.wait_status("telegram_state", 200)
        tg_state.reset()


# ------------------------------------------------------------------ atomicity under real concurrent transactions
def test_concurrent_claims_and_answers_have_exactly_one_winner(use_pg, bot):  # bot: vault key for sealing
    async def go():
        claims = await asyncio.gather(*[tg_state.receive_update("bot1", 77, "message", {"update_id": 77})
                                        for _ in range(25)])
        leases = await asyncio.gather(*[tg_state.lease_update(tg_state.ukey("bot1", 77), f"w{i}") for i in range(25)])
        await tg_state.open_ask("q1", "runA", "ownerA", 555, "ما اسم المورد؟", None, 600)
        answers = await asyncio.gather(*[tg_state.answer_ask("q1", "ownerA", f"جواب {i}") for i in range(25)])
        await tg_state.register_watch("runW", "ownerA", 555, True)
        starts = await asyncio.gather(*[tg_state.start_watch("runW") for _ in range(25)])
        await tg_state.enqueue("m1", "ownerA", 555, None, "sendMessage", {"text": "نص"})
        outs = await asyncio.gather(*[tg_state.lease_out(tg_state.okey("m1")) for _ in range(25)])
        plans = []
        await tg_state.open_plan("runP", "ownerA", 555, "fp")
        plans = await asyncio.gather(*[tg_state.decide_plan("runP", "ownerA", {"action": "approve" if i % 2 else "reject"},
                                                            by=f"upd:{i}") for i in range(25)])
        return claims, leases, answers, starts, outs, plans
    claims, leases, answers, starts, outs, plans = asyncio.run(go())
    assert tg_state.health()["backend"] == "postgres"
    assert claims.count(True) == 1 and answers.count(True) == 1
    assert sum(1 for x in leases if x) == 1  # one worker processes the update
    assert starts.count(True) == 1  # one run start claims the watch: a task cannot start twice
    assert sum(1 for x in outs if x) == 1  # one sender holds the message
    assert plans.count(True) == 1  # one decision; the others are refused, not overwritten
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

    async def fake_launch(req, owner, cfg, ident=None, prior=None, prev=None, source="web", llm_factory=None,
                          run_id=None, gate=None, on_start=None):
        started.append(req.goal)

        class R:
            id = run_id or f"runO{len(started)}"
        if gate:
            await gate(R)
        if on_start:
            await on_start(R, False)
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
    w = _rows(use_pg, "kind = 'watch'")
    assert len(upd) == 1 and upd[0]["status"] == "done" and len(w) == 1 and upd[0]["run_id"] == w[0]["run_id"]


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


# ------------------------------------------------------------------ SQLite -> Postgres cutover with open state
def test_cutover_moves_open_pending_ask_plan_watch_inbox_and_outbox_to_postgres(pg, bot, monkeypatch):
    """The app ran on the SQLite fallback (003 not applied) with a conversation in flight; 003 is applied and the app
    restarts: every row moves to Postgres before Postgres is used, the open question is still answerable, and the
    SQLite file is renamed (kept as evidence), so it can never be read again by mistake."""
    import glob
    from tests.test_tg_state import _msg
    c = TestClient(app)
    secret = _setup(c, bot)
    _pair(c, secret)  # SQLite: no database configured yet
    lk = telegram.link()
    assert tg_state.health()["backend"] == "sqlite"

    async def seed():
        await tg_state.open_ask("qcut", "runCut", lk["owner"], 555, "ما اسم المورد؟", None, 600)
        await tg_state.set_pending(555, lk["owner"], {"kind": "ask", "qid": "qcut", "run": "runCut"}, 600)
        await tg_state.open_plan("runPlan", lk["owner"], 555, "fp1")
        await tg_state.register_watch("runW1", lk["owner"], 555, True)
        await tg_state.watch("runW2", lk["owner"], 555, True)
        await tg_state.receive_update(telegram._bot(), 9100, "message", {"update_id": 9100, "message": _msg(9100, "/status")})
        await tg_state.enqueue("cut-msg", lk["owner"], 555, None, "sendMessage", {"text": "رسالة معلقة"})
    asyncio.run(seed())
    path = tg_state.sqlite_path()
    with __import__("sqlite3").connect(path) as cx:
        n_sqlite = cx.execute("select count(*) from telegram_state").fetchone()[0]
    monkeypatch.setattr(store, "URL", pg.url)
    monkeypatch.setattr(store, "KEY", pg.key)
    pg.psql("delete from public.telegram_state")
    tg_state.reset()
    main.RUNS.clear()
    try:
        assert asyncio.run(tg_state.get_ask("qcut", lk["owner"]))["open"]  # first use: cutover, then Postgres
        h = tg_state.health()
        assert h["backend"] == "postgres" and h["cutover"]["rows"] == n_sqlite and h["cutover"]["active"] >= 6
        assert not os.path.exists(path) and glob.glob(path + ".migrated-*")  # renamed, kept
        kinds = {r["key"]: r["status"] for r in _rows(pg)}
        assert kinds["ask:qcut"] == "open" and kinds["pending:555"] == "open" and kinds["plan:runPlan"] == "open"
        assert kinds["watch:runW1"] == "registered" and kinds["watch:runW2"] == "running"
        assert kinds[tg_state.ukey(telegram._bot(), 9100)] == "received" and kinds["out:cut-msg"] == "pending"
        assert pg.psql("select count(*) from public.telegram_state") == str(n_sqlite)
        # the conversation continues on Postgres: the reply is the answer (not a task), the inbox and outbox drain
        assert _update(TestClient(app), secret, 9101, "مورد الشرق").status_code == 200
        assert _rows(pg, "key = 'ask:qcut'")[0]["status"] == "answered"
        assert _rows(pg, "key = 'pending:555'")[0]["status"] == "answered"
        asyncio.run(telegram.recover())
        assert _rows(pg, f"key = '{tg_state.ukey(telegram._bot(), 9100)}'")[0]["status"] == "done"
        assert _rows(pg, "key = 'out:cut-msg'")[0]["status"] == "sent" and "رسالة معلقة" in bot.texts()
        tg_state.reset()  # a second start: nothing left to move, nothing duplicated
        asyncio.run(tg_state.get_ask("qcut", lk["owner"]))
        assert tg_state.health()["cutover"] is None
    finally:
        tg_state.reset()
        main.RUNS.clear()
        main.TASKS.clear()


def test_cutover_interrupted_after_copy_is_completed_by_the_next_start(pg, bot, monkeypatch):
    import glob
    owner = "f" * 64
    asyncio.run(tg_state.open_ask("qmid", "runM", owner, 555, "سؤال", None, 600))  # SQLite
    path = tg_state.sqlite_path()
    monkeypatch.setattr(store, "URL", pg.url)
    monkeypatch.setattr(store, "KEY", pg.key)
    pg.psql("delete from public.telegram_state")
    tg_state.reset()
    tg_state.ARMED.add("cutover.after_copy")
    try:
        with pytest.raises(tg_state.Crash):  # died after copying, before verifying and renaming
            asyncio.run(tg_state.get_ask("qmid", owner))
        assert os.path.exists(path)  # the source is still there
        tg_state.reset()  # next start: copies again (existing keys kept), verifies, renames
        assert asyncio.run(tg_state.get_ask("qmid", owner))["open"]
        assert not os.path.exists(path) and glob.glob(path + ".migrated-*")
        assert pg.psql("select count(*) from public.telegram_state where key = 'ask:qmid'") == "1"
    finally:
        tg_state.ARMED.clear()
        tg_state.reset()


# ------------------------------------------------------------------ kill -9 of a real app process, runs + state on PG
@pytest.fixture
def pg_env(pg, tmp_path):
    from tests.test_tg_restart_process import CODE, LEASE
    pg.psql("delete from public.telegram_state; delete from public.runs")
    e = {k: v for k, v in os.environ.items() if not k.startswith(("SUPABASE_", "AGOS_"))}
    e.update({"AGOS_VAULT_PATH": str(tmp_path / "v" / "vault.json"), "AGOS_BYOK_KEK": "k" * 48,
              "AGOS_ADMIN_CODE": CODE, "AGOS_PUBLIC_URL": "https://agos.example",
              "AGOS_APPROVALS_PATH": str(tmp_path / "a" / "approvals.json"), "PYTHONPATH": os.getcwd(),
              "SUPABASE_URL": pg.url, "SUPABASE_SERVICE_KEY": pg.key, "AGOS_TG_LEASE": LEASE,
              "AGOS_POLICY_STATE_DIR": str(tmp_path / "policy_state")})
    from tests.test_tg_restart_process import policy_init
    policy_init(e)  # directive 5, §1.2 a: this fixture was missing it, so CI run 52952614005 failed 3 tests (400)
    return e


def _pg_watch(pg):
    [w] = _rows(pg, "kind = 'watch'")
    return w, w["payload"]


def _runs(pg, rid):
    return int(pg.psql(f"select count(*) from public.runs where id = '{rid}'"))


@pytest.mark.parametrize("point", ["launch.after_claim", "launch.after_first_save"])
def test_pg_kill9_between_claim_and_executing_relaunches_the_same_run_once(pg, pg_env, monkeypatch, point):
    from tests.test_tg_restart_process import App, FakeTelegram, _crashing, _linked_app
    from tests.test_tg_restart_process import _wait as wait
    tg = FakeTelegram()
    secret = _linked_app(pg_env, tg, monkeypatch)
    b = App(_crashing(pg_env, point), tg).start()
    assert b.update(secret, 2, "اكتب رسالة ترحيب").status_code == 200
    b.died_by_itself()
    w, p = _pg_watch(pg)
    rid = w["run_id"]
    assert w["status"] == "running" and not p.get("executing")
    assert _runs(pg, rid) == (0 if point == "launch.after_claim" else 1)  # no record yet / a record without progress
    c = App({**pg_env, "AGOS_TEST_STUB_LLM": "1"}, tg).start()
    assert wait(lambda: f"انتهت المهمة {rid}" in tg.texts(), 20)
    wait(lambda: False, 1.0)
    c.kill9()
    w, p = _pg_watch(pg)
    assert w["status"] == "delivered" and p["relaunches"] == 1 and _runs(pg, rid) == 1  # same id, one row
    assert tg.texts().count(f"انتهت المهمة {rid}") == 1 and tg.texts().count("استلمتُ المهمة") == 1


def test_pg_kill9_after_executing_keeps_the_saved_record_and_offers_resume(pg, pg_env, monkeypatch):
    from tests.test_tg_restart_process import App, FakeTelegram, _crashing, _linked_app
    from tests.test_tg_restart_process import _wait as wait
    tg = FakeTelegram()
    secret = _linked_app(pg_env, tg, monkeypatch)
    b = App(_crashing(pg_env, "launch.after_executing"), tg).start()
    assert b.update(secret, 2, "اكتب رسالة ترحيب").status_code == 200
    b.died_by_itself()
    rid = _pg_watch(pg)[0]["run_id"]
    assert _runs(pg, rid) == 1
    c = App({**pg_env, "AGOS_TEST_STUB_LLM": "1"}, tg).start()
    assert wait(lambda: any(m == "sendMessage" and f"rs:{rid}" in json.dumps(bd) for m, bd in tg.calls), 20)
    wait(lambda: False, 1.0)
    c.kill9()
    w, p = _pg_watch(pg)
    assert w["status"] == "interrupted_notified" and not p.get("relaunches") and _runs(pg, rid) == 1
    assert "انتهت المهمة" not in tg.texts() and "لم يُحفظ لها سجل" not in tg.texts()


# ------------------------------------------------------------------ grants: explicit, not inherited from defaults
def _privs(pg, role):
    return pg.psql("select coalesce(string_agg(privilege_type, ',' order by privilege_type), '') "
                   "from information_schema.role_table_grants where table_schema = 'public' "
                   f"and table_name = 'telegram_state' and grantee = '{role}'")


def _recreate_003(pg, defaults: str):
    pg.migrate("003_telegram_state.down.sql")
    pg.wait_status("telegram_state", 404)  # PostgREST saw the drop before the table is created again
    pg.psql(defaults)
    pg.migrate("003_telegram_state.sql")
    pg.wait_status("telegram_state", 200)


RESTORE_DEFAULTS = ("alter default privileges in schema public revoke all on tables "
                    "from service_role, anon, authenticated, public;"
                    "alter default privileges in schema public grant all on tables to service_role;")
PRIVS7 = ("DELETE", "INSERT", "REFERENCES", "SELECT", "TRIGGER", "TRUNCATE", "UPDATE")
ALL7 = ",".join(PRIVS7)  # what information_schema.role_table_grants can list


def _all_privs(pg):
    """Every table privilege this server has: Postgres 17 added MAINTAIN (vacuum/analyze/reindex...)."""
    v = int(pg.psql("show server_version_num"))
    return tuple(sorted(PRIVS7 + (("MAINTAIN",) if v >= 170000 else ())))
NOBODY = "agos_grants_nobody"  # a role with no grant and no membership: it can only have what PUBLIC has


def _effective(pg, table, role):
    """Effective privileges (has_table_privilege): direct grants plus everything inherited from PUBLIC and from
    role membership -- not just the rows information_schema lists for the role itself."""
    cols = " || ".join(f"case when has_table_privilege('{role}', 'public.{table}', '{p}') then '{p},' else '' end"
                       for p in _all_privs(pg))
    return pg.psql(f"select rtrim({cols}, ',')")


def _public_acl(pg, table):
    """Privileges granted to PUBLIC (grantee 0 in the table's ACL)."""
    return pg.psql("select coalesce(string_agg(a.privilege_type, ',' order by a.privilege_type), '') from pg_class c, "
                   "aclexplode(coalesce(c.relacl, acldefault('r', c.relowner))) a "
                   f"where c.oid = 'public.{table}'::regclass and a.grantee = 0")


def _roles(pg):
    pg.psql("do $$ begin if not exists (select 1 from pg_roles where rolname = 'authenticated') then "
            "create role authenticated nologin; end if; "
            f"if not exists (select 1 from pg_roles where rolname = '{NOBODY}') then create role {NOBODY} nologin; "
            "end if; end $$;")


DEFAULTS = {
    "wider": "alter default privileges in schema public grant all on tables to service_role, anon, authenticated;",
    "public": "alter default privileges in schema public grant all on tables to public;",
    "wider+public": "alter default privileges in schema public grant all on tables "
                    "to service_role, anon, authenticated, public;",
    "none": "alter default privileges in schema public revoke all on tables "
            "from service_role, anon, authenticated, public;",
}


@pytest.mark.parametrize("defaults", list(DEFAULTS))
def test_migration_grants_service_role_exactly_four_privileges_whatever_the_defaults(pg, defaults, monkeypatch):
    """`wider`: default privileges give service_role, anon and authenticated ALL (truncate, references, trigger
    included) on new tables. `public`: they give ALL to PUBLIC, which every role inherits. `wider+public`: both.
    `none`: no default privileges at all. Whatever the defaults, 003 alone leaves PUBLIC with nothing, service_role
    with exactly select/insert/update/delete as *effective* privileges (inherited ones included), and anon,
    authenticated and a role with no grant at all with no effective privilege; PostgREST and the app's probe agree."""
    _roles(pg)
    ALL = ",".join(_all_privs(pg))
    try:
        _recreate_003(pg, DEFAULTS[defaults])
        pg.psql("create table public.grants_witness (x int)")  # the defaults really are what the case says
        if "wider" in defaults:
            assert _privs_of(pg, "grants_witness", "service_role") == ALL7
            assert _privs_of(pg, "grants_witness", "anon") == ALL7
        if "public" in defaults:
            assert _public_acl(pg, "grants_witness") == ALL
            assert _effective(pg, "grants_witness", NOBODY) == ALL  # inherited through PUBLIC alone
            assert _effective(pg, "grants_witness", "authenticated") == ALL
        if defaults == "none":
            assert _public_acl(pg, "grants_witness") == "" and _effective(pg, "grants_witness", "anon") == ""
        assert _public_acl(pg, "telegram_state") == ""
        assert _privs(pg, "service_role") == "DELETE,INSERT,SELECT,UPDATE"
        assert _effective(pg, "telegram_state", "service_role") == "DELETE,INSERT,SELECT,UPDATE"
        assert _privs(pg, "anon") == "" and _privs(pg, "authenticated") == ""
        for role in ("anon", "authenticated", NOBODY):
            assert _effective(pg, "telegram_state", role) == "", role
        anon = pg_stack._jwt(pg.jwt_secret, "anon")
        r = httpx.get(f"{pg.url}/rest/v1/telegram_state", headers={"Authorization": f"Bearer {anon}", "apikey": anon},
                      timeout=5)
        assert r.status_code in (401, 403) and r.json().get("code") == "42501"  # permission denied
        # app/egress.py (#579 D6): an explicit endpoint must be a configured substrate host (here the CI sidecar)
        monkeypatch.setenv("INFRA_EGRESS_HOSTS", httpx.URL(pg.url).host)
        r = asyncio.run(tg_state.probe(url=pg.url, key=pg.key))  # the app's write/read/update/delete, service key
        assert r["ok"] and r["backend"] == "postgres", f"{r['error']}\n{pg.diagnose()}"
    finally:
        pg.psql("drop table if exists public.grants_witness")
        _recreate_003(pg, RESTORE_DEFAULTS)


def _privs_of(pg, table, role):
    return pg.psql("select coalesce(string_agg(privilege_type, ',' order by privilege_type), '') "
                   "from information_schema.role_table_grants where table_schema = 'public' "
                   f"and table_name = '{table}' and grantee = '{role}'")


def _apply_without(pg, tmp_path, line, defaults):
    src = open(os.path.join(pg_stack.ROOT, "migrations", "003_telegram_state.sql")).read()
    assert src.count(line) == 1
    f = tmp_path / "003_without_line.sql"
    f.write_text(src.replace(line, ""))
    pg.migrate("003_telegram_state.down.sql")
    pg.wait_status("telegram_state", 404)
    pg.psql(defaults)
    pg.psql(file=str(f))


def test_without_the_revoke_the_wider_defaults_would_leak_into_service_role(pg, tmp_path):
    """The control experiment: the same migration with its `revoke all ... from service_role` line removed, under
    wider default privileges, leaves service_role with more than the four (so the revoke is what makes it exact)."""
    try:
        _apply_without(pg, tmp_path, "    revoke all on table public.telegram_state from service_role;\n",
                       "alter default privileges in schema public grant all on tables to service_role;")
        assert _privs(pg, "service_role") == ALL7
    finally:
        _recreate_003(pg, RESTORE_DEFAULTS)
        assert _privs(pg, "service_role") == "DELETE,INSERT,SELECT,UPDATE"


def test_without_the_public_revoke_public_defaults_would_leak_into_every_role(pg, tmp_path):
    """The control experiment for PUBLIC: without `revoke all ... from public`, default privileges granting ALL to
    PUBLIC stay on the table, and anon, authenticated, a role with no grant, and service_role (beyond its four) all
    inherit them -- truncate included, which RLS does not filter. The named-role revokes alone do not prevent it."""
    _roles(pg)
    ALL = ",".join(_all_privs(pg))
    try:
        _apply_without(pg, tmp_path, "revoke all on table public.telegram_state from public;\n",
                       DEFAULTS["public"])
        assert _public_acl(pg, "telegram_state") == ALL
        assert _privs(pg, "anon") == "" and _privs(pg, "authenticated") == ""  # nothing direct: the leak is inherited
        for role in ("anon", "authenticated", NOBODY, "service_role"):
            assert _effective(pg, "telegram_state", role) == ALL, role
    finally:
        _recreate_003(pg, RESTORE_DEFAULTS)
        assert _public_acl(pg, "telegram_state") == ""
        assert _effective(pg, "telegram_state", "anon") == ""
        assert _effective(pg, "telegram_state", "service_role") == "DELETE,INSERT,SELECT,UPDATE"


# ------------------------------------------------------------------ the owner's `grants` receipt, run for real here
def _verify_grants(pg) -> str:
    """Run the `grants` step of deploy/p1_1_verify.sh -- its own SQL, unchanged -- against this database. Only
    `docker compose exec` is replaced: `dc exec -T <service> <cmd...>` runs <cmd...> here, and psql gets the
    test server's host/port."""
    src = open(os.path.join(pg_stack.ROOT, "deploy", "p1_1_verify.sh")).read()
    body = src[src.index("grants() {"):src.index("probe() {")]
    sh = ("set -euo pipefail\nDB=db; REST=rest\n"
          'dc() { shift 2; if [ "$1" = rest ]; then echo PGRST_DB_ANON_ROLE=anon; return; fi; shift; "$@"; }\n'
          f'psql() {{ "{pg._pg("psql")}" -h 127.0.0.1 -p {pg.pg_port} "$@"; }}\n' + body + "grants\n")
    r = subprocess.run(["bash", "-c", sh], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    return r.stdout


def _line(out, prefix):
    [line] = [x for x in out.splitlines() if x.startswith(prefix)]
    return line


EXTRA = "agos_grants_extra"  # an outside role whose membership carries table privileges


def _pg_version(pg):
    return int(pg.psql("show server_version_num"))


def _drop_extra(pg):
    pg.psql(f"do $$ begin if exists (select 1 from pg_roles where rolname = '{EXTRA}') then "
            f"revoke {EXTRA} from service_role, anon, authenticated; "
            f"revoke all on public.telegram_state from {EXTRA}; drop role {EXTRA}; end if; end $$;")


def test_verify_script_grants_on_a_clean_migration_says_yes_and_checks_maintain(pg):
    """After 003 alone, the owner's receipt reports service_role with exactly the four effective privileges, anon and
    authenticated with none, PUBLIC with none, no membership -- and on Postgres 17+ MAINTAIN is among the checked."""
    _roles(pg)
    out = _verify_grants(pg)
    checked = _line(out, "## checked: ")
    assert ("maintain" in checked) == (_pg_version(pg) >= 170000)
    assert _line(out, "service_role bypassrls=true").endswith("effective=DELETE,INSERT,SELECT,UPDATE")
    assert _line(out, "anon bypassrls=").endswith("effective=none")
    assert _line(out, "authenticated bypassrls=").endswith("effective=none")
    assert "public_privileges=none" in out
    for role in ("anon", "authenticated", "service_role"):
        assert f"verdict {role}=yes" in out, out


def test_membership_grants_are_inherited_003_cannot_remove_them_and_the_receipt_shows_them(pg):
    """A role outside the migration holds ALL on the table and is granted to service_role and anon. The effective
    privileges (has_table_privilege) include everything it holds, while information_schema still lists only the
    direct four for service_role and nothing for anon. Re-applying 003 does not remove it: a migration that revokes
    on the table cannot undo a privilege whose source is another role's grant plus a membership -- that has to be
    found and fixed by the owner, which is what the receipt's verdict and membership lines are for."""
    _roles(pg)
    ALL = ",".join(_all_privs(pg))
    try:
        pg.psql(f"create role {EXTRA} nologin; grant all on public.telegram_state to {EXTRA};"
                f"grant {EXTRA} to service_role; grant {EXTRA} to anon;")
        assert _effective(pg, "telegram_state", "service_role") == ALL
        assert _effective(pg, "telegram_state", "anon") == ALL
        assert _privs(pg, "service_role") == "DELETE,INSERT,SELECT,UPDATE" and _privs(pg, "anon") == ""
        pg.migrate("003_telegram_state.sql")  # the migration again: the inherited privileges stay
        assert _effective(pg, "telegram_state", "service_role") == ALL
        assert _effective(pg, "telegram_state", "anon") == ALL
        out = _verify_grants(pg)
        assert f"verdict service_role=NO effective={ALL}" in out
        assert f"verdict anon=NO effective={ALL}" in out
        assert "verdict authenticated=yes" in out
        members = out.split("## role memberships", 1)[1].splitlines()[1]
        assert f"anon <- {EXTRA} inherit=yes" in members and f"service_role <- {EXTRA} inherit=yes" in members
        assert f"{EXTRA}: {ALL}" in out  # the full ACL names the source
        assert "public_privileges=none" in out
    finally:
        _drop_extra(pg)
    assert _effective(pg, "telegram_state", "service_role") == "DELETE,INSERT,SELECT,UPDATE"
    assert "verdict service_role=yes" in _verify_grants(pg)


def test_membership_without_inherit_is_shown_as_inherit_no_and_grants_nothing(pg):
    """Postgres 16+: a membership granted WITH INHERIT FALSE carries no table privileges. The receipt lists the edge
    with inherit=no (not as a source of privileges), and the verdict stays yes because the effective set is clean."""
    if _pg_version(pg) < 160000:
        pytest.skip("per-grant inherit_option exists from Postgres 16")
    _roles(pg)
    try:
        pg.psql(f"create role {EXTRA} nologin; grant all on public.telegram_state to {EXTRA};"
                f"grant {EXTRA} to anon with inherit false;")
        assert _effective(pg, "telegram_state", "anon") == ""
        out = _verify_grants(pg)
        members = out.split("## role memberships", 1)[1].splitlines()[1]
        assert f"anon <- {EXTRA} inherit=no" in members
        assert "verdict anon=yes" in out
    finally:
        _drop_extra(pg)


def test_maintain_inherited_through_membership_is_caught_where_a_seven_privilege_check_says_exact(pg):
    """The case the seven-privilege check missed: on Postgres 17+, MAINTAIN alone reaches service_role through an
    outside role. Checking select/insert/update/delete/truncate/references/trigger only would still read "exactly the
    four"; the receipt's server-dependent list reports MAINTAIN and the verdict is NO."""
    if _pg_version(pg) < 170000:
        pytest.skip("MAINTAIN exists from Postgres 17")
    _roles(pg)
    try:
        pg.psql(f"create role {EXTRA} nologin; grant maintain on public.telegram_state to {EXTRA};"
                f"grant {EXTRA} to service_role;")
        seven = pg.psql("select concat_ws(',', " + ", ".join(
            f"case when has_table_privilege('service_role', 'public.telegram_state', '{p}') then '{p}' end"
            for p in PRIVS7) + ")")
        assert seven == "DELETE,INSERT,SELECT,UPDATE"  # blind to it
        assert _effective(pg, "telegram_state", "service_role") == "DELETE,INSERT,MAINTAIN,SELECT,UPDATE"
        out = _verify_grants(pg)
        assert _line(out, "service_role bypassrls=").endswith("effective=DELETE,INSERT,MAINTAIN,SELECT,UPDATE")
        assert "verdict service_role=NO effective=DELETE,INSERT,MAINTAIN,SELECT,UPDATE" in out
    finally:
        _drop_extra(pg)
    assert "verdict service_role=yes" in _verify_grants(pg)


def test_pg_a_live_lease_is_not_taken_and_a_renewal_defeats_a_stale_takeover(use_pg, bot):
    """On Postgres + PostgREST: a held lease is refused to another holder; an expired one is taken; a renewal by the
    holder between the taker's read and its write makes the takeover match nothing (the time filter is atomic)."""
    async def go():
        await tg_state.receive_update("b", 91, "message", {"update_id": 91})
        k = tg_state.ukey("b", 91)
        assert await tg_state.lease_update(k, "proc-a")
        assert await tg_state.lease_update(k, "proc-b") is None  # held, not expired
        use_pg.psql(f"update public.telegram_state set next_at = now() - interval '1 second' where key = '{k}'")
        stale = await tg_state.get_update(k)
        assert await tg_state.renew_update(k, "proc-a")
        b = await tg_state.backend()
        assert await b.update(tg_state._expired(stale), {"status": "processing"}) == []
        assert await tg_state.lease_update(k, "proc-b") is None  # renewed: still proc-a's
        use_pg.psql(f"update public.telegram_state set next_at = now() - interval '1 second' where key = '{k}'")
        got = await tg_state.lease_update(k, "proc-b")
        assert got and got["attempts"] == 2
        return (await tg_state.get_update(k))["payload"]["holder"]
    assert asyncio.run(go()) == "proc-b"
