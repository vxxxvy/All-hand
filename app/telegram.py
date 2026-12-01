"""Telegram: the owner's two-way channel to AGOS (a bot the owner creates with BotFather and owns).

What it does
- The owner sends a task from the phone; AGOS starts a run (same launcher as the web, same owner, same history),
  reports progress, asks the intake questions and the agents' questions (ask_owner), shows plans and AGOS Requests with
  approve / reject buttons, and sends the final answer and the report file.
- The owner can hand over a secret (password, API key, OTP) with /secret NAME: the next message is stored in the vault,
  the message is deleted from the chat, and only the name and a fingerprint are ever shown or logged.

Security
- Bot token, webhook secret and the owner link live in the vault (encrypted), never in a log, event or response.
- Telegram calls the webhook with X-Telegram-Bot-Api-Secret-Token; anything else gets 403 (constant-time compare).
- Exactly one owner: linked by a one-time pairing code (10 minutes, stored hashed) that only the admin can create from
  the settings page. Messages from anyone else are not processed. Only private chats are accepted.
- Message texts are never written to logs. httpx request logging is silenced for this module (the URL holds the token).
- Telegram is the owner's channel, not a public one: there is no paid messaging and no outbound message to anyone else.

State (app/tg_state.py)
- Everything the chat waits for (pairing code, seen updates, the pending conversation, agents' questions, plan and
  intake decisions, result deliveries) is a durable row, written before the bot acknowledges it, read back after a
  restart. Process memory holds only wake-up handles (_WAITERS) and watcher tasks (_WATCH), both rebuilt or not needed
  after a restart; neither is a source of truth.
- If the store cannot be reached the webhook answers 503 (Telegram delivers the update again later) and no message is
  turned into a task while its conversation state is unknown.
"""
from __future__ import annotations

import asyncio
import contextvars
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time

import httpx
from fastapi import APIRouter, BackgroundTasks, Header, HTTPException, Request
from pydantic import BaseModel, Field

from . import tg_state, vault

logging.getLogger("httpx").setLevel(logging.WARNING)  # its INFO lines would print the bot URL, which holds the token

router = APIRouter()
API = "https://api.telegram.org"
TRANSPORT: httpx.BaseTransport | None = None  # tests: a MockTransport standing in for Telegram
PAIR_TTL = 600
ASK_TIMEOUT = float(os.environ.get("TELEGRAM_ASK_TIMEOUT", "1200"))  # how long an agent waits for the owner's answer
MAX_ASKS_PER_RUN = 3
MSG_LIMIT = 3900  # Telegram allows 4096 characters per message
SECRET_NAME = re.compile(r"^[A-Z][A-Z0-9_]{2,63}$")
PROTECTED = {"TELEGRAM_BOT_TOKEN", "TELEGRAM_WEBHOOK_SECRET", "TELEGRAM_LINK", "GOOGLE_REFRESH_TOKEN", "GOOGLE_ACCOUNT"}

# Durable state lives in app/tg_state.py (pairing codes, seen updates, pending conversations, questions, decisions).
# In memory only: wake-up handles for agents waiting in this process, and the watcher task of each live run.
_WAITERS: dict = {}  # question id -> asyncio future of the agent waiting in this process (not the question itself)
_WATCH: dict = {}  # run id -> watcher task (its durable side is the "watch" row)
UPDATE: contextvars.ContextVar = contextvars.ContextVar("telegram_update", default=None)  # (bot, update_id) being handled
STARTED_AT = time.time()  # updates claimed before this were claimed by an earlier process
FINAL = ("done", "partial", "failed", "cancelled", "needs_input")
LOG = logging.getLogger("agos.telegram")
STATS = {"update_errors": 0, "received": 0, "rejected": 0, "sent": 0, "send_errors": 0, "runs_started": 0, "secrets_stored": 0,
         "duplicates": 0, "state_errors": 0, "recovered": 0}
STATE_DOWN = "لم أستطع الوصول إلى سجل المحادثة الدائم الآن، فلم أعالج رسالتك. أعد إرسالها بعد قليل."


# ------------------------------------------------------------------ config
def _token() -> str | None:
    try:
        return vault.get("TELEGRAM_BOT_TOKEN")
    except vault.VaultError:
        return None


def link() -> dict | None:
    """The linked owner: {"chat_id", "user_id", "username", "owner", "memory_space", "provider", "at"}."""
    try:
        raw = vault.get("TELEGRAM_LINK")
    except vault.VaultError:
        return None
    try:
        return json.loads(raw) if raw else None
    except ValueError:
        return None


def _save_link(d: dict | None, actor: str = "telegram") -> None:
    if d is None:
        vault.delete("TELEGRAM_LINK", actor)
    else:
        vault.put("TELEGRAM_LINK", json.dumps(d), actor)


def enabled() -> bool:
    return bool(_token())


def status() -> dict:
    lk = link() if enabled() else None
    return {"enabled": enabled(), "linked": bool(lk), "state": tg_state.health(), **{k: v for k, v in STATS.items()}}


def _bot() -> str:
    """The bot's numeric id (the part of the token before ':', public): update ids are per bot."""
    return (_token() or "0").split(":", 1)[0]


# ------------------------------------------------------------------ Bot API
async def call(method: str, payload: dict | None = None, files: dict | None = None) -> dict:
    tok = _token()
    if not tok:
        raise HTTPException(503, "Telegram غير مهيأ.")
    kw = {"transport": TRANSPORT} if TRANSPORT else {}
    try:
        async with httpx.AsyncClient(timeout=30, **kw) as c:
            if files:
                r = await c.post(f"{API}/bot{tok}/{method}", data={k: str(v) for k, v in (payload or {}).items()}, files=files)
            else:
                r = await c.post(f"{API}/bot{tok}/{method}", json=payload or {})
        body = r.json()
    except (httpx.HTTPError, ValueError) as e:
        STATS["send_errors"] += 1
        return {"ok": False, "description": type(e).__name__}
    if not body.get("ok"):
        STATS["send_errors"] += 1
    return body


async def send(chat_id: int, text: str, buttons: list | None = None) -> dict:
    """One message (long texts are split). Buttons: [[(label, callback_data), ...], ...] on the last part."""
    parts = [text[i:i + MSG_LIMIT] for i in range(0, max(1, len(text)), MSG_LIMIT)] or [""]
    out = {}
    for n, part in enumerate(parts[:6]):
        p = {"chat_id": chat_id, "text": part, "disable_web_page_preview": True}
        if buttons and n == len(parts[:6]) - 1:
            p["reply_markup"] = {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in buttons]}
        out = await call("sendMessage", p)
        if out.get("ok"):
            STATS["sent"] += 1
    return out


async def notify_owner(text: str, buttons: list | None = None) -> bool:
    lk = link() if enabled() else None
    if not lk:
        return False
    return bool((await send(lk["chat_id"], text, buttons)).get("ok"))


# ------------------------------------------------------------------ admin API
def _admin(request: Request, code: str | None) -> str:
    from .admin import require_admin
    return require_admin(request, code)


class TokenIn(BaseModel):
    token: str = Field(min_length=20, max_length=200)


class PairIn(BaseModel):
    memory_space: str | None = Field(default=None, max_length=200)


class ModeIn(BaseModel):
    provider: str = Field(pattern="^(auto|free)$")
    approve_plan: bool = False


@router.get("/api/admin/telegram")
async def admin_status(request: Request, x_admin_code: str | None = Header(None)):
    _admin(request, x_admin_code)
    st = {"configured": enabled(), "bot": None, "webhook": None, "linked": None}
    if enabled():
        me = await call("getMe")
        st["bot"] = {"username": (me.get("result") or {}).get("username")} if me.get("ok") else {"error": me.get("description")}
        wh = await call("getWebhookInfo")
        if wh.get("ok"):
            w = wh["result"]
            st["webhook"] = {"set": bool(w.get("url")), "pending": w.get("pending_update_count", 0),
                             "last_error": w.get("last_error_message") or "", "last_error_at": w.get("last_error_date")}
        lk = link()
        if lk:
            st["linked"] = {"username": lk.get("username"), "at": lk.get("at"), "provider": lk.get("provider", "auto"),
                            "approve_plan": bool(lk.get("approve_plan"))}
    st["stats"] = dict(STATS)
    return st


@router.put("/api/admin/telegram/token")
async def admin_token(body: TokenIn, request: Request, x_admin_code: str | None = Header(None)):
    """Store the bot token (write-only), check it with getMe, and point the bot's webhook at this server."""
    actor = _admin(request, x_admin_code)
    tok = body.token.strip()
    if not re.fullmatch(r"\d{5,15}:[A-Za-z0-9_-]{30,80}", tok):
        raise HTTPException(400, "صيغة رمز البوت غير صحيحة (مثل 123456:ABC...).")
    vault.put("TELEGRAM_BOT_TOKEN", tok, actor)
    me = await call("getMe")
    if not me.get("ok"):
        vault.delete("TELEGRAM_BOT_TOKEN", actor)
        raise HTTPException(400, "رفض Telegram الرمز؛ لم يُحفظ.")
    return await _set_webhook(actor) | {"bot": me["result"].get("username")}


async def _set_webhook(actor: str) -> dict:
    base = (os.environ.get("AGOS_PUBLIC_URL") or "").rstrip("/")
    if not base.startswith("https://"):
        raise HTTPException(503, "AGOS_PUBLIC_URL غير مضبوط بعنوان https.")
    sec = secrets.token_urlsafe(32)
    vault.put("TELEGRAM_WEBHOOK_SECRET", sec, actor)
    r = await call("setWebhook", {"url": base + "/api/telegram/webhook", "secret_token": sec,
                                  "allowed_updates": ["message", "callback_query"], "drop_pending_updates": True})
    if not r.get("ok"):
        raise HTTPException(502, "تعذر ضبط Webhook: " + str(r.get("description", ""))[:200])
    await call("setMyCommands", {"commands": [{"command": c, "description": d} for c, d in COMMANDS]})
    return {"webhook": True}


@router.post("/api/admin/telegram/pair")
async def admin_pair(body: PairIn, request: Request, x_admin_code: str | None = Header(None),
                     x_client_key: str | None = Header(default=None)):
    """A one-time code that links the owner's Telegram account to this browser's history (and memory, if given)."""
    _admin(request, x_admin_code)
    from . import main, memory
    owner = main._owner(x_client_key)
    if body.memory_space is not None and not memory.valid_space(body.memory_space):
        raise HTTPException(400, "معرّف مساحة الذاكرة غير صالح.")
    if not enabled():
        raise HTTPException(409, "احفظ رمز البوت أولًا.")
    code = secrets.token_hex(4).upper()
    try:  # only the hash is stored; a new code replaces any open one
        await tg_state.put_pair(hashlib.sha256(code.encode()).hexdigest(), owner, body.memory_space, PAIR_TTL)
    except tg_state.Unavailable:
        raise HTTPException(503, "تعذر حفظ رمز الربط الآن؛ حاول بعد قليل.") from None
    me = await call("getMe")
    user = (me.get("result") or {}).get("username", "")
    return {"code": code, "expires_in": PAIR_TTL, "link": f"https://t.me/{user}?start={code}" if user else None}


@router.put("/api/admin/telegram/mode")
async def admin_mode(body: ModeIn, request: Request, x_admin_code: str | None = Header(None)):
    actor = _admin(request, x_admin_code)
    lk = link()
    if not lk:
        raise HTTPException(409, "لم يُربط حساب Telegram بعد.")
    lk.update(provider=body.provider, approve_plan=body.approve_plan)
    _save_link(lk, actor)
    return {"ok": True}


@router.post("/api/admin/telegram/unlink")
async def admin_unlink(request: Request, x_admin_code: str | None = Header(None)):
    actor = _admin(request, x_admin_code)
    if link():
        _save_link(None, actor)
    await _close_all_pending()
    return {"ok": True}


@router.post("/api/admin/telegram/disconnect")
async def admin_disconnect(request: Request, x_admin_code: str | None = Header(None)):
    """Stop the bot talking to AGOS: delete the webhook and forget the token, the secret and the link."""
    actor = _admin(request, x_admin_code)
    if enabled():
        await call("deleteWebhook", {"drop_pending_updates": True})
    for n in ("TELEGRAM_LINK", "TELEGRAM_WEBHOOK_SECRET", "TELEGRAM_BOT_TOKEN"):
        try:
            vault.delete(n, actor)
        except vault.VaultError:
            pass
    await _close_all_pending()
    return {"ok": True}


async def _close_all_pending() -> None:
    try:  # an unlinked chat must not answer anything later, even after a new link
        await tg_state.close_all_pending("unlinked")
    except tg_state.Unavailable:
        STATS["state_errors"] += 1


# ------------------------------------------------------------------ webhook
@router.post("/api/telegram/webhook")
async def webhook(request: Request, background: BackgroundTasks,
                  x_telegram_bot_api_secret_token: str | None = Header(default=None)):
    try:
        want = vault.get("TELEGRAM_WEBHOOK_SECRET") if enabled() else None
    except vault.VaultError:
        want = None
    if not want:
        raise HTTPException(503, "Telegram غير مفعّل.")
    if not x_telegram_bot_api_secret_token or not hmac.compare_digest(x_telegram_bot_api_secret_token.encode(), want.encode()):
        STATS["rejected"] += 1
        raise HTTPException(403, "forbidden")
    try:
        upd = await request.json()
    except ValueError:
        raise HTTPException(400, "bad update") from None
    uid = upd.get("update_id")
    if not isinstance(uid, int):
        raise HTTPException(400, "bad update")
    try:  # recorded durably before Telegram is told "ok": a redelivery (even after a restart) is not processed again
        fresh = await tg_state.claim_update(_bot(), uid, "callback" if "callback_query" in upd else "message")
    except tg_state.Unavailable:
        STATS["state_errors"] += 1
        raise HTTPException(503, "state store unavailable") from None  # Telegram retries later; nothing was done
    if not fresh:
        STATS["duplicates"] += 1
        return {"ok": True}
    STATS["received"] += 1
    background.add_task(handle_update, upd)
    return {"ok": True}  # answer Telegram at once; the work happens after


async def handle_update(upd: dict) -> None:
    ref = (_bot(), upd.get("update_id")) if isinstance(upd.get("update_id"), int) else None
    tok = UPDATE.set(ref)
    final = "done"
    try:
        if "callback_query" in upd:
            await _on_callback(upd["callback_query"])
        elif "message" in upd:
            await _on_message(upd["message"])
    except Exception as e:  # noqa: BLE001 - one bad update must not break the bot
        final = "failed"
        STATS["update_errors"] += 1
        tb = e.__traceback__
        while tb and tb.tb_next:
            tb = tb.tb_next
        # the type and the code line only: an exception message could quote the owner's text
        LOG.warning("telegram update failed: %s at line %s", type(e).__name__, tb.tb_lineno if tb else "?")
    finally:
        UPDATE.reset(tok)
        if ref:
            try:
                await tg_state.mark_update(*ref, final, expect=("claimed", "launching", "started"))
            except tg_state.Unavailable:
                STATS["state_errors"] += 1


async def _mark_update(status: str, run_id: str | None = None) -> None:
    ref = UPDATE.get()
    if ref:
        await tg_state.mark_update(*ref, status, run_id=run_id)


def _is_owner(lk: dict | None, chat: dict, user: dict) -> bool:
    return bool(lk) and chat.get("type") == "private" and chat.get("id") == lk.get("chat_id") and user.get("id") == lk.get("user_id")


async def _on_message(m: dict) -> None:
    chat, user, text = m.get("chat") or {}, m.get("from") or {}, (m.get("text") or "").strip()
    if chat.get("type") != "private":
        return
    lk = link()
    if not _is_owner(lk, chat, user):
        from . import auth
        oid = auth.owner_id()
        if oid and str(user.get("id")) == oid and chat.get("id") == user.get("id"):  # the configured owner pressed Start
            p = auth.profile()
            auth._link_telegram(int(oid), p)
            lk2 = link() or {}
            lk2["username"] = user.get("username") or user.get("first_name", "")
            _save_link(lk2)
            await send(chat["id"], "أهلًا بك. هذا البوت مربوط بحسابك في AGOS.\n"
                                   "ستصلك هنا رموز الدخول، وتقدّم المهام، والأسئلة، وطلبات الموافقة.\n\n" + HELP)
            return
        code = text[len("/start"):].strip().upper() if text.startswith("/start") else ""
        pr = None
        if code:
            try:  # the code is looked up by its hash and can be used once (atomic), even after a restart
                pr = await tg_state.consume_pair(hashlib.sha256(code.encode()).hexdigest())
            except tg_state.Unavailable:
                STATS["state_errors"] += 1
                await send(chat["id"], STATE_DOWN)
                return
        if pr:
            new = {"chat_id": chat["id"], "user_id": user.get("id"), "username": user.get("username") or user.get("first_name", ""),
                   "owner": pr["owner"], "memory_space": (pr.get("payload") or {}).get("memory_space"), "provider": "auto",
                   "approve_plan": False, "at": int(time.time())}
            _save_link(new)
            await send(chat["id"], "تم الربط. أنا AGOS، وهذه محادثتك الخاصة معي.\n\n" + HELP)
            return
        STATS["rejected"] += 1
        if text.startswith("/start"):
            await send(chat["id"], "هذا البوت خاص بمالكه. للربط أنشئ رمزًا من إعدادات AGOS ثم أرسله هنا.")
        return
    cid = chat["id"]
    try:
        pend = await _pending(cid, lk)
    except tg_state.Unavailable:  # unknown conversation state: never guess (a reply must not become a task)
        STATS["state_errors"] += 1
        await send(cid, STATE_DOWN)
        return
    if pend and pend["kind"] == "secret" and text and not text.startswith("/"):
        await call("deleteMessage", {"chat_id": cid, "message_id": m.get("message_id")})  # the value leaves the chat
        try:
            d = vault.put(pend["name"], text, "telegram")
        except vault.VaultError as e:
            await send(cid, f"تعذر حفظ {pend['name']}: {e}")
            return
        STATS["secrets_stored"] += 1
        await _close_pending(cid, lk, pend, "answered")
        await send(cid, f"حُفظ {pend['name']} في الخزنة (البصمة {d['fingerprint']}). حذفتُ رسالتك من المحادثة، ولا تظهر القيمة في أي سجل.")
        if pend.get("ask"):  # an agent asked for this: it gets the name, never the value
            await _record_answer(cid, lk, pend["ask"], None, vault_name=pend["name"])
        return
    if text and not text.startswith("/"):
        from . import sensitive
        found = sensitive.detect(text, expect_otp=bool(pend and pend["kind"] == "otp"))
        if found:  # a password / key / code never becomes a task, a prompt or a log line
            await _store_sensitive(cid, m, found)
            return
    if text.startswith("/"):
        await _command(cid, lk, text)
        return
    if pend and pend["kind"] == "clarify" and text:
        await _clarify_answer(cid, lk, pend, text)
        return
    if pend and pend["kind"] == "ask" and text:
        await _close_pending(cid, lk, pend, "answered")
        await _record_answer(cid, lk, pend["qid"], text)
        return
    if text:
        await start_task(cid, lk, text)


async def _pending(cid: int, lk: dict) -> dict | None:
    """The pending conversation of this chat, read from the durable store. A pending item whose question was answered
    elsewhere (web page) or ended is closed. "detached" means the run it belongs to is not running in this process
    (it was interrupted by a restart): the answer is still saved and is used when the run is resumed."""
    from . import main
    p = await tg_state.get_pending(cid, lk["owner"])
    if not p:
        return None
    alive = True
    if p["kind"] == "clarify":
        run = main.RUNS.get(p.get("run"))
        if run is None:
            p["detached"] = True
        else:
            p["detached"] = False
            alive = bool(run.awaiting == "clarification" and run._decision and not run._decision.is_set())
    elif p["kind"] == "ask" or (p["kind"] == "secret" and p.get("ask")):
        qid = p.get("qid") or p.get("ask")
        a = await tg_state.get_ask(qid, lk["owner"])
        alive = bool(a and a["open"])
        p["detached"] = qid not in _WAITERS
    if not alive:
        await tg_state.close_pending(cid, lk["owner"], p["rev"], "closed")
        return None
    return p


async def _close_pending(cid: int, lk: dict, p: dict, status: str) -> None:
    try:
        await tg_state.close_pending(cid, lk["owner"], p.get("rev"), status)
    except tg_state.Unavailable:  # the question row is the truth; a stale pointer is closed on the next read
        STATS["state_errors"] += 1


async def _record_answer(cid: int, lk: dict, qid: str, text: str | None, vault_name: str | None = None) -> bool:
    """Save the owner's answer durably first; only then wake the waiting agent and confirm to the owner."""
    try:
        ok = await tg_state.answer_ask(qid, lk["owner"], text, vault_name=vault_name)
        a = await tg_state.get_ask(qid, lk["owner"]) if ok else None
    except tg_state.Unavailable:
        STATS["state_errors"] += 1
        await send(cid, "لم أستطع حفظ إجابتك الآن، فلم أرسلها إلى الفريق. أعد إرسالها بعد قليل.")
        return False
    if not ok:
        await send(cid, "هذا السؤال أُجيب عنه أو انتهت مهلته؛ لم أعدّ رسالتك إجابة ولا مهمة جديدة.")
        return False
    reply = _answer_text(text, vault_name)
    fut = _WAITERS.get(qid)
    if fut and not fut.done():
        fut.set_result(reply)
        if text is not None:
            await send(cid, "وصلت إجابتك، ويكمل الفريق العمل.")
    else:
        rid = (a or {}).get("run", "")
        await send(cid, f"حفظتُ إجابتك. المهمة {rid} ليست قيد التشغيل الآن (توقفت بإعادة تشغيل الخادم)، "
                        f"وستُستخدم الإجابة عند استكمالها دون أن أسألك مرة أخرى.", [[("استكمل الآن", f"rs:{rid}")]])
    return True


def _answer_text(text: str | None, vault_name: str | None) -> str:
    return text if text is not None else f"وضع المالك القيمة في الخزنة باسم {vault_name}."


COMMANDS = [("new", "مهمة جديدة: /new ثم نص المهمة"), ("runs", "آخر المهام وحالتها"), ("status", "حالة AGOS"),
            ("cancel", "إيقاف مهمة: /cancel المعرف"), ("resume", "استكمال مهمة متوقفة: /resume المعرف"),
            ("requests", "طلبات تنتظر موافقتك"), ("secret", "حفظ سر في الخزنة: /secret NAME"),
            ("secrets", "أسماء الأسرار المحفوظة"), ("mode", "مصدر النماذج: /mode auto أو /mode free"), ("help", "المساعدة")]
HELP = ("اكتب المهمة كما تكتبها لزميل، وسأخطط لها وأنفذها وأرسل لك التقدم والنتيجة هنا.\n"
        "إن احتجت معلومة أو موافقة سأسألك هنا، وأكمل بعد ردك.\n\n" + "\n".join(f"/{c} — {d}" for c, d in COMMANDS))


async def _command(cid: int, lk: dict, text: str) -> None:
    from . import main, store
    cmd, _, arg = text.partition(" ")
    cmd, arg = cmd.split("@")[0].lower(), arg.strip()
    if cmd in ("/start", "/help"):
        await send(cid, HELP)
    elif cmd == "/new":
        if not arg:
            await send(cid, "اكتب نص المهمة بعد /new، أو أرسله مباشرة دون أمر.")
        else:
            await start_task(cid, lk, arg)
    elif cmd == "/runs":
        rows = await store.list_for_owner(lk["owner"], limit=8) or []
        live = [r.summary() for r in main.RUNS.values() if r.owner == lk["owner"]]
        seen, lines = set(), []
        for r in sorted(live + rows, key=lambda r: -(float(r.get("created_at") or 0))):
            if r["id"] in seen:
                continue
            seen.add(r["id"])
            st = store.effective_status(r, live=r["id"] in main.RUNS)
            lines.append(f"{r['id']} — {STATUS_AR.get(st, st)} — {(r.get('goal') or '')[:70]}")
        await send(cid, "\n".join(lines[:8]) or "لا توجد مهام بعد.")
    elif cmd == "/status":
        from . import providers, resumer
        running = [r for r in main.RUNS.values() if r.status == "running"]
        await send(cid, f"AGOS يعمل. مهام جارية الآن: {len(running)}.\nمزودو النماذج: {', '.join(providers.names()) or 'لا شيء'}\n"
                        f"الاستئناف التلقائي: {'مفعّل' if resumer.enabled() else 'غير مفعّل'}\n"
                        f"مصدر النماذج لمهام Telegram: {lk.get('provider', 'auto')}")
    elif cmd == "/cancel":
        run = main.RUNS.get(arg)
        t = main.TASKS.get(arg)
        if not run or run.owner != lk["owner"] or not t:
            await send(cid, "لا توجد مهمة جارية بهذا المعرف.")
        else:
            t.cancel()
            await send(cid, f"أوقفتُ المهمة {arg}. عملها المنجز محفوظ ويمكن استكماله بـ /resume {arg}.")
    elif cmd == "/resume":
        await resume_task(cid, lk, arg)
    elif cmd == "/requests":
        await _send_requests(cid)
    elif cmd == "/secret":
        name = arg.upper()
        if not SECRET_NAME.match(name) or name in PROTECTED:
            await send(cid, "اكتب اسمًا بالأحرف الإنجليزية الكبيرة، مثل: /secret GROQ_API_KEY")
        else:
            try:
                await tg_state.set_pending(cid, lk["owner"], {"kind": "secret", "name": name}, PAIR_TTL)
            except tg_state.Unavailable:
                STATS["state_errors"] += 1
                await send(cid, STATE_DOWN)
                return
            await send(cid, f"أرسل الآن قيمة {name} في رسالة واحدة. سأحفظها مشفرة وأحذف رسالتك من المحادثة.")
    elif cmd == "/secrets":
        items = vault.listing()
        await send(cid, "\n".join(f"{s['name']} — {s['fingerprint']}" for s in items) or "الخزنة فارغة.")
    elif cmd == "/mode":
        if arg not in ("auto", "free"):
            await send(cid, "استخدم /mode auto (كل المزودين المجانيين) أو /mode free (Pollinations فقط).")
        else:
            lk["provider"] = arg
            _save_link(lk)
            await send(cid, f"مصدر النماذج لمهام Telegram: {arg}.")
    else:
        await send(cid, "أمر غير معروف.\n\n" + HELP)


STATUS_AR = {"running": "تعمل", "done": "اكتملت", "partial": "اكتملت جزئيًا", "failed": "فشلت", "cancelled": "أُوقفت",
             "interrupted": "انقطعت", "paused_quota": "متوقفة: نفدت حصة النموذج", "paused_provider": "متوقفة: المزود غير متاح",
             "needs_input": "تنتظر معلومات منك"}


# ------------------------------------------------------------------ runs
def _cfg(lk: dict):
    from . import llm, providers
    if lk.get("provider") == "free":
        return llm.resolve_config("free", None, None, None, None)
    return providers.router_config(owner=True)


async def _store_sensitive(cid: int, m: dict, found: dict) -> None:
    """Delete the message first, check that Telegram confirmed it, then store each secret on its account."""
    from . import accounts, sensitive
    r = await call("deleteMessage", {"chat_id": cid, "message_id": m.get("message_id")})
    deleted = bool(r.get("ok") and r.get("result") is True)
    site = found["site"] or accounts.UNSORTED
    saved, failed, aid = [], [], ""
    for it in found["items"]:
        try:
            out = accounts.add_secret(site, it["kind"], it["value"], identifier=found["identifier"],
                                      label="" if it["kind"] == "password" else it["label"], source="telegram",
                                      actor="telegram")
            aid = out["account"]["id"]
            saved.append(it["label"] + (" (موجودة مسبقًا)" if out.get("duplicate") else ""))
        except (accounts.AccountError, vault.VaultError) as e:
            failed.append(f"{it['label']}: {accounts.ERR_AR.get(str(e), str(e))}")
    for it in found["items"]:
        it["value"] = ""  # drop the values from memory as soon as they are stored
    STATS["secrets_stored"] += len(saved)
    name = accounts.SITE_NAMES.get(site, site)
    who = accounts._mask_id(found["identifier"]) if found["identifier"] else ""
    lines = []
    if saved:
        lines.append(f"حفظتُ في عمليات AGOS ← {name}{' · ' + who if who else ''}: {'، '.join(saved)}.")
        lines.append("القيمة مشفرة في الخزنة على الخادم، ولن أكتبها في أي رد أو سجل، ولم تُرسل إلى أي نموذج.")
    if failed:
        lines.append("لم يُحفظ: " + "؛ ".join(failed))
    lines.append("حذفتُ رسالتك من المحادثة، وأكد Telegram الحذف." if deleted else
                 "لم يسمح Telegram بحذف رسالتك (قد تكون أقدم من 48 ساعة). احذفها يدويًا من المحادثة.")
    if site == accounts.UNSORTED and saved:
        lines.append("لم أعرف الموقع الذي تخصه؛ حدده من صفحة عمليات AGOS.")
    base = (os.environ.get("AGOS_PUBLIC_URL") or "").rstrip("/")
    if saved and base and aid:
        lines.append(f"لتسجيل الدخول بهذا الحساب وحفظ الجلسة: {base}/#/ops/{aid}")
    rest = sensitive.mask(found["rest"])
    if len(rest.replace("•••", "").split()) > 4:
        lines.append("إن كانت في رسالتك مهمة، أرسلها في رسالة منفصلة دون كلمة المرور، وسأستخدم الحساب المحفوظ.")
    await send(cid, "\n".join(lines))


async def start_task(cid: int, lk: dict, goal: str):
    from . import main
    if main._running() >= main.MAX_CONCURRENT_RUNS:
        await send(cid, "الخادم مشغول بمهام أخرى الآن؛ أرسل المهمة بعد قليل.")
        return None
    try:
        cfg = _cfg(lk)
    except Exception as e:  # noqa: BLE001
        await send(cid, f"لا يمكن البدء: {e}")
        return None
    req = main.RunRequest(goal=goal[:20000], memory_space=lk.get("memory_space"), approve_plan=bool(lk.get("approve_plan")))
    try:  # if this process dies between here and "started", recovery tells the owner instead of starting it again
        await _mark_update("launching")
    except tg_state.Unavailable:
        STATS["state_errors"] += 1
        await send(cid, STATE_DOWN)
        return None
    run = await main.launch(req, lk["owner"], cfg, source="telegram")
    STATS["runs_started"] += 1
    try:
        await _mark_update("started", run.id)
    except tg_state.Unavailable:
        STATS["state_errors"] += 1
    await send(cid, f"استلمتُ المهمة ({run.id}). أبدأ بالتحليل والتخطيط، وسأرسل لك التقدم هنا.")
    return run


async def resume_task(cid: int, lk: dict, run_id: str):
    from . import main
    try:
        prior = await main._resumable(run_id, lk["owner"])
        run = await main.launch(main.RunRequest(goal=prior["goal"], resume_from=run_id, memory_space=lk.get("memory_space")),
                                lk["owner"], _cfg(lk), prior=prior, source="telegram")
    except HTTPException as e:
        await send(cid, f"لا يمكن الاستكمال: {e.detail}")
        return None
    except Exception as e:  # noqa: BLE001
        await send(cid, f"لا يمكن الاستكمال: {e}")
        return None
    await send(cid, f"أستكمل {run_id} من حيث توقفت، في المهمة الجديدة {run.id}. لن يُعاد العمل المنجز.")
    return run


def on_launch(run, source: str) -> None:
    """main.LAUNCH_HOOKS: follow every run of the linked owner (web runs only report waits and the end)."""
    lk = link() if enabled() else None
    if not lk or run.owner != lk.get("owner") or run.id in _WATCH:
        return
    _WATCH[run.id] = asyncio.create_task(_watch(run, lk, verbose=source in ("telegram", "auto_resume")))


async def _watch(run, lk: dict, verbose: bool) -> None:
    cid = lk["chat_id"]
    q = run.subscribe()
    try:
        try:  # the durable side: after a restart, recover() still knows this chat waits for this run's result
            await tg_state.watch(run.id, lk["owner"], cid, verbose)
        except tg_state.Unavailable:
            STATS["state_errors"] += 1
        for ev in list(run.events):
            await _report(run, lk, ev, verbose)
        while True:
            ev = await q.get()
            await _report(run, lk, ev, verbose)
            if ev["type"] in ("run_finished",):
                return
    finally:
        run.unsubscribe(q)
        _WATCH.pop(run.id, None)


def _lineage(run) -> list[str]:
    """Earlier runs this run continues (resume chain, nearest first): their saved answers and decisions apply here."""
    out, rid = [], getattr(run, "resumed_from", None) or (getattr(run, "resumed", None) or {}).get("from")
    while rid and rid not in out and len(out) < 10:
        out.append(rid)
        rid = _PRIOR.get(rid)
    return out


_PRIOR: dict = {}  # run id -> the run it resumed; a cache of what the stored runs say (filled by _remember_lineage)


async def _remember_lineage(run) -> None:
    from . import store
    rid = getattr(run, "resumed_from", None)
    hops = 0
    while rid and rid not in _PRIOR and hops < 10 and store.enabled():
        data = await store.load(rid) or {}
        nxt = data.get("resumed_from") or (data.get("resumed") or {}).get("from")
        _PRIOR[rid] = nxt
        rid, hops = nxt, hops + 1


def _plan_fp(run) -> str:
    tasks = getattr(run, "tasks", None) or {}
    root = sorted((t["id"], t.get("title", ""), t.get("role", "")) for t in tasks.values() if not t.get("parent"))
    return hashlib.sha256(json.dumps(root, ensure_ascii=False).encode()).hexdigest()[:24]


async def _report(run, lk: dict, ev: dict, verbose: bool) -> None:
    cid = lk["chat_id"]
    t = ev["type"]
    rid = run.id
    if t == "run_started" and run.source == "auto_resume":
        await send(cid, f"عادت حصة النموذج، فاستأنفتُ المهمة تلقائيًا ({rid}): {run.goal[:120]}")
    elif t == "plan" and ev.get("scope") == "root" and verbose:
        lines = [f"- {x['id']}: {x['title']}" for x in ev.get("tasks") or []]
        await send(cid, f"الخطة ({rid}):\n{ev.get('summary', '')}\n\n" + "\n".join(lines))
    elif t == "plan_awaiting_approval":
        await _plan_waiting(run, lk)
    elif t == "plan_decision":
        try:
            await tg_state.close_plan(rid, "closed", {k: ev.get(k) for k in ("action", "dropped", "note")})
        except tg_state.Unavailable:
            STATS["state_errors"] += 1
    elif t == "clarification_needed":
        qs = [x for x in ev.get("questions") or [] if x.get("key")]
        if qs:
            await _clarify_waiting(run, lk, qs, ev.get("blocking") or [])
    elif t in ("clarification_answered", "clarification_timeout"):
        try:
            p = await tg_state.get_pending(cid, lk["owner"])
            if p and p.get("kind") == "clarify" and p.get("run") == rid:
                await tg_state.close_pending(cid, lk["owner"], p["rev"], "closed")
        except tg_state.Unavailable:
            STATS["state_errors"] += 1
    elif t == "task_finished" and verbose and not str(ev.get("task", "")).count("."):
        task = run.tasks.get(ev.get("task")) or {}
        word = "أُنجزت" if ev.get("status") == "done" else "لم تنجح"
        await send(cid, f"{word} المهمة الفرعية {ev.get('task')}: {task.get('title', '')}")
    elif t == "provider_switched":
        await send(cid, f"انتقلتُ إلى مزود نماذج مجاني آخر ({ev.get('to')}) لأن السابق توقف ({ev.get('reason')}). العمل مستمر.")
    elif t == "owner_question":
        pass  # sent by ask() itself, with its own pending state
    elif t == "run_paused":
        when = ev.get("resume_after")
        at = time.strftime("%Y-%m-%d %H:%M", time.gmtime(when + 3 * 3600)) + " بتوقيت الرياض" if when else "عند عودة المزود"
        await send(cid, f"توقفت المهمة {rid} مؤقتًا: {ev.get('message', '')[:300]}\nكل العمل محفوظ. الاستئناف المتوقع: {at}.",
                   [[("استكمل الآن", f"rs:{rid}")]])
    elif t == "run_finished":
        await _deliver(run, cid)


async def _deliver(run, cid: int) -> None:
    """Send the result once: the delivery is claimed durably first (watching -> delivered), so neither a second
    watcher nor recovery after a restart sends it again."""
    paused = run.status in ("paused_quota", "paused_provider")
    try:
        claimed = await tg_state.claim_delivery(run.id, "paused" if paused else "delivered", run.status)
        known = claimed or await tg_state.get_watch(run.id) is not None
    except tg_state.Unavailable:  # cannot record it: deliver anyway (a missing result is worse than a repeated one)
        STATS["state_errors"] += 1
        claimed, known = True, False
    if known and not claimed:
        return
    await _send_result(run, cid)


async def _plan_waiting(run, lk: dict) -> None:
    cid, rid = lk["chat_id"], run.id
    fp = _plan_fp(run)
    try:
        await _remember_lineage(run)
        saved = await tg_state.saved_plan_decision(_lineage(run), lk["owner"], fp)
        if saved and run.awaiting == "plan" and run._decision and not run._decision.is_set():
            run.plan_decision = {"action": saved["action"], "dropped": saved.get("dropped") or [], "note": saved.get("note"),
                                 "at": time.time(), "restored_from": saved["run"]}
            await tg_state.mark_applied("plan", saved["run"], rid)
            run._decision.set()
            word = "اعتمادها" if saved["action"] == "approve" else "رفضها"
            await send(cid, f"طبقتُ قرارك المحفوظ على الخطة نفسها ({word}) من المهمة {saved['run']}، دون أن أسألك مرة أخرى.")
            return
        await tg_state.open_plan(rid, lk["owner"], cid, fp)
    except tg_state.Unavailable:
        STATS["state_errors"] += 1
    lines = [f"- {t['id']}: {t.get('title', '')}" for t in (getattr(run, "tasks", None) or {}).values() if not t.get("parent")]
    await send(cid, f"الخطة تنتظر موافقتك ({rid}).\n" + "\n".join(lines[:20]),
               [[("اعتمد الخطة", f"pa:{rid}"), ("ارفض", f"pr:{rid}")]])


async def _clarify_waiting(run, lk: dict, qs: list, blocking: list) -> None:
    cid, rid = lk["chat_id"], run.id
    from .orchestrator import APPROVAL_TIMEOUT
    try:
        await _remember_lineage(run)
        saved = await tg_state.saved_clarify(_lineage(run), lk["owner"])
        if saved and run.awaiting == "clarification" and run._decision and not run._decision.is_set():
            run.clarification = {"action": saved.get("action", "answer"), "answers": saved.get("answers") or {},
                                 "assume": bool(saved.get("assume")), "at": time.time(), "restored_from": saved["run"]}
            await tg_state.mark_applied("clarify", saved["run"], rid)
            run._decision.set()
            await send(cid, f"استخدمتُ إجاباتك المحفوظة من المهمة {saved['run']} على أسئلة ما قبل البدء، دون أن أسألك مرة أخرى.")
            return
        await tg_state.set_pending(cid, lk["owner"], {"kind": "clarify", "run": rid, "questions": qs, "blocking": blocking},
                                   APPROVAL_TIMEOUT, answers={})
    except tg_state.Unavailable:
        STATS["state_errors"] += 1
        await send(cid, f"تنتظر المهمة {rid} إجاباتك، لكن سجل المحادثة غير متاح الآن؛ أجب من صفحة المهمة.")
        return
    await _ask_next_clarify(cid, lk)


async def _send_result(run, cid: int) -> None:
    from . import export
    st = STATUS_AR.get(run.status, run.status)
    body = (run.result or "").strip()
    head = f"انتهت المهمة {run.id}: {st}."
    if run.status in ("paused_quota", "paused_provider"):
        return  # run_paused already told the owner
    await send(cid, head + ("\n\n" + body[:MSG_LIMIT * 2] if body else ""))
    data = run.full()
    name = next((f["name"] for f in run.files if f.get("verified")), f"agos-{run.id}.md")
    content = run.deliverable or (export.to_markdown(data) if body else "")
    if content:
        from . import formats
        try:  # a Word file opens on any phone; the Markdown is the fallback
            blob, _ = await asyncio.to_thread(formats.build, "docx", content, formats.title_of(content, run.id))
            doc = (re.sub(r"\.md$", "", name) + ".docx", blob, formats.FORMATS["docx"])
        except Exception:  # noqa: BLE001
            doc = (name, content.encode("utf-8"), "text/markdown")
        await call("sendDocument", {"chat_id": cid, "caption": f"تقرير المهمة {run.id}"}, files={"document": doc})


async def _ask_next_clarify(cid: int, lk: dict, p: dict | None = None) -> None:
    p = p or await tg_state.get_pending(cid, lk["owner"])
    if not p or p.get("kind") != "clarify":
        return
    answers = p.get("answers") or {}
    left = [q for q in p["questions"] if q["key"] not in answers]
    if not left:
        return await _finish_clarify(cid, lk, assume=False)
    q = left[0]
    await send(cid, f"سؤال قبل البدء ({p['run']}): {q.get('question')}\n{q.get('why', '')}\n{q.get('example', '')}",
               [[("تابع بافتراضات موسومة", f"ca:{p['run']}")]])


async def _clarify_answer(cid: int, lk: dict, p: dict, text: str) -> None:
    for _ in range(3):  # optimistic: the answer is saved only on the version that was read; re-read on a conflict
        answers = dict(p.get("answers") or {})
        left = [q for q in p["questions"] if q["key"] not in answers]
        if not left:
            break
        answers[left[0]["key"]] = text[:300]
        try:
            rev = await tg_state.save_pending_answers(cid, lk["owner"], p["rev"], answers)
        except tg_state.Unavailable:
            STATS["state_errors"] += 1
            await send(cid, "لم أستطع حفظ إجابتك الآن؛ أعد إرسالها بعد قليل.")
            return
        if rev:
            p = {**p, "answers": answers, "rev": rev}
            break
        p = await tg_state.get_pending(cid, lk["owner"])
        if not p or p.get("kind") != "clarify":
            await send(cid, "هذه الأسئلة لم تعد تنتظر إجابة.")
            return
    await _ask_next_clarify(cid, lk, p)


async def _finish_clarify(cid: int, lk: dict, assume: bool) -> None:
    """Save the decision durably, then apply it to the waiting run; if the run is not running in this process
    (restart), the saved decision is applied when it is resumed."""
    from . import intake, main
    try:
        p = await tg_state.get_pending(cid, lk["owner"])
        if not p or p.get("kind") != "clarify":
            await send(cid, "هذه الأسئلة لم تعد تنتظر إجابة.")
            return
        run = main.RUNS.get(p["run"])
        if run is not None and (run.awaiting != "clarification" or not run._decision or run._decision.is_set()):
            await tg_state.close_pending(cid, lk["owner"], p["rev"], "closed")
            await send(cid, "هذه الأسئلة لم تعد تنتظر إجابة.")
            return
        answers = {k: v for k, v in (p.get("answers") or {}).items() if k in intake.QUESTIONS}
        blocking = (run.brief or {}).get("blocking") if run is not None else p.get("blocking")
        missing = [k for k in blocking or [] if k not in answers]
        decision = {"action": "answer", "answers": answers, "assume": assume or bool(missing), "at": time.time()}
        await tg_state.save_clarify(p["run"], lk["owner"], cid, decision)
        if not await tg_state.close_pending(cid, lk["owner"], p["rev"], "answered"):
            return  # another message finished it first
    except tg_state.Unavailable:
        STATS["state_errors"] += 1
        await send(cid, "لم أستطع حفظ إجاباتك الآن؛ أعد المحاولة بعد قليل.")
        return
    if run is None:
        await send(cid, f"حفظتُ إجاباتك. المهمة {p['run']} ليست قيد التشغيل الآن (توقفت بإعادة تشغيل الخادم)، "
                        "وستُستخدم عند استكمالها دون أن أسألك مرة أخرى.", [[("استكمل الآن", f"rs:{p['run']}")]])
        return
    run.clarification = decision
    try:
        await tg_state.mark_applied("clarify", run.id, run.id)
    except tg_state.Unavailable:
        STATS["state_errors"] += 1
    run._decision.set()
    await send(cid, "شكرًا، بدأ التخطيط." if not assume else "سأتابع بافتراضات موسومة وأذكرها في التقرير.")


async def _on_callback(cq: dict) -> None:
    lk = link()
    msg = cq.get("message") or {}
    if not _is_owner(lk, msg.get("chat") or {}, cq.get("from") or {}):
        return
    cid, data = msg["chat"]["id"], cq.get("data") or ""
    await call("answerCallbackQuery", {"callback_query_id": cq.get("id")})
    kind, _, ref = data.partition(":")
    if kind in ("pa", "pr"):
        await _plan_button(cid, lk, ref, kind == "pa")
    elif kind == "ca":
        try:
            p = await tg_state.get_pending(cid, lk["owner"])
        except tg_state.Unavailable:
            STATS["state_errors"] += 1
            await send(cid, STATE_DOWN)
            return
        if (p or {}).get("kind") == "clarify" and p.get("run") == ref:
            await _finish_clarify(cid, lk, assume=True)
    elif kind == "rs":
        await resume_task(cid, lk, ref)
    elif kind in ("ra", "rr"):
        await _decide_request(cid, ref, kind == "ra")


async def _plan_button(cid: int, lk: dict, ref: str, approve: bool) -> None:
    from . import main
    run = main.RUNS.get(ref)
    if run is not None and (run.owner != lk["owner"] or run.awaiting != "plan" or not run._decision
                            or run._decision.is_set()):
        await send(cid, "هذه الخطة لم تعد تنتظر قرارًا.")
        return
    decision = {"action": "approve" if approve else "reject", "dropped": [], "note": None, "at": time.time()}
    try:  # durable first: the decision survives a restart between this button and the plan starting
        if run is not None and await tg_state.get_plan(ref, lk["owner"]) is None:  # waiting, but not seen by a watcher
            await tg_state.open_plan(ref, lk["owner"], cid, _plan_fp(run))
        ok = await tg_state.decide_plan(ref, lk["owner"], decision)
        if ok and run is not None:
            await tg_state.mark_applied("plan", ref, ref)
    except tg_state.Unavailable:
        STATS["state_errors"] += 1
        await send(cid, "لم أستطع حفظ قرارك الآن؛ اضغط الزر مرة أخرى بعد قليل.")
        return
    if not ok:
        await send(cid, "هذه الخطة لم تعد تنتظر قرارًا.")
        return
    if run is None:
        word = "اعتماد" if approve else "رفض"
        await send(cid, f"حفظتُ قرارك ({word} الخطة). المهمة {ref} ليست قيد التشغيل الآن (توقفت بإعادة تشغيل الخادم)، "
                        "وسيُطبق القرار على الخطة نفسها عند استكمالها.", [[("استكمل الآن", f"rs:{ref}")]])
        return
    run.plan_decision = decision
    run._decision.set()
    await send(cid, "اعتمدتُ الخطة وبدأ التنفيذ." if approve else "رُفضت الخطة؛ لن ينفذ شيء منها.")


# ------------------------------------------------------------------ AGOS Requests
async def _send_requests(cid: int) -> None:
    from . import approvals
    if not approvals.enabled():
        await send(cid, "مركز الطلبات غير مفعّل.")
        return
    rs = approvals.listing("pending")[:5]
    if not rs:
        await send(cid, "لا توجد طلبات تنتظر موافقتك.")
    for r in rs:
        await send(cid, f"طلب {r['id']} ({approvals.KINDS.get(r['kind'], r['kind'])}): {r['title']}",
                   [[("وافق", f"ra:{r['id']}"), ("ارفض", f"rr:{r['id']}")]])


def on_request(r: dict) -> None:
    """approvals.HOOKS: tell the owner about a new request at once, with buttons."""
    from . import approvals
    if enabled() and link():
        asyncio.get_running_loop().create_task(notify_owner(
            f"طلب جديد يحتاج موافقتك ({approvals.KINDS.get(r['kind'], r['kind'])}): {r['title']}",
            [[("وافق", f"ra:{r['id']}"), ("ارفض", f"rr:{r['id']}")]]))


async def _decide_request(cid: int, req_id: str, approve: bool) -> None:
    from . import admin
    try:
        if approve:
            out = await admin.execute_request(req_id, "telegram")
            await send(cid, f"نُفذ الطلب {req_id}: {out.get('status', 'done')}.")
        else:
            admin.reject_request(req_id, "telegram", "رُفض من Telegram")
            await send(cid, f"رُفض الطلب {req_id}.")
    except HTTPException as e:
        await send(cid, f"تعذر: {e.detail}")


# ------------------------------------------------------------------ agents asking the owner
async def answer_from_web(run_id: str, qid: str, owner: str, text: str) -> None:
    """The owner answers an agent's question from the web page (main.answer_run). Same durable path as Telegram."""
    try:
        a = await tg_state.get_ask(qid, owner)
        if not a or a["run"] != run_id or not a["open"]:
            raise HTTPException(409, "لا يوجد سؤال ينتظر إجابتك بهذا المعرف.")
        if a.get("sensitive_name"):
            raise HTTPException(400, "هذا سؤال عن قيمة حساسة؛ أرسلها عبر Telegram لتُحفظ في الخزنة.")
        if not await tg_state.answer_ask(qid, owner, text, channel="web"):
            raise HTTPException(409, "لا يوجد سؤال ينتظر إجابتك بهذا المعرف.")
        if a.get("chat_id") is not None:
            p = await tg_state.get_pending(a["chat_id"], owner)
            if p and (p.get("qid") == qid or p.get("ask") == qid):
                await tg_state.close_pending(a["chat_id"], owner, p["rev"], "answered")
    except tg_state.Unavailable:
        raise HTTPException(503, "تعذر حفظ الإجابة الآن؛ أعد المحاولة بعد قليل.") from None
    fut = _WAITERS.get(qid)
    if fut and not fut.done():
        fut.set_result(text)


async def ask(run_id: str, question: str, sensitive_name: str | None = None) -> str:
    """An agent's question to the owner, mid-run. Waits for the reply (ASK_TIMEOUT) and returns it. A sensitive item
    (password, OTP, key) is never returned to the agent: the owner stores it in the vault and the agent gets the name.
    The question and the answer are durable rows: an answer given while this run was interrupted is returned at once
    when the resumed run asks the same question."""
    from . import main
    lk = link() if enabled() else None
    if not lk:
        return "لا توجد قناة للتواصل مع المالك الآن؛ تابع بافتراض موسوم واذكره في ناتجك."
    run = main.RUNS.get(run_id)
    if run is None or run.owner != lk.get("owner"):
        return "هذه المهمة لا تخص مالك قناة Telegram؛ تابع بافتراض موسوم."
    owner, cid = lk["owner"], lk["chat_id"]
    try:
        await _remember_lineage(run)
        saved = await tg_state.saved_answer(_lineage(run), owner, question[:600], sensitive_name)
    except tg_state.Unavailable:
        saved = None
    if saved:
        await run.emit("owner_answer_restored", {"qid": saved["qid"], "from_run": saved["run"], "sensitive": bool(sensitive_name)})
        return _answer_text(saved["text"], saved["vault_name"])
    n = sum(1 for e in run.events if e["type"] == "owner_question")
    if n >= MAX_ASKS_PER_RUN:
        return "بلغت حد الأسئلة لهذه المهمة؛ تابع بافتراض موسوم."
    qid = secrets.token_hex(4)
    fut = asyncio.get_running_loop().create_future()
    _WAITERS[qid] = fut
    try:
        try:  # durable first: the question, and what the chat now waits for, survive a restart
            await tg_state.open_ask(qid, run_id, owner, cid, question[:600], sensitive_name, ASK_TIMEOUT)
            pend = {"kind": "secret", "name": sensitive_name, "ask": qid, "run": run_id} if sensitive_name else \
                {"kind": "ask", "qid": qid, "run": run_id}
            await tg_state.set_pending(cid, owner, pend, ASK_TIMEOUT)
        except tg_state.Unavailable:
            STATS["state_errors"] += 1
            return "تعذر حفظ السؤال في سجل المحادثة الآن؛ تابع بافتراض موسوم واذكره في ناتجك."
        await run.emit("owner_question", {"qid": qid, "question": question[:600], "channel": "telegram",
                                          "sensitive": bool(sensitive_name)})
        if sensitive_name:
            await send(cid, f"سؤال من فريق المهمة {run_id}: {question[:600]}\n\nأرسل القيمة في رسالة واحدة؛ ستُحفظ في الخزنة باسم "
                            f"{sensitive_name} وتُحذف رسالتك، ولن يراها أي وكيل.")
        else:
            await send(cid, f"سؤال من فريق المهمة {run_id}:\n{question[:600]}\n\nاكتب ردك هنا.")
        try:
            answer = await asyncio.wait_for(fut, ASK_TIMEOUT)
            await run.emit("owner_answered", {"qid": qid, "sensitive": bool(sensitive_name)})
            return answer
        except asyncio.TimeoutError:
            try:
                if not await tg_state.end_ask(qid, "timeout"):  # answered in the last instant: that answer counts
                    a = await tg_state.get_ask(qid, owner)
                    if a and a["status"] == "answered":
                        await run.emit("owner_answered", {"qid": qid, "sensitive": bool(sensitive_name)})
                        return _answer_text(a.get("answer"), a.get("vault_name"))
                p = await tg_state.get_pending(cid, owner)
                if p and (p.get("qid") == qid or p.get("ask") == qid):
                    await tg_state.close_pending(cid, owner, p["rev"], "expired")
            except tg_state.Unavailable:
                STATS["state_errors"] += 1
            await run.emit("owner_answer_timeout", {"qid": qid})
            return "لم يرد المالك في الوقت المحدد؛ تابع بافتراض موسوم واذكره في ناتجك."
    finally:
        _WAITERS.pop(qid, None)


# ------------------------------------------------------------------ restart recovery
async def recover(started_at: float | None = None) -> dict:
    """At startup: expire old rows, tell the owner about updates an earlier process left unfinished, and deliver the
    results (or the interruption) of runs this chat was waiting for. Each notice is claimed durably first, so a second
    recovery never repeats it. Returns counts (also for tests)."""
    from . import main, store
    out = {"updates": 0, "delivered": 0, "interrupted": 0, "cleanup": None}
    lk = link() if enabled() else None
    if not lk:
        return out
    before = STARTED_AT if started_at is None else started_at
    out["cleanup"] = await tg_state.cleanup()
    for u in await tg_state.unfinished_updates(before):
        _, bot, uid = u["key"].split(":", 2)
        if not await tg_state.mark_update(bot, int(uid), "interrupted", expect=(u["status"],)):
            continue
        out["updates"] += 1
        if u["status"] == "launching":
            await send(lk["chat_id"], "أُعيد تشغيل الخادم أثناء بدء مهمة أرسلتها؛ قد تكون بدأت أو لم تبدأ. لن أبدأها مرة "
                                      "أخرى تلقائيًا: راجع /runs، وأعد إرسالها إن لم تجدها.")
        else:
            await send(lk["chat_id"], "أُعيد تشغيل الخادم قبل أن أكمل معالجة رسالة منك. لن أعيد تنفيذها تلقائيًا؛ "
                                      "أعد إرسالها إن كانت ما زالت مطلوبة.")
    for w in await tg_state.open_watches():
        rid = w["run_id"]
        if rid in main.RUNS and main.RUNS[rid].status == "running":
            continue
        if w.get("owner") != lk["owner"]:
            continue
        data = await store.load(rid) if store.enabled() else None
        st = store.effective_status(data, live=False) if data else None
        if st in FINAL:
            if await tg_state.claim_delivery(rid, "delivered", st):
                await _send_result(_Stored(data, st), w["chat_id"])
                out["delivered"] += 1
        elif await tg_state.claim_delivery(rid, "interrupted_notified", st):
            waiting = [a for a in await tg_state.asks_for_run(rid, lk["owner"]) if a["status"] == "open"]
            note = "\nسؤال الفريق لك ما زال محفوظًا؛ إجابتك تُحفظ وتُستخدم عند الاستكمال." if waiting else ""
            await send(w["chat_id"], f"توقفت المهمة {rid} بإعادة تشغيل الخادم. العمل المنجز محفوظ ولن يُعاد.{note}",
                       [[("استكمل الآن", f"rs:{rid}")]])
            out["interrupted"] += 1
    STATS["recovered"] += out["updates"] + out["delivered"] + out["interrupted"]
    return out


class _Stored:
    """A stored run (store.load) in the shape _send_result reads."""
    def __init__(self, data: dict, status: str):
        self._d, self.id, self.status = data, data["id"], status
        self.result, self.files, self.deliverable = data.get("result"), data.get("files") or [], data.get("deliverable")

    def full(self) -> dict:
        return self._d


async def recover_loop(tries: int = 10, wait: float = 30) -> None:
    """main.lifespan: recover() at startup, retried while the store is unreachable."""
    for _ in range(tries):
        try:
            await recover()
            return
        except tg_state.Unavailable:
            STATS["state_errors"] += 1
        except Exception as e:  # noqa: BLE001 - recovery must never stop the app
            LOG.warning("telegram recovery failed: %s", type(e).__name__)
            return
        await asyncio.sleep(wait)
