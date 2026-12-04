"""P1-1: durable Telegram state and restart recovery (app/tg_state.py, app/telegram.py).

A "restart" here drops everything a process holds in memory (runs, tasks, waiting agents, watchers, the chosen store
object) and keeps only what is on disk, exactly like a new process. tests/test_tg_restart_process.py does the same with
a real second process; tests/test_tg_state_postgres.py runs the store against real Postgres + PostgREST.
"""
import asyncio
import json
import os
import sqlite3
import threading
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app import main, store, telegram, tg_state, vault
from app.main import app
from tests.test_telegram import H, OWNER_KEY, _pair, _setup, _update, bot  # noqa: F401 (bot is a fixture)


@pytest.fixture(autouse=True)
def _no_live_runs():
    main.RUNS.clear()
    main.TASKS.clear()
    yield
    main.RUNS.clear()
    main.TASKS.clear()


def restart(expire: bool = True):
    """What survives a process restart: files and the database. Nothing in memory."""
    for t in list(telegram._WATCH.values()):
        t.cancel()
    telegram._WAITERS.clear()
    telegram._WATCH.clear()
    telegram._PRIOR.clear()
    main.RUNS.clear()
    main.TASKS.clear()
    tg_state.reset()
    tg_state.ARMED.clear()
    telegram.INSTANCE = "proc-" + __import__("secrets").token_hex(4)  # a new process has a new instance id
    if expire:
        expire_leases()


def expire_leases():
    """Time passes: the dead process's leases (inbox, outbox, watch) run out, as they do LEASE seconds after its
    last renewal. A new process id alone is NOT enough to take its work (that is what a live second instance has)."""
    past = tg_state.iso(tg_state.now() - 1)
    b = asyncio.run(tg_state.backend())
    for kind, st in (("update", "processing"), ("outbox", "sending"), ("watch", "running")):
        for r in asyncio.run(b.select({"kind": kind, "status": st}, limit=500)):
            if r.get("next_at") is not None:
                asyncio.run(b.update({"key": r["key"]}, {"next_at": past}))
    tg_state.reset()


def rows(kind=None):
    path = tg_state.sqlite_path()
    with sqlite3.connect(path) as c:
        c.row_factory = sqlite3.Row
        q = "select * from telegram_state" + (" where kind = ?" if kind else "")
        return [dict(r) for r in c.execute(q, (kind,) if kind else ())]


def db_bytes() -> bytes:
    """Everything the SQLite store holds on disk, including its write-ahead log."""
    import glob
    out = b""
    for p in glob.glob(tg_state.sqlite_path() + "*"):
        with open(p, "rb") as f:
            out += f.read()
    return out


class FakeRun:
    """The parts of orchestrator.Run that the Telegram channel reads."""

    def __init__(self, rid, owner, resumed_from=None, awaiting=None, tasks=None, blocking=None):
        self.id, self.owner, self.events, self.status, self.source = rid, owner, [], "running", "telegram"
        self.resumed_from, self.awaiting = resumed_from, awaiting
        self._decision = asyncio.Event() if awaiting else None
        self.tasks = tasks or {}
        self.brief = {"blocking": blocking or []}
        self.plan_decision = self.clarification = None
        self.goal = "هدف"

    async def emit(self, t, d):
        self.events.append({"type": t, **d})


def _msg(n, text, user=555, chat=555):
    return {"message_id": 1000 + n, "text": text, "from": {"id": user, "username": "own"}, "chat": {"id": chat, "type": "private"}}


def _cb(c, secret, n, data, user=555):
    return c.post("/api/telegram/webhook", headers={"X-Telegram-Bot-Api-Secret-Token": secret},
                  json={"update_id": n, "callback_query": {"id": f"cb{n}", "data": data, "from": {"id": user},
                                                           "message": {"chat": {"id": user, "type": "private"}}}})


def _no_launch(monkeypatch):
    started = []

    async def fake_launch(req, owner, cfg, ident=None, prior=None, prev=None, source="web", llm_factory=None,
                          run_id=None, gate=None, on_start=None):
        started.append(req.goal)

        class R:
            id = run_id or f"run{len(started)}"
        if gate:
            await gate(R)
        if on_start:
            await on_start(R, False)
        return R()
    monkeypatch.setattr(main, "launch", fake_launch)
    return started


def _dummy(*parts):  # secret-looking test values are built at run time (the gitleaks scan reads the source)
    return "".join(parts)


# ------------------------------------------------------------------ restart: pending conversations are restored
def test_agent_question_survives_restart_answer_is_saved_not_a_new_task_and_reused_on_resume(bot, monkeypatch):
    c = TestClient(app)
    secret = _setup(c, bot)
    _pair(c, secret)
    owner = telegram.link()["owner"]
    started = _no_launch(monkeypatch)
    run = FakeRun("runQ", owner)
    main.RUNS["runQ"] = run
    q = "ما اسم المورد الذي تتعامل معه في جدة؟"

    async def asked_then_killed():
        t = asyncio.create_task(telegram.ask("runQ", q))
        await asyncio.sleep(0.05)
        t.cancel()  # the process dies while the agent waits
        with pytest.raises(asyncio.CancelledError):
            await t
    asyncio.run(asked_then_killed())
    assert [r["status"] for r in rows("ask")] == ["open"] and rows("pending")[0]["status"] == "open"

    restart()  # before: in-memory _PENDING/_ASKS were lost here and the answer below became a new task
    c = TestClient(app)
    assert _update(c, secret, 30, "مورد الشرق").status_code == 200
    assert started == []  # the answer did not start a task
    a = rows("ask")[0]
    assert a["status"] == "answered" and a["sealed"].startswith("v1:")
    assert "مورد الشرق".encode() not in db_bytes()  # the answer is stored only as ciphertext
    assert "حفظتُ إجابتك" in bot.texts() and rows("pending")[0]["status"] == "answered"

    restart()
    resumed = FakeRun("runQ2", owner, resumed_from="runQ")
    main.RUNS["runQ2"] = resumed
    n_sent = len(bot.sent())
    assert asyncio.run(telegram.ask("runQ2", q)) == "مورد الشرق"  # restored, not asked again
    assert [e["type"] for e in resumed.events] == ["owner_answer_restored"]
    assert len(bot.sent()) == n_sent
    other = FakeRun("runZ", owner)  # a run that does not continue runQ does not get runQ's answer
    main.RUNS["runZ"] = other

    async def other_asks():
        t = asyncio.create_task(telegram.ask("runZ", q))
        await asyncio.sleep(0.05)
        t.cancel()
    asyncio.run(other_asks())
    assert [e["type"] for e in other.events] == ["owner_question"]


def test_secret_pending_survives_restart_value_goes_to_vault_only(bot, monkeypatch, caplog):
    c = TestClient(app)
    secret = _setup(c, bot)
    _pair(c, secret)
    started = _no_launch(monkeypatch)
    _update(c, secret, 20, "/secret SUPPLIER_PORTAL_KEY")
    restart()
    value = _dummy("sup", "plier-", "Zq7", "-portal-", "9931")
    c = TestClient(app)
    _update(c, secret, 21, value)
    assert vault.read("SUPPLIER_PORTAL_KEY", "owner", "test") == value and started == []
    assert bot.sent("deleteMessage")[-1] == {"chat_id": 555, "message_id": 1021}
    assert value.encode() not in db_bytes()
    assert value not in caplog.text and value not in json.dumps(bot.calls, ensure_ascii=False)
    p = rows("pending")[0]
    assert p["status"] == "answered" and "SUPPLIER_PORTAL_KEY" in p["payload"] and value not in p["payload"]


def test_sensitive_agent_question_answered_after_restart_stores_only_the_name(bot, monkeypatch):
    c = TestClient(app)
    secret = _setup(c, bot)
    _pair(c, secret)
    owner = telegram.link()["owner"]
    main.RUNS["runS"] = FakeRun("runS", owner)

    async def asked_then_killed():
        t = asyncio.create_task(telegram.ask("runS", "أرسل رمز التحقق من البوابة", "PORTAL_OTP"))
        await asyncio.sleep(0.05)
        t.cancel()
    asyncio.run(asked_then_killed())
    restart()
    otp = _dummy("83", "42", "11")
    _update(TestClient(app), secret, 31, otp)
    assert vault.read("PORTAL_OTP", "owner", "test") == otp
    a = rows("ask")[0]
    assert a["status"] == "answered" and a["sealed"] is None and json.loads(a["payload"])["vault_name"] == "PORTAL_OTP"
    assert otp.encode() not in db_bytes()
    restart()
    main.RUNS["runS2"] = FakeRun("runS2", owner, resumed_from="runS")
    out = asyncio.run(telegram.ask("runS2", "أرسل رمز التحقق من البوابة", "PORTAL_OTP"))
    assert "PORTAL_OTP" in out and otp not in out  # the resumed agent gets the name, never the value


def test_pairing_code_survives_restart_and_is_single_use(bot):
    c = TestClient(app)
    secret = _setup(c, bot)
    r = c.post("/api/admin/telegram/pair", json={}, headers={**H, "x-client-key": OWNER_KEY})
    code = r.json()["code"]
    assert code.encode() not in db_bytes()  # only its hash is stored
    restart()
    c = TestClient(app)
    _update(c, secret, 2, "/start " + code)
    assert telegram.link()["chat_id"] == 555
    _update(c, secret, 3, "/start " + code, user=777, chat=777)  # the same code again: used up
    assert telegram.link()["chat_id"] == 555 and "خاص بمالكه" in bot.texts()


# ------------------------------------------------------------------ no double execution
def test_redelivered_update_after_restart_does_not_start_the_task_twice(bot, monkeypatch):
    c = TestClient(app)
    secret = _setup(c, bot)
    _pair(c, secret)
    started = _no_launch(monkeypatch)
    _update(c, secret, 10, "اكتب رسالة ترحيب قصيرة لعملاء المتجر")
    assert len(started) == 1
    restart()  # before: _SEEN was in memory, so this redelivery started a second identical task
    c = TestClient(app)
    assert _update(c, secret, 10, "اكتب رسالة ترحيب قصيرة لعملاء المتجر").status_code == 200
    assert len(started) == 1 and telegram.STATS["duplicates"] >= 1
    u = [r for r in rows("update") if r["key"].endswith(":10")][0]
    w = rows("watch")
    assert u["status"] == "done" and u["sealed"] is None  # processed: the stored copy of the message is erased
    assert len(w) == 1 and u["run_id"] == w[0]["run_id"] and w[0]["status"] == "running"


def test_concurrent_redeliveries_start_one_task(bot, monkeypatch):
    c = TestClient(app)
    secret = _setup(c, bot)
    _pair(c, secret)
    started = _no_launch(monkeypatch)
    codes, barrier = [], threading.Barrier(8)

    def deliver():
        cl = TestClient(app)
        barrier.wait()
        codes.append(_update(cl, secret, 77, "حلل المبيعات الأسبوعية").status_code)
    ts = [threading.Thread(target=deliver) for _ in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert codes == [200] * 8 and len(started) == 1


def test_update_left_unfinished_by_a_dead_process_is_processed_from_the_inbox_once(bot, monkeypatch):
    """Before the correction such an update was only reported ("send it again"); now its stored copy is processed by
    the next process, once, without the owner resending anything."""
    c = TestClient(app)
    secret = _setup(c, bot)
    _pair(c, secret)
    started = _no_launch(monkeypatch)
    upd = {"update_id": 500, "message": _msg(500, "اكتب خطة تسويق لمتجر العطور")}
    asyncio.run(tg_state.receive_update(telegram._bot(), 500, "message", upd))  # stored and acked, then died
    k501 = tg_state.ukey(telegram._bot(), 501)
    asyncio.run(tg_state.receive_update(telegram._bot(), 501, "message",
                                        {"update_id": 501, "message": _msg(501, "حلل منافسي المتجر")}))
    asyncio.run(tg_state.lease_update(k501, "dead-process"))  # was being processed when the process died
    assert "العطور".encode() not in db_bytes()  # stored sealed
    restart()
    out = asyncio.run(telegram.recover())
    assert out["updates"] == 2 and sorted(started) == sorted(["اكتب خطة تسويق لمتجر العطور", "حلل منافسي المتجر"])
    assert {r["status"] for r in rows("update") if r["key"].endswith((":500", ":501"))} == {"done"}
    assert "أعد إرسالها" not in bot.texts()
    restart()
    assert asyncio.run(telegram.recover())["updates"] == 0 and len(started) == 2  # never twice
    assert _update(TestClient(app), secret, 500, "اكتب خطة تسويق لمتجر العطور").status_code == 200
    assert len(started) == 2


# ------------------------------------------------------------------ confirmations: clarification and plan approval
def test_clarification_answers_survive_restart_and_apply_to_the_resumed_run(bot):
    c = TestClient(app)
    secret = _setup(c, bot)
    _pair(c, secret)
    lk = telegram.link()
    run = FakeRun("runC", lk["owner"], awaiting="clarification", blocking=["subject", "budget"])
    main.RUNS["runC"] = run
    qs = [{"key": "subject", "question": "ما المنتج؟"}, {"key": "budget", "question": "ما الميزانية؟"}]
    asyncio.run(telegram._report(run, lk, {"type": "clarification_needed", "questions": qs,
                                           "blocking": ["subject", "budget"]}, True))
    _update(c, secret, 60, "قهوة مختصة")
    restart()  # the run is gone; the first answer and the second question are on disk
    c = TestClient(app)
    _update(c, secret, 61, "خمسون ألف ريال")
    assert "حفظتُ إجاباتك" in bot.texts()
    cl = rows("clarify")[0]
    assert cl["status"] == "decided" and "قهوة".encode() not in db_bytes()
    restart()
    resumed = FakeRun("runC2", lk["owner"], resumed_from="runC", awaiting="clarification", blocking=["subject", "budget"])
    main.RUNS["runC2"] = resumed
    n = len(bot.sent())
    asyncio.run(telegram._report(resumed, lk, {"type": "clarification_needed", "questions": qs,
                                               "blocking": ["subject", "budget"]}, True))
    assert resumed._decision.is_set()
    assert resumed.clarification["answers"] == {"subject": "قهوة مختصة", "budget": "خمسون ألف ريال"}
    assert not resumed.clarification["assume"] and resumed.clarification["restored_from"] == "runC"
    assert "استخدمتُ إجاباتك المحفوظة" in bot.texts() and len(bot.sent()) == n + 1  # no question asked again
    assert rows("clarify")[0]["status"] == "decided"  # not applied until the run saved it
    asyncio.run(telegram._report(resumed, lk, {"type": "clarification_answered", "persisted": True}, True))
    assert rows("clarify")[0]["status"] == "applied"


def _tasks(*titles):
    return {f"t{i}": {"id": f"t{i}", "title": t, "role": "writer", "parent": None} for i, t in enumerate(titles, 1)}


def test_plan_decision_pressed_after_restart_applies_only_to_the_same_plan(bot):
    c = TestClient(app)
    secret = _setup(c, bot)
    _pair(c, secret)
    lk = telegram.link()
    plan = _tasks("جمع الأسعار", "كتابة التقرير")
    run = FakeRun("runP", lk["owner"], awaiting="plan", tasks=plan)
    main.RUNS["runP"] = run
    asyncio.run(telegram._report(run, lk, {"type": "plan_awaiting_approval"}, True))
    restart()
    c = TestClient(app)
    _cb(c, secret, 70, "pa:runP")
    assert "حفظتُ قرارك" in bot.texts() and rows("plan")[0]["status"] == "decided"
    _cb(c, secret, 71, "pr:runP")  # a second press cannot change a recorded decision
    assert json.loads(rows("plan")[0]["payload"])["decision"]["action"] == "approve"
    restart()
    other = FakeRun("runP3", lk["owner"], resumed_from="runP", awaiting="plan", tasks=_tasks("خطة مختلفة"))
    main.RUNS["runP3"] = other
    asyncio.run(telegram._report(other, lk, {"type": "plan_awaiting_approval"}, True))
    assert not other._decision.is_set()  # a different plan is not approved by an old decision
    same = FakeRun("runP2", lk["owner"], resumed_from="runP", awaiting="plan", tasks=plan)
    main.RUNS["runP2"] = same
    asyncio.run(telegram._report(same, lk, {"type": "plan_awaiting_approval"}, True))
    assert same._decision.is_set() and same.plan_decision["action"] == "approve"
    assert same.plan_decision["restored_from"] == "runP"


def test_resumed_run_whose_plan_was_never_approved_waits_for_approval():
    """Before P1-1 a run stopped while its plan waited for approval was resumed without asking (approve_plan=False)."""
    from tests.test_resume import CountingLLM, _prior
    from app.orchestrator import Orchestrator, Run
    prior = {**_prior("x"), "approve_plan": True, "plan_decision": None}

    async def go():
        llm = CountingLLM()
        run = Run(goal="هدف أصلي", llm_public={}, approve_plan=True)
        run.resumed_from = prior["id"]
        t = asyncio.create_task(Orchestrator(run, llm, prior=prior).execute())
        for _ in range(100):
            await asyncio.sleep(0.01)
            if run.awaiting == "plan":
                break
        assert run.awaiting == "plan" and llm.agent_calls == []  # nothing runs before the decision
        run.plan_decision = {"action": "approve", "dropped": [], "note": None, "at": time.time()}
        run._decision.set()
        await t
        return run, llm
    run, llm = asyncio.run(go())
    assert run.status == "done" and sorted(llm.agent_calls) == ["t2", "t3"]


def test_launch_requires_approval_again_only_for_an_undecided_plan(monkeypatch):
    from tests.test_resume import CountingLLM, _prior
    cfg = type("C", (), {"provider": "free", "owner": False, "public": lambda s: {}})()
    monkeypatch.setattr(store, "enabled", lambda: False)

    async def go(prior):
        store._CLAIMS.clear()  # each scenario continues the same stopped run anew (one claim per world)
        run = await main.launch(main.RunRequest(goal="هدف أصلي"), "x", cfg, prior=prior, llm_factory=lambda c: CountingLLM())
        main.TASKS[run.id].cancel()
        return run
    assert asyncio.run(go({**_prior("x"), "approve_plan": True, "plan_decision": None})).approve_plan
    decided = {**_prior("x"), "approve_plan": True, "plan_decision": {"action": "approve"}}
    r = asyncio.run(go(decided))
    assert not r.approve_plan and r.resumed_from == "abcabcabcabc"
    assert not asyncio.run(go(_prior("x"))).approve_plan


# ------------------------------------------------------------------ isolation
def test_one_owner_cannot_read_or_answer_another_owners_state(bot):  # bot: vault key configured
    owner_a, owner_b = "a" * 64, "b" * 64

    async def go():
        await tg_state.open_ask("q1", "runA", owner_a, 555, "سؤال للمالك أ", None, 600)
        await tg_state.set_pending(555, owner_a, {"kind": "ask", "qid": "q1", "run": "runA"}, 600)
        await tg_state.open_plan("runA", owner_a, 555, "fp")
        await tg_state.save_clarify("runA", owner_a, 555, {"action": "answer", "answers": {"subject": "سر أ"}})
        assert await tg_state.get_pending(555, owner_b) is None
        assert await tg_state.get_pending(999, owner_a) is None  # another chat of the same owner
        assert await tg_state.get_ask("q1", owner_b) is None
        assert not await tg_state.answer_ask("q1", owner_b, "تدخل")
        assert not await tg_state.decide_plan("runA", owner_b, {"action": "approve"})
        assert await tg_state.saved_clarify(["runA"], owner_b) is None
        assert await tg_state.saved_answer(["runA"], owner_b, "سؤال للمالك أ", None) is None
        assert not await tg_state.close_pending(555, owner_b)
        assert (await tg_state.get_ask("q1", owner_a))["open"]  # untouched by B
        assert await tg_state.answer_ask("q1", owner_a, "جواب أ")
    asyncio.run(go())


def test_web_answer_needs_the_runs_owner_and_unlink_closes_pending(bot):
    c = TestClient(app)
    secret = _setup(c, bot)
    _pair(c, secret)
    owner = telegram.link()["owner"]
    run = FakeRun("runW", owner)
    main.RUNS["runW"] = run

    async def flow():
        t = asyncio.create_task(telegram.ask("runW", "ما لون الشعار المطلوب؟"))
        await asyncio.sleep(0.05)
        qid = run.events[0]["qid"]
        other = TestClient(app).post("/api/runs/runW/answer", json={"qid": qid, "text": "أحمر"},
                                     headers={"X-Client-Key": "cli_" + "z" * 32})
        assert other.status_code == 404  # not this caller's run
        t.cancel()
    asyncio.run(flow())
    c.post("/api/admin/telegram/unlink", headers=H)
    assert rows("pending")[0]["status"] == "unlinked"


# ------------------------------------------------------------------ concurrency
def test_concurrent_answers_one_winner_and_no_lost_clarification_update(bot):
    owner = "c" * 64

    async def go():
        await tg_state.open_ask("qc", "runX", owner, 555, "سؤال", None, 600)
        res = await asyncio.gather(*[tg_state.answer_ask("qc", owner, f"جواب {i}") for i in range(20)])
        assert res.count(True) == 1
        a = await tg_state.get_ask("qc", owner)
        assert a["answer"] == f"جواب {res.index(True)}"
        res = await asyncio.gather(*[tg_state.receive_update("1", 9, "message", {"update_id": 9}) for _ in range(20)])
        assert res.count(True) == 1
        leases = await asyncio.gather(*[tg_state.lease_update(tg_state.ukey("1", 9), f"w{i}") for i in range(20)])
        assert sum(1 for x in leases if x) == 1  # one worker processes it
        rev = await tg_state.set_pending(555, owner, {"kind": "clarify", "run": "runX", "questions": []}, 600, answers={})
        both = await asyncio.gather(tg_state.save_pending_answers(555, owner, rev, {"subject": "أ"}),
                                    tg_state.save_pending_answers(555, owner, rev, {"budget": "ب"}))
        assert sum(1 for x in both if x) == 1  # the loser is told (None) and must re-read; nothing is overwritten silently
    asyncio.run(go())


def test_two_answers_in_parallel_through_telegram_wake_the_agent_once(bot):
    c = TestClient(app)
    secret = _setup(c, bot)
    _pair(c, secret)
    owner = telegram.link()["owner"]
    run = FakeRun("runR", owner)
    main.RUNS["runR"] = run

    async def flow():
        t = asyncio.create_task(telegram.ask("runR", "كم عدد الفروع؟"))
        await asyncio.sleep(0.05)
        lk = telegram.link()
        p = await tg_state.get_pending(555, owner)
        await asyncio.gather(telegram._record_answer(555, lk, p["qid"], "ثلاثة"),
                             telegram._record_answer(555, lk, p["qid"], "خمسة"))
        return await t
    out = asyncio.run(flow())
    assert out in ("ثلاثة", "خمسة") and [e["type"] for e in run.events] == ["owner_question", "owner_answered"]
    assert "أُجيب عنه" in bot.texts()


# ------------------------------------------------------------------ TTL and cleanup
def test_ttl_expires_open_items_keeps_evidence_and_deletes_only_tokens(bot, monkeypatch):
    owner = "d" * 64
    clock = {"t": 1_800_000_000.0}
    monkeypatch.setattr(tg_state, "now", lambda: clock["t"])

    async def go():
        await tg_state.receive_update("1", 1, "message", {"update_id": 1})
        await tg_state.receive_update("1", 2, "message", {"update_id": 2})  # never processed: must not be deleted
        await tg_state.lease_update(tg_state.ukey("1", 1), "w")
        await tg_state.finish_update(tg_state.ukey("1", 1), "done")
        await tg_state.open_ask("qt", "runT", owner, 555, "سؤال", None, 60)
        await tg_state.set_pending(555, owner, {"kind": "ask", "qid": "qt", "run": "runT"}, 60)
        await tg_state.open_ask("qd", "runT", owner, 555, "سؤال آخر", None, 60)
        assert await tg_state.answer_ask("qd", owner, "جواب")
        await tg_state.put_pair("sha1", owner, None, 60)
        clock["t"] += 61
        assert await tg_state.get_pending(555, owner) is None  # expired on read
        assert not await tg_state.answer_ask("qt", owner, "متأخر")  # an expired question takes no answer
        assert await tg_state.consume_pair("sha1") is None
        r = await tg_state.cleanup()
        assert r["expired"] >= 2
        clock["t"] += tg_state.UPDATE_TTL + tg_state.KEEP_CLOSED
        r = await tg_state.cleanup()
        assert r["deleted"] >= 3  # the processed update, the pending pointer and the pairing code
    asyncio.run(go())
    left = {r["key"]: r["status"] for r in rows()}
    # the run's questions stay as evidence; an update never processed stays until it is
    assert left == {"ask:qt": "expired", "ask:qd": "answered", "upd:1:2": "received"}


# ------------------------------------------------------------------ store outage
def test_store_outage_fails_closed_then_recovers_without_duplicates(bot, monkeypatch, tmp_path):
    """Postgres through PostgREST unreachable: the webhook answers 503 (Telegram redelivers later), nothing runs, no
    reply becomes a task. When the store is back, the redelivered update is processed once."""
    c = TestClient(app)
    secret = _setup(c, bot)
    _pair(c, secret)
    started = _no_launch(monkeypatch)
    table: dict = {}
    down = {"on": True}

    def pgrst(request: httpx.Request) -> httpx.Response:  # a minimal PostgREST for one table (eq/in filters)
        if down["on"]:
            raise httpx.ConnectError("db down")
        q = dict(request.url.params)
        if request.method == "POST":
            body = json.loads(request.content)
            prefer = request.headers.get("prefer", "")
            for row in body if isinstance(body, list) else [body]:
                if row["key"] in table and "ignore-duplicates" in prefer:
                    continue
                if row["key"] in table and "merge-duplicates" not in prefer:
                    return httpx.Response(409, json={"code": "23505"})
                table[row["key"]] = {**table.get(row["key"], {}), **row}
            return httpx.Response(201)

        def match(r):
            for k, v in q.items():
                if k in ("select", "order", "limit"):
                    continue
                op, _, val = v.partition(".")
                cur = r.get(k)
                if op == "eq" and str(cur) != val:
                    return False
                if op == "in" and str(cur) not in [x.strip('"') for x in val.strip("()").split(",")]:
                    return False
                if op in ("lt", "gt") and (cur is None or (cur >= val if op == "lt" else cur <= val)):
                    return False
            return True
        hit = [r for r in table.values() if match(r)]
        if request.method == "PATCH":
            ch = json.loads(request.content)
            for r in hit:
                r.update(ch)
        if request.method == "DELETE":
            for r in hit:
                table.pop(r["key"])
        return httpx.Response(200, json=hit)
    monkeypatch.setattr(store, "URL", "https://db.example")
    monkeypatch.setattr(store, "KEY", "k")
    monkeypatch.setattr(tg_state, "TRANSPORT", httpx.MockTransport(pgrst))
    tg_state.reset()
    assert _update(c, secret, 90, "حلل المبيعات").status_code == 503
    assert started == [] and tg_state.health()["last_error"]
    down["on"] = False  # connection restored
    assert _update(c, secret, 90, "حلل المبيعات").status_code == 200
    assert _update(c, secret, 90, "حلل المبيعات").status_code == 200
    assert started == ["حلل المبيعات"] and tg_state.health()["backend"] == "postgres"
    down["on"] = True  # outage while a reply is pending: never turned into a task
    assert _update(c, secret, 91, "جواب").status_code == 503 and len(started) == 1


def test_missing_table_uses_sqlite_and_says_why(bot, monkeypatch):  # bot: vault key configured
    def pgrst(request):
        return httpx.Response(404, json={"code": "42P01", "message": "relation does not exist"})
    monkeypatch.setattr(store, "URL", "https://db.example")
    monkeypatch.setattr(store, "KEY", "k")
    monkeypatch.setattr(tg_state, "TRANSPORT", httpx.MockTransport(pgrst))
    tg_state.reset()
    assert asyncio.run(tg_state.receive_update("1", 1, "message", {"update_id": 1}))
    h = tg_state.health()
    assert {k: h[k] for k in ("backend", "reason", "last_error")} == {"backend": "sqlite", "reason": "migration_003_not_applied", "last_error": None}
    assert set(h["sqlite_storage"]) == {"mount", "fstype", "persistent"}  # where the file lives (evidence)
    monkeypatch.setenv("AGOS_ADMIN_CODE", "health-test-admin-code-0123")
    assert TestClient(app).get("/api/admin/health", headers={"X-Admin-Code": "health-test-admin-code-0123"}).json()[
        "telegram_state"]["backend"] == "sqlite"


# ------------------------------------------------------------------ recovery of result delivery
def test_result_of_a_run_finished_before_restart_is_delivered_once(bot, monkeypatch):
    c = TestClient(app)
    _pair(c, _setup(c, bot))
    lk = telegram.link()
    stored = {"runD": {"id": "runD", "owner": lk["owner"], "status": "done", "result": "الخلاصة: جاهز.", "files": [],
                       "heartbeat_at": time.time()},
              "runI": {"id": "runI", "owner": lk["owner"], "status": "running", "result": None,
                       "heartbeat_at": time.time() - 999}}

    async def load(rid):
        return stored.get(rid)
    monkeypatch.setattr(store, "enabled", lambda: True)
    monkeypatch.setattr(store, "load", load)
    monkeypatch.setattr(store, "load_checked", load)
    asyncio.run(tg_state.watch("runD", lk["owner"], 555, True))
    asyncio.run(tg_state.watch("runI", lk["owner"], 555, True))
    monkeypatch.setattr(tg_state, "backend", _sqlite_only)
    restart()
    out = asyncio.run(telegram.recover())
    assert out["delivered"] == 1 and out["interrupted"] == 1
    assert "انتهت المهمة runD" in bot.texts() and "توقفت المهمة runI بإعادة تشغيل الخادم" in bot.texts()
    n = len(bot.sent())
    out = asyncio.run(telegram.recover())
    assert out["delivered"] == 0 and out["interrupted"] == 0 and len(bot.sent()) == n  # never twice


async def _sqlite_only():
    b = tg_state._BACKEND.get("b")
    if b is None:
        b = tg_state._BACKEND["b"] = tg_state.SQLiteBackend(tg_state.sqlite_path())
    return b


def test_live_result_is_not_sent_twice_by_two_watchers(bot):
    c = TestClient(app)
    _pair(c, _setup(c, bot))

    class Done:
        id, status, result, files, deliverable, source = "runF", "done", "تم.", [], None, "telegram"

        def full(self):
            return {"id": self.id}
    lk = telegram.link()
    asyncio.run(tg_state.watch("runF", lk["owner"], 555, True))
    asyncio.run(telegram._deliver(Done(), 555))
    asyncio.run(telegram._deliver(Done(), 555))
    assert bot.texts().count("انتهت المهمة runF") == 1


def test_probe_writes_reads_updates_and_deletes_one_row_and_reports_no_secret(bot, monkeypatch):
    import subprocess
    import sys
    r = asyncio.run(tg_state.probe())
    assert r["ok"] and r["backend"] == "sqlite" and r["error"] is None
    assert asyncio.run(tg_state.get_update(r["key"])) is None  # gone
    env = {**os.environ, "SUPABASE_URL": "", "SUPABASE_SERVICE_KEY": ""}
    p = subprocess.run([sys.executable, "-m", "app.tg_state", "probe"], capture_output=True, text=True, env=env)
    assert p.returncode == 0 and json.loads(p.stdout)["ok"] is True
    assert "KEK" not in p.stdout and os.environ.get("AGOS_BYOK_KEK", "-") not in p.stdout


def test_owner_verification_script_is_read_only_apart_from_the_probe_row():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    s = "\n".join(x for x in open(os.path.join(root, "deploy", "p1_1_verify.sh")).read().splitlines()
                  if not x.lstrip().startswith("#"))  # the commands, not the comments
    for bad in ("down", "prune", "restart", " rm ", "up -d", "stop", "iptables", "ufw", "drop ", "delete from",
                "alter ", "grant ", "revoke ", "003_telegram_state"):
        assert bad not in s.lower(), bad
