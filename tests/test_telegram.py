"""Telegram owner channel against a mock Bot API: setup, webhook secret, one-owner pairing, tasks from the phone,
secrets via the bot (stored, message deleted, never echoed), agent questions (ask_owner), plan buttons, requests."""
import asyncio
import time
import hashlib
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app import admin, agents, approvals, main, telegram, vault
from app.main import app

CODE = "test-admin-code-0123456789"
H = {"x-admin-code": CODE}
TOKEN = "123456789:AAH" + "x" * 32
OWNER_KEY = "owner-browser-key-0123456789abcdef"


async def _asked(run_id, timeout=10.0):
    """Wait until telegram.ask() has stored a new question and told the run (owner_question is emitted after open_ask).
    Call it right after create_task(telegram.ask(...)), before any other await: the task has not run yet, so the count
    taken here is the count before this question. A fixed 50 ms sleep was not always enough on a loaded CI runner
    (main dcccbc8b): the task was cancelled before the question existed, and an answer to no open question is correctly
    not stored, so the test failed with no product bug."""
    def n():
        return sum(e["type"] == "owner_question" for e in main.RUNS[run_id].events)
    before, deadline = n(), time.monotonic() + timeout
    while n() <= before:
        assert time.monotonic() < deadline, f"{run_id}: the question was not stored within {timeout} s"
        await asyncio.sleep(0.01)


class FakeBot:
    def __init__(self):
        self.calls = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        assert request.url.path.startswith("/bot" + TOKEN)
        ct = request.headers.get("content-type", "")
        body = json.loads(request.content) if ct.startswith("application/json") else {"_multipart": True}
        self.calls.append((method, body))
        if method == "getMe":
            return httpx.Response(200, json={"ok": True, "result": {"id": 1, "username": "agos_owner_bot"}})
        if method == "getWebhookInfo":
            return httpx.Response(200, json={"ok": True, "result": {"url": "https://agos.example/api/telegram/webhook",
                                                                   "pending_update_count": 0}})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 99}})

    def sent(self, method="sendMessage"):
        return [b for m, b in self.calls if m == method]

    def texts(self):
        return " ".join(b.get("text", "") for b in self.sent())


@pytest.fixture
def bot(tmp_path, monkeypatch):
    monkeypatch.setenv("AGOS_VAULT_PATH", str(tmp_path / "v" / "vault.json"))
    monkeypatch.setenv("AGOS_BYOK_KEK", "k" * 48)
    monkeypatch.setenv("AGOS_ADMIN_CODE", CODE)
    monkeypatch.setenv("AGOS_PUBLIC_URL", "https://agos.example")
    monkeypatch.setenv("AGOS_APPROVALS_PATH", str(tmp_path / "a" / "approvals.json"))
    admin._FAILS.clear()
    fb = FakeBot()
    monkeypatch.setattr(telegram, "TRANSPORT", httpx.MockTransport(fb.handler))
    telegram._WAITERS.clear()
    telegram._WATCH.clear()
    return fb


def _setup(c, fb):
    r = c.put("/api/admin/telegram/token", json={"token": TOKEN}, headers=H)
    assert r.status_code == 200, r.text
    return vault.read("TELEGRAM_WEBHOOK_SECRET", "owner", "test")


def _update(c, secret, n, text, user=555, chat=555, chat_type="private"):
    return c.post("/api/telegram/webhook", headers={"X-Telegram-Bot-Api-Secret-Token": secret},
                  json={"update_id": n, "message": {"message_id": 1000 + n, "text": text, "from": {"id": user, "username": "own"},
                                                    "chat": {"id": chat, "type": chat_type}}})


def _pair(c, secret, n=1):
    r = c.post("/api/admin/telegram/pair", json={}, headers={**H, "x-client-key": OWNER_KEY})
    assert r.status_code == 200
    assert r.json()["link"] == "https://t.me/agos_owner_bot?start=" + r.json()["code"]
    assert _update(c, secret, n, "/start " + r.json()["code"]).status_code == 200
    return r.json()["code"]


def test_token_is_checked_stored_encrypted_and_never_returned(bot, tmp_path):
    c = TestClient(app)
    r = c.put("/api/admin/telegram/token", json={"token": TOKEN}, headers=H)
    assert r.status_code == 200 and TOKEN not in r.text and r.json()["bot"] == "agos_owner_bot"
    assert TOKEN not in (tmp_path / "v" / "vault.json").read_text()
    wh = bot.sent("setWebhook")[0]
    assert wh["url"] == "https://agos.example/api/telegram/webhook" and wh["secret_token"] == vault.read("TELEGRAM_WEBHOOK_SECRET", "owner", "test")
    assert c.put("/api/admin/telegram/token", json={"token": "not a token at all......"}, headers=H).status_code == 400
    assert c.put("/api/admin/telegram/token", json={"token": TOKEN}).status_code == 401
    st = c.get("/api/admin/telegram", headers=H).json()
    assert st["configured"] and st["bot"]["username"] == "agos_owner_bot" and st["webhook"]["set"] and st["linked"] is None
    assert TOKEN not in json.dumps(st)


def test_webhook_needs_the_secret(bot):
    c = TestClient(app)
    assert _update(c, "x", 1, "hi").status_code == 503  # not configured yet
    secret = _setup(c, bot)
    assert _update(c, "wrong", 2, "hi").status_code == 403
    assert c.post("/api/telegram/webhook", json={"update_id": 3}).status_code == 403


def test_only_the_paired_owner_is_served(bot):
    c = TestClient(app)
    secret = _setup(c, bot)
    _update(c, secret, 1, "/start BADCODE1", user=777, chat=777)
    assert telegram.link() is None and "خاص بمالكه" in bot.texts()
    _pair(c, secret, 2)
    lk = telegram.link()
    assert lk["chat_id"] == 555 and lk["owner"] == hashlib.sha256(OWNER_KEY.encode()).hexdigest()
    assert "تم الربط" in bot.texts()
    n_before = len(bot.sent())
    _update(c, secret, 3, "نفذ مهمة", user=777, chat=777)  # a stranger: nothing runs
    _update(c, secret, 4, "/start " + "ABCD1234", user=777, chat=777)
    assert telegram.link()["chat_id"] == 555
    assert all(b["chat_id"] != 777 or "خاص بمالكه" in b["text"] for b in bot.sent()[n_before:])
    _update(c, secret, 5, "group", chat=-100, chat_type="group")  # groups are ignored even from the owner
    assert telegram.STATS["rejected"] >= 1


def test_messages_go_only_to_the_owners_channel(bot, monkeypatch):
    """F3: Telegram is the owner's own channel. A send to any chat other than the linked owner chat, the configured
    owner id, or the private chat whose inbound message is being answered is refused: nothing is stored or sent."""
    from app import tg_state
    c = TestClient(app)
    secret = _setup(c, bot)
    _pair(c, secret, 1)
    n = len(bot.sent())
    stored = []
    real = tg_state.enqueue

    async def enqueue(*a, **kw):
        stored.append(a[2])
        return await real(*a, **kw)
    monkeypatch.setattr(tg_state, "enqueue", enqueue)
    monkeypatch.delenv("AGOS_OWNER_TELEGRAM_ID", raising=False)
    r = asyncio.run(telegram.send(4242, "to a third party", idem="f3:third"))
    assert r == {"ok": False, "description": "recipient_not_owner"} and stored == [] and len(bot.sent()) == n
    assert telegram.STATS["refused_recipient"] >= 1
    assert asyncio.run(telegram.notify_owner("to the owner", idem="f3:owner")) is True
    assert stored == [555] and bot.sent()[-1]["chat_id"] == 555
    tok = telegram.INBOUND_CHAT.set(4242)  # a reply to the chat being answered (the "private bot" notice)
    try:
        assert asyncio.run(telegram.send(4242, "reply", idem="f3:reply")).get("ok") is True
    finally:
        telegram.INBOUND_CHAT.reset(tok)
    assert telegram.INBOUND_CHAT.get() is None
    # a row stored for another chat by any other path is cancelled at the outbox, never sent
    monkeypatch.setattr(tg_state, "enqueue", real)
    m, refused = len(bot.sent()), telegram.STATS["refused_recipient"]
    asyncio.run(tg_state.enqueue("f3:row", telegram.link()["owner"], 4243, None, "sendMessage", {"text": "x"}))
    asyncio.run(telegram.flush_outbox())
    assert all(b.get("chat_id") != 4243 for b in bot.sent()[m:]) and telegram.STATS["refused_recipient"] == refused + 1


def test_owner_message_starts_a_run_with_free_router(bot, monkeypatch):
    c = TestClient(app)
    secret = _setup(c, bot)
    _pair(c, secret)
    seen = {}

    class R:
        id = "run123"

    async def fake_launch(req, owner, cfg, ident=None, prior=None, prev=None, source="web", run_id=None, gate=None,
                          on_start=None):
        seen.update(goal=req.goal, owner=owner, cfg=cfg, source=source, run_id=run_id)
        r = R()
        r.id = run_id or r.id
        if gate:
            await gate(r)
        if on_start:
            await on_start(r, False)
        return r

    monkeypatch.setattr(main, "launch", fake_launch)
    _update(c, secret, 10, "حلل سوق القهوة في جدة")
    assert seen["goal"] == "حلل سوق القهوة في جدة" and seen["source"] == "telegram"
    assert seen["owner"] == hashlib.sha256(OWNER_KEY.encode()).hexdigest()
    from app import providers
    assert isinstance(seen["cfg"], providers.RouterConfig)
    assert seen["run_id"] and seen["run_id"] in bot.texts()  # the run id is derived from the update
    n = len(bot.sent())
    _update(c, secret, 10, "حلل سوق القهوة في جدة")  # the same update again: ignored
    assert len(bot.sent()) == n


def test_secret_via_bot_is_vaulted_deleted_and_never_echoed(bot):
    c = TestClient(app)
    secret = _setup(c, bot)
    _pair(c, secret)
    _update(c, secret, 20, "/secret GROQ_API_KEY")
    _update(c, secret, 21, "gsk_SUPER_SECRET_VALUE_42")
    assert vault.read("GROQ_API_KEY", "owner", "test") == "gsk_SUPER_SECRET_VALUE_42"
    assert bot.sent("deleteMessage")[-1] == {"chat_id": 555, "message_id": 1021}
    assert "gsk_SUPER" not in json.dumps(bot.calls, ensure_ascii=False)  # never sent back to the chat
    assert vault.fingerprint("gsk_SUPER_SECRET_VALUE_42") in bot.texts()
    _update(c, secret, 22, "/secret TELEGRAM_BOT_TOKEN")  # the bot's own secrets cannot be replaced from the chat
    assert "/secret GROQ_API_KEY" in bot.texts() and vault.read("TELEGRAM_BOT_TOKEN", "owner", "test") == TOKEN


def test_ask_owner_round_trip_and_timeout(bot, monkeypatch):
    c = TestClient(app)
    secret = _setup(c, bot)
    _pair(c, secret)
    owner = telegram.link()["owner"]

    class FakeRun:
        id, owner_, events = "runQ", None, []

        def __init__(self):
            self.owner, self.events = owner, []

        async def emit(self, t, d):
            self.events.append({"type": t, **d})

    run = FakeRun()
    monkeypatch.setitem(main.RUNS, "runQ", run)

    async def flow():
        task = asyncio.create_task(telegram.ask("runQ", "ما اسم المورد الذي تتعامل معه؟"))
        await _asked("runQ")
        await telegram._on_message({"message_id": 5, "text": "مورد الشرق", "from": {"id": 555}, "chat": {"id": 555, "type": "private"}})
        return await task

    assert asyncio.run(flow()) == "مورد الشرق"
    assert [e["type"] for e in run.events] == ["owner_question", "owner_answered"]
    monkeypatch.setattr(telegram, "ASK_TIMEOUT", 0.05)
    out = asyncio.run(telegram.ask("runQ", "سؤال لن يُجاب عنه أبدًا"))
    assert "افتراض موسوم" in out and run.events[-1]["type"] == "owner_answer_timeout"

    async def sensitive():
        monkeypatch.setattr(telegram, "ASK_TIMEOUT", 5)
        task = asyncio.create_task(telegram.ask("runQ", "أرسل رمز التحقق", "PORTAL_OTP"))
        await _asked("runQ")
        await telegram._on_message({"message_id": 6, "text": "834211", "from": {"id": 555}, "chat": {"id": 555, "type": "private"}})
        return await task

    out = asyncio.run(sensitive())
    assert "834211" not in out and "PORTAL_OTP" in out and vault.read("PORTAL_OTP", "owner", "test") == "834211"
    asyncio.run(telegram.ask("runQ", "سؤال ثالث"))  # third question allowed (after timeout)
    assert "حد الأسئلة" in asyncio.run(telegram.ask("runQ", "سؤال رابع"))


def test_ask_owner_offered_only_when_linked(bot):
    role = agents.ROLES["researcher"]
    assert "ask_owner" not in agents.role_tools(role, False)
    c = TestClient(app)
    _pair(c, _setup(c, bot))
    assert "ask_owner" in agents.role_tools(role, False)


def test_plan_buttons_decide_the_waiting_plan(bot, monkeypatch):
    c = TestClient(app)
    secret = _setup(c, bot)
    _pair(c, secret)

    class FakeRun:
        id, awaiting = "runP", "plan"

        def __init__(self):
            self.owner, self._decision, self.plan_decision = telegram.link()["owner"], asyncio.Event(), None

    run = FakeRun()
    monkeypatch.setitem(main.RUNS, "runP", run)
    c.post("/api/telegram/webhook", headers={"X-Telegram-Bot-Api-Secret-Token": secret},
           json={"update_id": 40, "callback_query": {"id": "cb1", "data": "pa:runP", "from": {"id": 555},
                                                     "message": {"chat": {"id": 555, "type": "private"}}}})
    assert run.plan_decision["action"] == "approve" and run._decision.is_set()
    assert bot.sent("answerCallbackQuery")


def test_new_request_notifies_owner_with_buttons_and_reject_works(bot):
    c = TestClient(app)
    secret = _setup(c, bot)
    _pair(c, secret)

    async def file_it():
        r = approvals.create("mail.send", "عرض سعر", {"to": "a@example.org", "subject": "عرض", "body": "مرحبًا"})
        # wait for the notification itself rather than a fixed delay (slow CI runners)
        for _ in range(200):
            if any("reply_markup" in m and r["id"] in json.dumps(m["reply_markup"]) for m in bot.sent()):
                break
            await asyncio.sleep(0.025)
        return r

    r = asyncio.run(file_it())
    msg = [m for m in bot.sent() if "reply_markup" in m][-1]
    assert r["id"] in json.dumps(msg["reply_markup"]) and "عرض سعر" in msg["text"]
    c.post("/api/telegram/webhook", headers={"X-Telegram-Bot-Api-Secret-Token": secret},
           json={"update_id": 50, "callback_query": {"id": "cb2", "data": "rr:" + r["id"], "from": {"id": 555},
                                                     "message": {"chat": {"id": 555, "type": "private"}}}})
    assert approvals.listing("rejected")[0]["id"] == r["id"]


def test_finished_run_sends_answer_and_report_file(bot):
    c = TestClient(app)
    _pair(c, _setup(c, bot))

    class FakeRun:
        id, status, result, files, deliverable, source = "runF", "done", "الخلاصة: السوق واعد.", [], "# تقرير\nنص", "telegram"

        def full(self):
            return {"id": self.id}

    asyncio.run(telegram._report(FakeRun(), {"chat_id": 555, "owner": "o"}, {"type": "run_finished"}, True))
    assert "الخلاصة" in bot.texts() and ("sendDocument", {"_multipart": True}) in bot.calls


def test_disconnect_forgets_everything(bot):
    c = TestClient(app)
    _pair(c, _setup(c, bot))
    assert c.post("/api/admin/telegram/disconnect", headers=H).status_code == 200
    assert vault.read("TELEGRAM_BOT_TOKEN", "owner", "test") is None and telegram.link() is None and not telegram.enabled()
    assert bot.sent("deleteWebhook")


def test_access_code_guessing_is_locked_out(monkeypatch):
    monkeypatch.setenv("APP_ACCESS_CODE", "right-code-0123456789")
    main._CODE_FAILS.clear()
    c = TestClient(app)
    h = {"x-client-key": OWNER_KEY, "cf-connecting-ip": "203.0.113.9"}
    for _ in range(5):
        r = c.post("/api/runs", json={"goal": "اختبار", "provider": "auto", "access_code": "wrong"}, headers=h)
        assert r.status_code == 400
    r = c.post("/api/runs", json={"goal": "اختبار", "provider": "auto", "access_code": "right-code-0123456789"}, headers=h)
    assert r.status_code == 429  # even the right code waits out the window
    main._CODE_FAILS.clear()
