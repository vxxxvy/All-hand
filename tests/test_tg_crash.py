"""P1-1 correction: crash injection at every loss window of the Telegram channel.

Each test: run the operation, stop it at a named point (tg_state.crashpoint -> Crash, i.e. the process "dies" there:
nothing after it runs, nothing in memory survives), restart (tests/test_tg_state.restart: only files and the database
remain, new instance id), run startup recovery, then check: the state is restored, no message / answer / decision is
lost, no task is started twice, and nothing is recorded as delivered before Telegram confirmed it.
tests/test_tg_restart_process.py repeats the key windows with a real SIGKILL of a uvicorn child process.
"""
import asyncio
import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app import main, store, telegram, tg_state, vault
from app.main import app
from tests.test_tg_state import (FakeRun, _msg, _no_live_runs, _sqlite_only, _tasks, db_bytes,  # noqa: F401
                                 expire_leases,
                                 restart, rows)
from tests.test_telegram import _asked, _pair, _setup, _update, bot  # noqa: F401 (bot is a fixture)


def _no_launch(monkeypatch):
    """main.launch stand-in: records the start, passes the gate like the real run task does, and is live in RUNS
    (status running) like a real run, until restart() drops it."""
    started = []

    async def fake_launch(req, owner, cfg, ident=None, prior=None, prev=None, source="web", llm_factory=None,
                          run_id=None, gate=None, on_start=None):
        r = FakeRun(run_id or f"run{len(started) + 1}", owner)
        if gate and not await gate(r):
            return r
        if on_start and not await on_start(r, False):
            return r
        started.append(req.goal)
        main.RUNS[r.id] = r
        return r
    monkeypatch.setattr(main, "launch", fake_launch)
    return started


def _linked(bot):
    c = TestClient(app)
    secret = _setup(c, bot)
    _pair(c, secret)
    return c, secret, telegram.link()


def feed(n, text=None, crash=None, data=None):
    """Telegram delivers update n (stored in the inbox, as the webhook does), then it is processed, dying at `crash`."""
    upd = {"update_id": n, "message": _msg(n, text)} if data is None else {
        "update_id": n, "callback_query": {"id": f"cb{n}", "data": data, "from": {"id": 555},
                                           "message": {"chat": {"id": 555, "type": "private"}}}}
    asyncio.run(tg_state.receive_update(telegram._bot(), n, "callback" if data else "message", upd))
    if crash:
        tg_state.ARMED.add(crash)
        with pytest.raises(tg_state.Crash):
            asyncio.run(telegram.process_update(tg_state.ukey(telegram._bot(), n)))
        assert crash not in tg_state.ARMED  # the point was actually reached
    else:
        asyncio.run(telegram.process_update(tg_state.ukey(telegram._bot(), n)))


def out(idem=None, prefix=None):
    rs = rows("outbox")
    if idem:
        return [r for r in rs if r["key"] == tg_state.okey(idem)][0]
    return [r for r in rs if r["key"].startswith(tg_state.okey(prefix))]


def upd_row(n):
    return [r for r in rows("update") if r["key"] == tg_state.ukey(telegram._bot(), n)][0]


def recover():
    return asyncio.run(telegram.recover())


# ------------------------------------------------------------------ inbox
def test_crash_after_receive_before_processing_the_message_is_processed_after_restart(bot):
    _c, _s, lk = _linked(bot)
    asyncio.run(tg_state.receive_update(telegram._bot(), 20, "message", {"update_id": 20, "message": _msg(20, "/status")}))
    restart()  # died after Telegram got "ok", before the background task ran
    n = bot.texts().count("AGOS يعمل")
    assert recover()["updates"] == 1
    assert bot.texts().count("AGOS يعمل") == n + 1 and upd_row(20)["status"] == "done"
    restart()
    recover()
    assert bot.texts().count("AGOS يعمل") == n + 1  # processed once


def test_a_store_outage_never_uses_up_attempts_and_never_drops_the_update(bot, monkeypatch):
    _c, _s, lk = _linked(bot)

    async def boom(*a, **k):
        raise tg_state.Unavailable("x")
    monkeypatch.setattr(telegram, "_on_message", boom)
    feed(21, "/status")
    for _ in range(tg_state.MAX_ATTEMPTS + 2):
        asyncio.run(telegram.process_update(tg_state.ukey(telegram._bot(), 21)))
    r = upd_row(21)
    assert r["status"] == "received" and r["sealed"] and r["attempts"] == 0  # kept whole, attempts refunded
    assert "بعد عدة محاولات" not in bot.texts()


def test_an_unexpected_error_is_retried_with_the_update_kept_then_given_up_with_a_notice(bot, monkeypatch):
    _c, _s, lk = _linked(bot)
    calls = []

    async def boom(*a, **k):
        calls.append(1)
        raise KeyError("x")  # a bug, not the store
    monkeypatch.setattr(telegram, "_on_message", boom)
    feed(22, "/status")
    r = upd_row(22)
    assert r["status"] == "received" and r["sealed"] and r["attempts"] == 1  # NOT erased on the first failure
    assert json.loads(r["payload"])["last_error"].startswith("KeyError@") and not out(prefix=r["key"])
    for _ in range(tg_state.MAX_ATTEMPTS - 1):
        asyncio.run(telegram.process_update(r["key"]))
    r = upd_row(22)
    assert len(calls) == tg_state.MAX_ATTEMPTS
    assert r["status"] == "failed" and r["sealed"] is None and json.loads(r["payload"])["reason"].startswith("KeyError@")
    assert out(f"{r['key']}:failed")["status"] == "sent" and bot.texts().count("بعد عدة محاولات") == 1
    asyncio.run(telegram.process_update(r["key"]))  # finished: nothing more
    assert len(calls) == tg_state.MAX_ATTEMPTS and bot.texts().count("بعد عدة محاولات") == 1


def test_a_permanent_error_is_final_at_once_with_the_notice_queued_before_the_copy_is_erased(bot, monkeypatch):
    _c, _s, lk = _linked(bot)

    async def bad(*a, **k):
        raise telegram.Permanent("unusable")
    monkeypatch.setattr(telegram, "_on_message", bad)
    feed(23, "/status", crash="inbox.after_failure_notice")  # died after queuing the notice, before erasing
    r = upd_row(23)
    assert r["status"] == "processing" and r["sealed"]  # nothing erased yet
    assert out(f"{r['key']}:failed")["status"] == "sent"
    restart()
    monkeypatch.setattr(telegram, "_on_message", bad)
    recover()
    r = upd_row(23)
    assert r["status"] == "failed" and r["sealed"] is None and "permanent" in json.loads(r["payload"])["reason"]
    assert bot.texts().count("بعد عدة محاولات") == 1  # the notice once, across the crash


# ------------------------------------------------------------------ claim -> first save -> executing (the blocker window)
def _watch_row():
    [w] = rows("watch")
    return w, json.loads(w["payload"])


@pytest.mark.parametrize("point", ["launch.after_claim", "launch.after_first_save"])
def test_crash_after_the_claim_before_the_run_executed_starts_the_same_run_again(bot, monkeypatch, point):
    _c, _s, lk = _linked(bot)
    started = _no_launch(monkeypatch)
    feed(60, "اكتب خطة تسويق", crash=point)
    w, p = _watch_row()
    assert started == [] and w["status"] == "running" and not p.get("executing")  # claimed, nothing executed
    rid = w["run_id"]
    restart()
    started = _no_launch(monkeypatch)
    r = recover()
    assert r["relaunched"] == 1 and started == ["اكتب خطة تسويق"]  # started again, from the stored intent
    w, p = _watch_row()
    assert w["run_id"] == rid and p["executing"] and p["relaunches"] == 1  # the same run id, now executing
    assert rid in main.RUNS and bot.texts().count("بدأتُها الآن بالمعرّف نفسه") == 1
    assert bot.texts().count("استلمتُ المهمة") == 1  # the replayed update acknowledges once
    restart()
    started = _no_launch(monkeypatch)
    r = recover()  # executing now: never started a second time
    assert started == [] and r["relaunched"] == 0


def test_crash_after_executing_is_recorded_is_never_started_twice_and_the_notice_is_truthful(bot, monkeypatch):
    _c, _s, lk = _linked(bot)
    started = _no_launch(monkeypatch)
    feed(61, "اكتب خطة تسويق", crash="launch.after_executing")
    w, p = _watch_row()
    assert p["executing"] and p["record_saved"] is False
    restart()
    started = _no_launch(monkeypatch)
    r = recover()
    assert started == [] and r["relaunched"] == 0 and r["interrupted"] == 1
    t = bot.texts()
    assert "لم يُحفظ لها سجل" in t and "العمل المنجز محفوظ" not in t  # no record: it does not claim one
    assert not [b for b in bot.sent() if b.get("reply_markup") and f"rs:{w['run_id']}" in json.dumps(b)]


def test_with_a_saved_record_and_progress_it_is_resumable_not_restarted(bot, monkeypatch):
    _c, _s, lk = _linked(bot)
    started = _no_launch(monkeypatch)
    feed(62, "اكتب خطة تسويق", crash="launch.after_claim")
    w, _p = _watch_row()
    rec = {"id": w["run_id"], "owner": lk["owner"], "status": "running", "heartbeat_at": time.time() - 999,
           "events": [{"type": "run_started"}], "tasks": {}}

    async def load(rid):
        return rec if rid == w["run_id"] else None
    restart()
    started = _no_launch(monkeypatch)
    monkeypatch.setattr(store, "enabled", lambda: True)
    monkeypatch.setattr(tg_state, "backend", _sqlite_only)
    monkeypatch.setattr(store, "load_checked", load)
    r = recover()
    assert started == [] and r["relaunched"] == 0 and "العمل المنجز محفوظ" in bot.texts()


def test_an_unreadable_run_store_decides_nothing(bot, monkeypatch):
    _c, _s, lk = _linked(bot)
    _no_launch(monkeypatch)
    feed(63, "اكتب خطة تسويق", crash="launch.after_claim")
    restart()
    started = _no_launch(monkeypatch)

    async def down(rid):
        raise store.Unreachable("x")
    monkeypatch.setattr(store, "enabled", lambda: True)
    monkeypatch.setattr(tg_state, "backend", _sqlite_only)
    monkeypatch.setattr(store, "load_checked", down)
    r = recover()
    assert started == [] and r["relaunched"] == 0 and r["interrupted"] == 0
    assert _watch_row()[0]["status"] == "running"  # untouched: decided once the store answers
    monkeypatch.setattr(store, "load_checked", lambda rid: asyncio.sleep(0, None))
    asyncio.run(telegram.tick())
    assert started == ["اكتب خطة تسويق"]


def test_crash_during_relaunch_retries_then_gives_up_with_a_notice_never_twice(bot, monkeypatch):
    _c, _s, lk = _linked(bot)
    _no_launch(monkeypatch)
    feed(64, "اكتب خطة تسويق", crash="launch.after_claim")
    for _ in range(telegram.MAX_RELAUNCHES):
        restart()
        started = _no_launch(monkeypatch)
        tg_state.ARMED.add("relaunch.after_claim")
        with pytest.raises(tg_state.Crash):
            recover()
        assert started == []
    restart()
    started = _no_launch(monkeypatch)
    recover()
    w, p = _watch_row()
    assert started == [] and w["status"] == "abandoned" and w["sealed"] is None
    assert bot.texts().count("تعذر بدء المهمة") == 1


def test_a_run_whose_executing_mark_cannot_be_written_does_not_execute(bot, monkeypatch):
    _c, _s, lk = _linked(bot)
    started = _no_launch(monkeypatch)
    real = tg_state.mark_executing

    async def down(rid, holder, saved):
        raise tg_state.Unavailable("x")
    monkeypatch.setattr(tg_state, "mark_executing", down)
    feed(65, "اكتب خطة تسويق")
    assert started == [] and not _watch_row()[1].get("executing")
    monkeypatch.setattr(tg_state, "mark_executing", real)
    asyncio.run(telegram.tick())  # the next pass starts it (same id), once
    assert started == ["اكتب خطة تسويق"] and _watch_row()[1]["executing"]


def test_two_recovering_processes_relaunch_the_run_once(bot, monkeypatch):
    _c, _s, lk = _linked(bot)
    _no_launch(monkeypatch)
    feed(66, "اكتب خطة تسويق", crash="launch.after_claim")
    expire_leases()  # the process that claimed it is gone: its lease ran out
    w = asyncio.run(tg_state.get_watch(_watch_row()[0]["run_id"]))
    assert asyncio.run(tg_state.claim_relaunch(w, "procA")) == 1
    assert asyncio.run(tg_state.claim_relaunch(w, "procB")) is None  # same version read: only one wins


# ------------------------------------------------------------------ every message goes through the outbox
def test_no_message_is_sent_outside_the_outbox():
    import pathlib
    import re as _re
    src = (pathlib.Path(__file__).parent.parent / "app" / "telegram.py").read_text()
    funcs = {}
    for m in _re.finditer(r"^(?:async )?def (\w+)", src, _re.M):
        funcs[m.start()] = m.group(1)
    starts = sorted(funcs)

    def owner_of(i):
        return funcs[max(x for x in starts if x <= i)]
    hits = {owner_of(m.start()) for m in _re.finditer(r'call\("send(Message|Document)"', src)}
    assert hits == {"_send_parts", "_send_doc"}  # only the outbox sender talks to Telegram
    for f in ("app/auth.py", "app/monitor.py", "app/main.py", "app/approvals.py"):
        t = (pathlib.Path(__file__).parent.parent / f).read_text()
        assert "sendMessage" not in t and "sendDocument" not in t


def test_run_event_messages_are_keyed_by_the_run_and_event_and_never_repeated(bot, monkeypatch):
    _c, _s, lk = _linked(bot)
    run = FakeRun("runE", lk["owner"])
    ev = {"type": "task_finished", "task": "t1", "status": "done", "seq": 7}
    run.tasks = {"t1": {"id": "t1", "title": "جمع الأسعار"}}
    asyncio.run(telegram._report_durably(run, lk, ev, True))
    asyncio.run(telegram._report_durably(run, lk, ev, True))  # a second watcher / a retry
    assert out("ev:runE:a0:7:r1")["status"] == "sent" and bot.texts().count("أُنجزت المهمة الفرعية t1") == 1


def test_a_message_that_cannot_be_stored_is_not_sent(bot, monkeypatch):
    _c, _s, lk = _linked(bot)
    n = len(bot.sent())

    async def down(*a, **k):
        raise tg_state.Unavailable("x")
    monkeypatch.setattr(tg_state, "enqueue", down)
    with pytest.raises(tg_state.Unavailable):
        asyncio.run(telegram.say(555, "رسالة لن تُرسل", idem="k1"))
    assert asyncio.run(telegram.notify_owner("تنبيه")) is False
    run = FakeRun("runF", lk["owner"])
    monkeypatch.setattr(telegram, "STATE_TICK", 0)
    monkeypatch.setattr(telegram, "WATCH_RETRIES", 2)
    asyncio.run(telegram._report_durably(run, lk, {"type": "provider_switched", "to": "x", "seq": 1}, True))
    assert len(bot.sent()) == n  # nothing reached Telegram directly


def test_an_agent_question_that_cannot_be_queued_is_not_sent_and_the_agent_is_told(bot, monkeypatch):
    _c, _s, lk = _linked(bot)
    run = FakeRun("runQ", lk["owner"])
    main.RUNS["runQ"] = run
    n = len(bot.sent())
    real = tg_state.enqueue

    async def down(idem, *a, **k):
        if idem.startswith("ask:"):
            raise tg_state.Unavailable("x")
        return await real(idem, *a, **k)
    monkeypatch.setattr(tg_state, "enqueue", down)
    ans = asyncio.run(telegram.ask("runQ", "ما الميزانية؟"))
    assert "تعذر إرسال السؤال" in ans and len(bot.sent()) == n
    assert [a["status"] for a in asyncio.run(tg_state.asks_for_run("runQ", lk["owner"]))] == ["cancelled"]


def test_a_login_code_telegram_refuses_is_cancelled_not_sent_late(bot, monkeypatch):
    _c, _s, lk = _linked(bot)
    monkeypatch.setattr(telegram, "TRANSPORT", httpx.MockTransport(
        lambda r: httpx.Response(400, json={"ok": False, "description": "Bad Request: chat not found"})))
    r = asyncio.run(telegram.send(555, "رمز الدخول إلى AGOS: 123456", idem="otp:s1", retry=False))
    row = out("otp:s1")
    assert r["ok"] is False and row["status"] == "cancelled" and row["sealed"] is None
    assert asyncio.run(telegram.flush_outbox()) == 0


# ------------------------------------------------------------------ long messages: confirmed parts are not re-sent
def _long():
    return "أ" * telegram.MSG_LIMIT + "ب" * telegram.MSG_LIMIT + "ج" * 10


def _parts_sent(bot, ch):
    return sum(1 for b in bot.sent() if b.get("text", "").startswith(ch))


def test_a_rejected_part_is_retried_without_resending_the_parts_already_accepted(bot, monkeypatch):
    _c, _s, lk = _linked(bot)
    real, fails = bot.handler, {"n": 1}

    def flaky(request):
        body = json.loads(request.content) if request.content else {}
        if request.url.path.endswith("/sendMessage") and body.get("text", "").startswith("ب") and fails["n"]:
            fails["n"] -= 1
            return httpx.Response(429, json={"ok": False, "description": "Too Many Requests"})
        return real(request)
    monkeypatch.setattr(telegram, "TRANSPORT", httpx.MockTransport(flaky))
    clock = {"t": time.time()}
    monkeypatch.setattr(tg_state, "now", lambda: clock["t"])
    asyncio.run(telegram.say(555, _long(), idem="long1"))
    r = out("long1")
    assert r["status"] == "pending" and json.loads(r["payload"])["parts_done"] == 1
    clock["t"] += 5
    assert asyncio.run(telegram.flush_outbox()) == 1
    assert out("long1")["status"] == "sent"
    assert (_parts_sent(bot, "أ"), _parts_sent(bot, "ب"), _parts_sent(bot, "ج")) == (1, 1, 1)


def test_crash_between_parts_resends_at_most_that_one_part(bot, monkeypatch):
    _c, _s, lk = _linked(bot)
    tg_state.ARMED.add("outbox.after_part")  # part 1 accepted, died before recording it
    with pytest.raises(tg_state.Crash):
        asyncio.run(telegram.say(555, _long(), idem="long2"))
    restart()
    recover()
    assert out("long2")["status"] == "sent"
    assert (_parts_sent(bot, "أ"), _parts_sent(bot, "ب"), _parts_sent(bot, "ج")) == (2, 1, 1)  # the documented limit
    restart()
    recover()
    assert (_parts_sent(bot, "أ"), _parts_sent(bot, "ب"), _parts_sent(bot, "ج")) == (2, 1, 1)


# ------------------------------------------------------------------ task launch
def test_crash_after_watch_registered_before_launch_starts_the_task_once_after_restart(bot, monkeypatch):
    _c, secret, lk = _linked(bot)
    started = _no_launch(monkeypatch)
    feed(30, "اكتب تقرير المبيعات", crash="launch.after_register")
    assert started == [] and [w["status"] for w in rows("watch")] == ["registered"]
    restart()
    started = _no_launch(monkeypatch)
    recover()
    assert started == ["اكتب تقرير المبيعات"] and [w["status"] for w in rows("watch")] == ["running"]
    assert bot.texts().count("استلمتُ المهمة") == 1
    restart()
    started2 = _no_launch(monkeypatch)
    recover()
    assert _update(TestClient(app), secret, 30, "اكتب تقرير المبيعات").status_code == 200  # Telegram redelivers
    assert started2 == [] and bot.texts().count("استلمتُ المهمة") == 1


def test_crash_after_the_run_claimed_its_watch_does_not_start_it_again(bot, monkeypatch):
    _c, _s, lk = _linked(bot)
    started = _no_launch(monkeypatch)
    feed(31, "حلل المنافسين", crash="launch.after_gate")
    assert started == ["حلل المنافسين"] and rows("watch")[0]["status"] == "running"
    restart()  # the run died with the process
    started = _no_launch(monkeypatch)
    recover()
    assert started == []  # never twice
    assert bot.texts().count("استلمتُ المهمة") == 1  # the reply the crash cut is sent once
    w = rows("watch")[0]
    assert w["status"] == "interrupted_notified" and bot.texts().count(f"توقفت المهمة {w['run_id']}") == 1
    restart()
    recover()
    assert bot.texts().count(f"توقفت المهمة {w['run_id']}") == 1


def test_no_task_starts_if_the_recovery_record_cannot_be_written(bot, monkeypatch):
    _c, _s, lk = _linked(bot)
    started = _no_launch(monkeypatch)

    async def down(*a, **k):
        raise tg_state.Unavailable("store down")
    real = tg_state.register_watch
    monkeypatch.setattr(tg_state, "register_watch", down)
    feed(32, "اكتب خطة")
    assert started == [] and upd_row(32)["status"] == "received"  # kept for a retry, not dropped
    monkeypatch.setattr(tg_state, "register_watch", real)
    started = _no_launch(monkeypatch)
    asyncio.run(telegram.process_update(tg_state.ukey(telegram._bot(), 32)))
    assert started == ["اكتب خطة"]


def test_a_run_whose_gate_is_refused_executes_nothing(monkeypatch):
    from tests.test_resume import CountingLLM
    cfg = type("C", (), {"provider": "free", "owner": False, "public": lambda s: {}})()
    monkeypatch.setattr(store, "enabled", lambda: False)
    llm = CountingLLM()
    saved = []
    monkeypatch.setattr(store, "save", lambda d: saved.append(d))

    async def go():
        async def refuse(run):
            return False
        run = await main.launch(main.RunRequest(goal="هدف"), "x", cfg, llm_factory=lambda c: llm, run_id="fixedid00001",
                                gate=refuse)
        t = main.TASKS.get(run.id)
        if t:
            await t
        await asyncio.sleep(0.05)
        return run
    run = asyncio.run(go())
    assert run.id == "fixedid00001" and "fixedid00001" not in main.RUNS and saved == [] and llm.agent_calls == []


# ------------------------------------------------------------------ answers (ask_owner)
def _ask(owner, qid="q1", rid="runQ", sensitive=None):
    asyncio.run(tg_state.open_ask(qid, rid, owner, 555, "ما اسم المورد؟", sensitive, 600))
    pend = {"kind": "secret", "name": sensitive, "ask": qid, "run": rid} if sensitive else {"kind": "ask", "qid": qid, "run": rid}
    asyncio.run(tg_state.set_pending(555, owner, pend, 600))


@pytest.mark.parametrize("point", ["answer.after_save", "answer.after_close"])
def test_crash_while_recording_an_answer_loses_nothing_and_starts_no_task(bot, monkeypatch, point):
    _c, _s, lk = _linked(bot)
    started = _no_launch(monkeypatch)
    _ask(lk["owner"])
    feed(40, "مورد الشرق للتمور", crash=point)
    a = asyncio.run(tg_state.get_ask("q1", lk["owner"]))
    assert a["status"] == "answered" and a["answer"] == "مورد الشرق للتمور"  # saved before anything else
    pend = rows("pending")[0]["status"]
    assert pend == ("open" if point == "answer.after_save" else "answered")  # never closed before the answer exists
    restart()
    started = _no_launch(monkeypatch)
    recover()
    assert rows("pending")[0]["status"] == "answered" and started == []
    a = asyncio.run(tg_state.get_ask("q1", lk["owner"]))
    assert a["answer"] == "مورد الشرق للتمور"
    assert json.loads(rows("ask")[0]["payload"])["by"] == tg_state.ukey(telegram._bot(), 40)  # idempotency key
    assert bot.texts().count("حفظتُ إجابتك") == 1 and "أُجيب عنه" not in bot.texts()
    restart()
    recover()
    assert bot.texts().count("حفظتُ إجابتك") == 1


def test_answer_reaches_an_agent_waiting_in_this_process_once(bot):
    _c, _s, lk = _linked(bot)
    run = FakeRun("runR", lk["owner"])
    main.RUNS["runR"] = run

    async def flow():
        t = asyncio.create_task(telegram.ask("runR", "كم عدد الفروع؟"))
        await _asked("runR")
        upd = {"update_id": 41, "message": _msg(41, "ثلاثة")}
        await tg_state.receive_update(telegram._bot(), 41, "message", upd)
        k = tg_state.ukey(telegram._bot(), 41)
        await asyncio.gather(telegram.process_update(k), telegram.process_update(k))  # two workers, one lease
        return await t
    assert asyncio.run(flow()) == "ثلاثة"
    assert [e["type"] for e in run.events] == ["owner_question", "owner_answered"]
    assert bot.texts().count("وصلت إجابتك") == 1


def test_crash_after_secret_vaulted_completes_the_answer_without_the_value_in_state(bot, monkeypatch):
    _c, _s, lk = _linked(bot)
    started = _no_launch(monkeypatch)
    _ask(lk["owner"], qid="qs", sensitive="SUPPLIER_PORTAL_KEY")
    value = "".join(["sup", "plier-", "Zq7", "-portal-", "4411"])  # built at run time (gitleaks reads the source)
    feed(42, value, crash="secret.after_vault")
    assert vault.read("SUPPLIER_PORTAL_KEY", "owner", "test") == value
    assert asyncio.run(tg_state.get_ask("qs", lk["owner"]))["status"] == "open"  # not answered yet
    assert rows("pending")[0]["status"] == "open"  # and the pointer still open: nothing lost
    restart()
    started = _no_launch(monkeypatch)
    recover()
    a = asyncio.run(tg_state.get_ask("qs", lk["owner"]))
    assert a["status"] == "answered" and a["vault_name"] == "SUPPLIER_PORTAL_KEY" and not a.get("answer")
    assert rows("pending")[0]["status"] == "answered" and started == []
    assert value.encode() not in db_bytes()  # the sealed copy of the update is erased once processed
    assert value not in bot.texts() and bot.texts().count("حُفظ SUPPLIER_PORTAL_KEY في الخزنة") == 1


# ------------------------------------------------------------------ intake answers (clarify)
def test_crash_between_clarify_answers_and_decision_keeps_every_answer_once(bot, monkeypatch):
    _c, _s, lk = _linked(bot)
    started = _no_launch(monkeypatch)
    qs = [{"key": "subject", "question": "ما المنتج؟"}, {"key": "budget", "question": "ما الميزانية؟"}]
    asyncio.run(tg_state.set_pending(555, lk["owner"], {"kind": "clarify", "run": "runC", "questions": qs,
                                                        "blocking": ["subject", "budget"]}, 600, answers={}))
    feed(50, "قهوة مختصة", crash="clarify.after_save")
    restart()
    recover()
    p = asyncio.run(tg_state.get_pending(555, lk["owner"]))
    assert p["answers"] == {"subject": "قهوة مختصة"} and bot.texts().count("ما الميزانية؟") == 1
    feed(51, "خمسون ألف ريال", crash="clarify.after_decision")
    assert rows("clarify")[0]["status"] == "decided" and rows("pending")[0]["status"] == "open"
    restart()
    recover()
    d = tg_state.unseal(rows("clarify")[0]["sealed"], "clarify:runC")
    assert d["answers"] == {"subject": "قهوة مختصة", "budget": "خمسون ألف ريال"}
    assert rows("pending")[0]["status"] == "answered" and started == []
    assert bot.texts().count("حفظتُ إجاباتك") == 1


# ------------------------------------------------------------------ plan approval
def test_crash_between_saving_a_plan_decision_and_applying_it(bot):
    _c, _s, lk = _linked(bot)
    plan = _tasks("جمع الأسعار", "كتابة التقرير")
    run = FakeRun("runP", lk["owner"], awaiting="plan", tasks=plan)
    main.RUNS["runP"] = run
    asyncio.run(telegram._report(run, lk, {"type": "plan_awaiting_approval"}, True))
    feed(60, data="pa:runP", crash="plan.after_decide")
    assert rows("plan")[0]["status"] == "decided" and not run._decision.is_set()
    restart()  # the run died with the process; the decision is on disk
    recover()
    assert rows("plan")[0]["status"] == "decided"  # still the truth, not "applied"
    assert bot.texts().count("حفظتُ قرارك") == 1
    resumed = FakeRun("runP2", lk["owner"], resumed_from="runP", awaiting="plan", tasks=plan)
    main.RUNS["runP2"] = resumed
    asyncio.run(telegram._report(resumed, lk, {"type": "plan_awaiting_approval"}, True))
    assert resumed._decision.is_set() and resumed.plan_decision["action"] == "approve"
    # crash between applying it and the run saving it: the run reports persisted=False -> stays decided
    asyncio.run(telegram._report(resumed, lk, {"type": "plan_decision", "action": "approve", "persisted": False}, True))
    assert {r["key"]: r["status"] for r in rows("plan")}["plan:runP"] == "decided"
    restart()
    again = FakeRun("runP3", lk["owner"], resumed_from="runP", awaiting="plan", tasks=plan)
    main.RUNS["runP3"] = again
    asyncio.run(telegram._report(again, lk, {"type": "plan_awaiting_approval"}, True))
    assert again._decision.is_set() and again.plan_decision["restored_from"] == "runP"
    asyncio.run(telegram._report(again, lk, {"type": "plan_decision", "action": "approve", "persisted": True}, True))
    st = {r["key"]: r["status"] for r in rows("plan")}
    assert st["plan:runP"] == "applied"


def test_a_saved_rejection_is_never_turned_into_execution_by_a_resume(monkeypatch):
    from tests.test_resume import _prior
    cfg = type("C", (), {"provider": "free", "owner": False, "public": lambda s: {}})()
    monkeypatch.setattr(store, "enabled", lambda: False)

    async def go(prior):
        from tests.test_resume import CountingLLM
        store._CLAIMS.clear()  # each scenario continues the same stopped run anew (one claim per world)
        run = await main.launch(main.RunRequest(goal="هدف"), "x", cfg, prior=prior, llm_factory=lambda c: CountingLLM())
        main.TASKS[run.id].cancel()
        return run
    for d in ({"action": "reject"}, {"action": "timeout"}, None):
        assert asyncio.run(go({**_prior("x"), "approve_plan": True, "plan_decision": d})).approve_plan  # asked again
    assert not asyncio.run(go({**_prior("x"), "approve_plan": True, "plan_decision": {"action": "approve"}})).approve_plan


def test_waiting_plan_executes_nothing_across_a_crash_until_the_owner_decides():
    from tests.test_resume import CountingLLM, _prior
    from app.orchestrator import Orchestrator, Run
    prior = {**_prior("x"), "approve_plan": True, "plan_decision": None}

    async def wait_plan(run, llm):
        t = asyncio.create_task(Orchestrator(run, llm, prior=prior).execute())
        for _ in range(200):
            await asyncio.sleep(0.01)
            if run.awaiting == "plan":
                break
        return t

    async def go():
        llm = CountingLLM()
        run = Run(goal="هدف", llm_public={}, approve_plan=True)
        t = await wait_plan(run, llm)
        assert run.awaiting == "plan" and llm.agent_calls == []
        t.cancel()  # the process dies while the plan waits
        await asyncio.gather(t, return_exceptions=True)
        assert llm.agent_calls == []
        llm2 = CountingLLM()
        run2 = Run(goal="هدف", llm_public={}, approve_plan=True)
        t2 = await wait_plan(run2, llm2)
        await asyncio.sleep(0.2)
        assert run2.awaiting == "plan" and llm2.agent_calls == []  # still waiting, nothing ran
        run2.plan_decision = {"action": "reject", "dropped": [], "note": None, "at": time.time()}
        run2._decision.set()
        await t2
        return llm2
    assert asyncio.run(go()).agent_calls == []  # rejected: nothing of the plan ran


# ------------------------------------------------------------------ result delivery and the outbox
def _finished(lk, rid="runD"):
    data = {"id": rid, "owner": lk["owner"], "status": "done", "result": "الخلاصة: جاهز.", "files": [],
            "heartbeat_at": time.time()}
    return data, telegram._Stored(data, "done")


def test_crash_after_run_finished_before_result_queued_delivers_once(bot, monkeypatch):
    _c, _s, lk = _linked(bot)
    data, run = _finished(lk)

    async def load(rid):
        return data if rid == "runD" else None
    monkeypatch.setattr(store, "enabled", lambda: True)
    monkeypatch.setattr(store, "load", load)
    monkeypatch.setattr(store, "load_checked", load)
    monkeypatch.setattr(tg_state, "backend", _sqlite_only)
    asyncio.run(tg_state.watch("runD", lk["owner"], 555, True))
    tg_state.ARMED.add("deliver.after_enqueue")
    with pytest.raises(tg_state.Crash):
        asyncio.run(telegram._deliver(run, 555))
    assert "انتهت المهمة runD" not in bot.texts()  # queued, not sent
    assert {r["status"] for r in out(prefix="res:runD:")} == {"pending"} and rows("watch")[0]["status"] == "running"
    restart()
    recover()
    assert bot.texts().count("انتهت المهمة runD") == 1 and len(bot.sent("sendDocument")) == 1
    assert rows("watch")[0]["status"] == "delivered" and {r["status"] for r in out(prefix="res:runD:")} == {"sent"}
    restart()
    recover()
    assert bot.texts().count("انتهت المهمة runD") == 1 and len(bot.sent("sendDocument")) == 1


def test_crash_before_send_sends_once_after_restart(bot):
    _c, _s, lk = _linked(bot)
    asyncio.run(tg_state.enqueue("m-before", lk["owner"], 555, None, "sendMessage", {"text": "رسالة أ"}))
    tg_state.ARMED.add("outbox.before_send")
    with pytest.raises(tg_state.Crash):
        asyncio.run(telegram._send_out(tg_state.okey("m-before")))
    assert "رسالة أ" not in bot.texts() and out("m-before")["status"] == "sending"
    restart()
    assert recover()["orphans"] == 1
    assert bot.texts().count("رسالة أ") == 1 and out("m-before")["status"] == "sent"


def test_crash_after_telegram_accepted_before_sent_was_saved_is_the_documented_duplicate(bot):
    """The one window Telegram's API cannot close (no idempotency key): sent, then the process died before saving
    "sent". It is sent again once, and never recorded as sent without Telegram's ok."""
    _c, _s, lk = _linked(bot)
    asyncio.run(tg_state.enqueue("m-after", lk["owner"], 555, None, "sendMessage", {"text": "رسالة ب"}))
    tg_state.ARMED.add("outbox.after_send")
    with pytest.raises(tg_state.Crash):
        asyncio.run(telegram._send_out(tg_state.okey("m-after")))
    assert bot.texts().count("رسالة ب") == 1 and out("m-after")["status"] == "sending"  # not "sent"
    restart()
    recover()
    assert bot.texts().count("رسالة ب") == 2 and out("m-after")["status"] == "sent"
    restart()
    recover()
    assert bot.texts().count("رسالة ب") == 2  # bounded: once per such crash


def test_telegram_failures_are_retried_with_backoff_and_sent_only_on_ok(bot, monkeypatch):
    _c, _s, lk = _linked(bot)
    fails = {"n": 2}
    real = bot.handler

    def flaky(request):
        if request.url.path.endswith("/sendMessage") and fails["n"] > 0:
            fails["n"] -= 1
            if fails["n"] == 1:
                raise httpx.ConnectError("telegram down")
            return httpx.Response(429, json={"ok": False, "description": "Too Many Requests"})
        return real(request)
    monkeypatch.setattr(telegram, "TRANSPORT", httpx.MockTransport(flaky))
    clock = {"t": time.time()}
    monkeypatch.setattr(tg_state, "now", lambda: clock["t"])
    asyncio.run(tg_state.enqueue("m-retry", lk["owner"], 555, None, "sendMessage", {"text": "رسالة ج"}))
    asyncio.run(telegram._send_out(tg_state.okey("m-retry")))
    r = out("m-retry")
    assert r["status"] == "pending" and r["attempts"] == 1 and "telegram" not in bot.texts()
    assert asyncio.run(telegram.flush_outbox()) == 0  # not due yet (backoff)
    clock["t"] += 3
    asyncio.run(telegram.flush_outbox())
    assert out("m-retry")["status"] == "pending" and out("m-retry")["attempts"] == 2
    clock["t"] += 5
    assert asyncio.run(telegram.flush_outbox()) == 1
    r = out("m-retry")
    p = json.loads(r["payload"])
    assert r["status"] == "sent" and r["attempts"] == 3 and p["message_id"] == 99 and r["sealed"] is None
    assert bot.texts().count("رسالة ج") == 1


def test_a_message_telegram_never_accepts_ends_dead_not_sent(bot, monkeypatch):
    _c, _s, lk = _linked(bot)
    monkeypatch.setattr(telegram, "TRANSPORT", httpx.MockTransport(
        lambda r: httpx.Response(400, json={"ok": False, "description": "Bad Request: chat not found"})))
    clock = {"t": time.time()}
    monkeypatch.setattr(tg_state, "now", lambda: clock["t"])
    asyncio.run(tg_state.enqueue("m-dead", lk["owner"], 555, None, "sendMessage", {"text": "x"}))
    for _ in range(tg_state.OUT_MAX_ATTEMPTS + 2):
        asyncio.run(telegram.flush_outbox())
        clock["t"] += 400
    r = out("m-dead")
    assert r["status"] == "dead" and r["attempts"] == tg_state.OUT_MAX_ATTEMPTS
    assert asyncio.run(tg_state.outbox_counts())["dead"] == 1


# ------------------------------------------------------------------ SQLite -> Postgres cutover (fails closed)
def test_cutover_failure_refuses_both_stores_and_keeps_the_sqlite_file(bot, monkeypatch):
    import os
    owner = "e" * 64
    asyncio.run(tg_state.open_ask("qx", "runX", owner, 555, "سؤال", None, 600))  # SQLite (no database configured)
    path = tg_state.sqlite_path()
    assert os.path.exists(path)
    table = {}

    def pgrst(request):
        if request.method == "POST" and request.content.startswith(b"["):
            return httpx.Response(500, json={"message": "insert failed"})
        if request.method == "GET":
            return httpx.Response(200, json=list(table.values()))
        return httpx.Response(201)
    monkeypatch.setattr(store, "URL", "https://db.example")
    monkeypatch.setattr(store, "KEY", "k")
    monkeypatch.setattr(tg_state, "TRANSPORT", httpx.MockTransport(pgrst))
    tg_state.reset()
    with pytest.raises(tg_state.Unavailable):
        asyncio.run(tg_state.get_ask("qx", owner))  # not "no such question" from an empty Postgres
    assert os.path.exists(path) and tg_state.health()["backend"] != "postgres"


def test_a_time_written_as_now_is_due_now_even_when_microsecond_rounding_moves_it_later(bot, monkeypatch):
    t = next(x for x in (1796100000.0 + i * 1.3e-7 for i in range(1, 200))
             if tg_state.epoch(tg_state.iso(x)) > x)  # this float is stored rounded UP
    assert tg_state.due(tg_state.iso(t), t)
    _c, _s, lk = _linked(bot)
    monkeypatch.setattr(tg_state, "now", lambda: t)  # the clock does not move between enqueue and send
    asyncio.run(tg_state.enqueue("m-round", lk["owner"], 555, None, "sendMessage", {"text": "رسالة د"}))
    asyncio.run(telegram._send_out(tg_state.okey("m-round")))
    assert out("m-round")["status"] == "sent" and bot.texts().count("رسالة د") == 1


# ------------------------------------------------------------------ a live process's leases are never taken over
def test_recovery_in_another_process_does_not_take_a_live_inbox_lease(bot):
    _c, _s, _lk = _linked(bot)
    asyncio.run(tg_state.receive_update(telegram._bot(), 80, "message", {"update_id": 80, "message": _msg(80, "/status")}))
    key = tg_state.ukey(telegram._bot(), 80)
    assert asyncio.run(tg_state.lease_update(key, "proc-live"))  # a live process holds it (lease not expired)
    restart(expire=False)  # a second instance starts: different id, the first one still alive
    asyncio.run(telegram.recover())
    asyncio.run(telegram.tick())
    u = asyncio.run(tg_state.get_update(key))
    assert u["status"] == "processing" and u["payload"]["holder"] == "proc-live" and u["attempts"] == 1
    expire_leases()  # the live one stops renewing (it died): only now is it taken over
    asyncio.run(telegram.tick())
    u = asyncio.run(tg_state.get_update(key))
    assert u["status"] == "done" and u["attempts"] == 2


def test_recovery_in_another_process_does_not_requeue_or_send_a_live_outbox_lease(bot):
    _c, _s, lk = _linked(bot)
    assert asyncio.run(tg_state.enqueue("live-out", lk["owner"], lk["chat_id"], None, "sendMessage",
                                        {"text": "رسالة قيد الإرسال", "buttons": None}))
    assert asyncio.run(tg_state.lease_out("out:live-out", "proc-live"))
    restart(expire=False)
    r = asyncio.run(telegram.recover())
    asyncio.run(telegram.tick())
    row = asyncio.run(tg_state._get("out:live-out"))
    assert r["orphans"] == 0 and row["status"] == "sending" and row["payload"]["holder"] == "proc-live"
    assert "رسالة قيد الإرسال" not in bot.texts()
    expire_leases()
    asyncio.run(telegram.tick())
    assert asyncio.run(tg_state._get("out:live-out"))["status"] == "sent"
    assert bot.texts().count("رسالة قيد الإرسال") == 1


def test_recovery_in_another_process_does_not_relaunch_or_report_a_live_claimed_run(bot, monkeypatch):
    _c, _s, lk = _linked(bot)
    _no_launch(monkeypatch)
    feed(81, "اكتب خطة تسويق", crash="launch.after_claim")  # claimed; its lease is still fresh
    restart(expire=False)
    r = asyncio.run(telegram.recover())
    w, p = _watch_row()
    assert r["relaunched"] == 0 and r["interrupted"] == 0 and w["status"] == "running" and not p.get("relaunches")
    assert "توقفت المهمة" not in bot.texts() and "بالمعرّف نفسه" not in bot.texts()
    expire_leases()
    assert asyncio.run(telegram.recover())["relaunched"] == 1


def test_a_live_holder_renews_its_inbox_lease_beyond_its_length(bot, monkeypatch):
    _c, _s, _lk = _linked(bot)
    monkeypatch.setattr(tg_state, "LEASE", 1.0)  # renewed every 0.25 s: tolerant of a busy CI runner
    asyncio.run(tg_state.receive_update(telegram._bot(), 82, "message", {"update_id": 82, "message": _msg(82, "/status")}))
    key = tg_state.ukey(telegram._bot(), 82)

    async def slow(k, body):
        await asyncio.sleep(3.5)  # more than three lease lengths
        return "done", None
    monkeypatch.setattr(telegram, "_handle", slow)

    async def go():
        t = asyncio.create_task(telegram.process_update(key))
        taken = []
        for _ in range(10):
            await asyncio.sleep(0.3)
            taken.append(await tg_state.lease_update(key, "proc-other"))
        return await t, taken
    res, taken = asyncio.run(go())
    assert res == "done" and taken == [None] * 10
    assert asyncio.run(tg_state.get_update(key))["attempts"] == 1


def test_a_live_sender_renews_its_outbox_lease_during_a_slow_send(bot, monkeypatch):
    _c, _s, lk = _linked(bot)
    monkeypatch.setattr(tg_state, "LEASE", 1.0)  # renewed every 0.25 s: tolerant of a busy CI runner
    asyncio.run(tg_state.enqueue("slow-out", lk["owner"], lk["chat_id"], None, "sendMessage",
                                 {"text": "رسالة بطيئة", "buttons": None}))
    real = telegram.call

    async def slow_call(method, payload=None, files=None):
        if method == "sendMessage" and "بطيئة" in (payload or {}).get("text", ""):
            await asyncio.sleep(3.5)  # more than three leases
        return await real(method, payload, files)
    monkeypatch.setattr(telegram, "call", slow_call)

    async def go():
        t = asyncio.create_task(telegram._send_out("out:slow-out"))
        taken = []
        for _ in range(10):
            await asyncio.sleep(0.3)
            taken.append(await tg_state.lease_out("out:slow-out", "proc-other"))
        orphans = await tg_state.requeue_orphans("proc-other")
        return await t, taken, orphans
    r, taken, orphans = asyncio.run(go())
    assert r["ok"] and taken == [None] * 10 and orphans == 0
    assert bot.texts().count("رسالة بطيئة") == 1


def test_a_renewal_between_read_and_takeover_makes_the_takeover_match_nothing(bot):
    _c, _s, _lk = _linked(bot)
    asyncio.run(tg_state.receive_update(telegram._bot(), 83, "message", {"update_id": 83}))
    key = tg_state.ukey(telegram._bot(), 83)
    asyncio.run(tg_state.lease_update(key, "proc-a"))
    expire_leases()
    stale = asyncio.run(tg_state.get_update(key))  # the taker read an expired lease ...
    assert asyncio.run(tg_state.renew_update(key, "proc-a"))  # ... the holder renews (version unchanged) ...
    b = asyncio.run(tg_state.backend())
    assert asyncio.run(b.update(tg_state._expired(stale), {"status": "processing"})) == []  # ... the takeover fails


def test_after_a_takeover_the_first_claimer_cannot_mark_executing(bot):
    _c, _s, _lk = _linked(bot)
    asyncio.run(tg_state.register_watch("run-x", "o", 555, True, intent={"kind": "task", "goal": "g"}))
    assert asyncio.run(tg_state.start_watch("run-x", "proc-a"))
    assert asyncio.run(tg_state.claim_relaunch(asyncio.run(tg_state.get_watch("run-x")), "proc-b")) is None  # alive
    expire_leases()
    assert asyncio.run(tg_state.claim_relaunch(asyncio.run(tg_state.get_watch("run-x")), "proc-b")) == 1
    assert asyncio.run(tg_state.mark_executing("run-x", "proc-a", True)) is False  # the slow first one stops
    assert asyncio.run(tg_state.mark_executing("run-x", "proc-b", True)) is True
    assert asyncio.run(tg_state.mark_executing("run-x", "proc-b", True)) is False  # once
