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
- Inbox: every update is stored (sealed) before Telegram is told "ok", then processed under a lease. An update whose
  processing was cut (crash, kill, deploy) is processed again, once its lease has expired, from the stored copy: the
  owner never has to send it again. What the update was found to be (a task, the answer to question X, ...) is recorded
  once (its route), and every effect is keyed by the update: a task id derived from it, answers and decisions tagged
  with it, replies queued under it. Processing it twice therefore has the effect of processing it once.
- Answers: saved first (question row), then the chat's pending pointer closed, then the waiting agent woken, then the
  owner told. A crash between any two steps is completed by re-processing; the pointer never closes before the
  answer exists (a stale open pointer is closed on the next read).
- Tasks: the watch row (where the result goes, and the sealed launch intent: goal / resume source) is written before
  the run is started; if it cannot be written, nothing starts. Then: claim (registered -> running, CAS) -> the run
  record saved (first persist) -> "executing" marked on the watch -> the first step. A crash before "executing" is
  recovered by starting the same run id again from the stored intent (claim_relaunch: one process wins, at most
  MAX_RELAUNCHES); a crash after it is never re-executed automatically: the owner is told, with a resume button only
  if a run record exists, and honestly without one otherwise.
- Outbox only: every outgoing message (replies, agent questions, progress, results, approvals, OTP) is a queued row
  first, under a stable key (update key + sequence, run id + event seq, question id, request id ...); if it cannot be
  queued it is not sent, and the work that wanted to send it stays recoverable (update released, event retried).
  "sent" is recorded only after Telegram answered ok. A long text is split; each part accepted by Telegram is
  recorded (parts_done) before the next one is sent, so a retry resumes after the last accepted part. Guarantee: at
  least once per part. Telegram has no idempotency key: a crash after Telegram accepted a part but before it was
  recorded sends that one part again (bounded: one part, once per such crash). Never: a message or part recorded as
  sent that Telegram did not accept.
- Errors while processing an update: a store outage is transient and retried without limit (refunded attempt); any
  other error is retried up to tg_state.MAX_ATTEMPTS; a permanent error (or the attempts exhausted) stores the
  reason, queues a durable failure notice to the owner, and only then marks the update failed and clears its body.
- Leases (inbox, outbox, a claimed / executing run's watch): work is taken over only once its lease has EXPIRED,
  never because the holder's process id is not ours. A live holder renews its leases (every LEASE / 4; executing
  runs through the state loop's heartbeat), so a second instance or a rolling restart takes nothing from a live
  process; a dead one stops renewing and its work is taken over at most tg_state.LEASE (60 s) later. Takeovers are
  compare-and-set on the version AND on the lease still being expired, so a renewal racing a takeover wins; a run
  taken over after its first claimer's lease expired can be marked "executing" by one process only.
- Approvals and intake answers: the saved decision is the truth; it becomes "applied" only after the run saved it.
- Process memory holds only wake-up handles (_WAITERS) and watcher tasks (_WATCH); neither is a source of truth.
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
UPDATE: contextvars.ContextVar = contextvars.ContextVar("telegram_update", default=None)  # inbox key being processed
# The private chat of the inbound message being handled (_on_message): the only non-owner chat a reply may go to
# (the fixed "this bot is private" answer to someone who pressed Start). Never set outside _on_message.
INBOUND_CHAT: contextvars.ContextVar = contextvars.ContextVar("telegram_inbound_chat", default=None)
_BASE: contextvars.ContextVar = contextvars.ContextVar("telegram_reply_base", default=None)  # what replies derive from
_SEQ: contextvars.ContextVar = contextvars.ContextVar("telegram_reply_seq", default=None)  # position of the reply in it
INSTANCE = secrets.token_hex(6)  # this process. Another id on a lease does NOT mean a dead process: only an expired
# lease does (tg_state.LEASE): a second instance or a rolling restart never takes work from a live one
RETRY_AFTER = 10  # seconds: an update still "received" this long after arriving is processed by the state loop
STATE_TICK = 5
FINAL = ("done", "partial", "failed", "cancelled", "needs_input")
LOG = logging.getLogger("agos.telegram")
STATS = {"update_errors": 0, "received": 0, "rejected": 0, "sent": 0, "send_errors": 0, "runs_started": 0, "secrets_stored": 0,
         "duplicates": 0, "state_errors": 0, "recovered": 0, "replayed": 0, "outbox_retries": 0, "relaunched": 0,
         "update_failures": 0, "unkeyed_messages": 0}
STATE_DOWN = "لم أستطع الوصول إلى سجل المحادثة الدائم الآن، فلم أعالج رسالتك. أعد إرسالها بعد قليل."


# ------------------------------------------------------------------ config
def _token() -> str | None:
    try:
        return vault.read("TELEGRAM_BOT_TOKEN", "server:telegram", "bot api")
    except vault.VaultError:
        return None


def link() -> dict | None:
    """The linked owner: {"chat_id", "user_id", "username", "owner", "memory_space", "provider", "at"}."""
    try:
        raw = vault.read("TELEGRAM_LINK", "server:telegram", "owner link")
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
    try:  # presence only: the token is decrypted (and audited) when it is used, not to answer "is it on"
        return vault.exists("TELEGRAM_BOT_TOKEN")
    except vault.VaultError:
        return False


def status() -> dict:
    lk = link() if enabled() else None
    return {"enabled": enabled(), "linked": bool(lk), "state": tg_state.health(), **{k: v for k, v in STATS.items()}}


def _bot() -> str:
    """The bot's numeric id (the part of the token before ':', public): update ids are per bot."""
    return (_token() or "0").split(":", 1)[0]


# ------------------------------------------------------------------ Bot API
async def call(method: str, payload: dict | None = None, files: dict | None = None) -> dict:
    """The Bot API transport. F3 (#579 review M1): it asserts its own admission, independently of its callers: only
    inside one of the three owner-channel builtins (send_effect / chat_effect / bot_admin_effect) that the registry
    admitted. Anywhere else nothing is sent and the token is not read."""
    from . import tool_contract  # noqa: PLC0415
    if tool_contract.GATEWAY.get() not in (SEND_TOOL, CHAT_TOOL, BOT_TOOL):
        return {"ok": False, "description": "gateway:not_admitted"}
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


async def send(chat_id: int, text: str, buttons: list | None = None, idem: str | None = None,
               retry: bool = True, run_id: str | None = None) -> dict:
    """One message (long texts are split; buttons [[(label, callback_data), ...], ...] on the last part). Like every
    outgoing message it goes through the outbox: stored first, sent, recorded "sent" only on Telegram's ok, retried
    otherwise. `idem`: its stable key (the same key twice = one message). `retry=False`: a message that must not
    arrive late (a login code): if Telegram refuses it now it is cancelled, not retried. Raises tg_state.Unavailable
    if it cannot be stored: then nothing is sent."""
    from . import vault as _vault
    text = _vault.redact(text)  # a secret value the vault handled never leaves in a message
    lk0 = link() if enabled() else None
    if not _recipient_ok(chat_id, lk0):  # F3: the owner's channel only; nothing is stored or sent
        STATS["refused_recipient"] = STATS.get("refused_recipient", 0) + 1
        LOG.warning("telegram send refused: recipient is not the owner's chat")
        return {"ok": False, "description": "recipient_not_owner"}
    if not idem:
        STATS["unkeyed_messages"] += 1  # durable and retried, but not de-duplicated against a caller's retry
        idem = "x:" + secrets.token_hex(8)
    lk = lk0
    await tg_state.enqueue(idem, (lk or {}).get("owner") or "", chat_id, run_id, "sendMessage",
                           {"text": text, "buttons": buttons})
    return await _send_out(tg_state.okey(idem), retry=retry) or {"ok": None}


def _recipient_ok(chat_id, lk: dict | None) -> bool:
    """F3 classification of Telegram as the owner's own channel (like ask_owner): a message goes only to the linked
    owner chat, to the configured owner id (login codes, before the chat is linked), or as a reply to the private
    chat whose inbound message is being handled right now (INBOUND_CHAT). Any other recipient is refused."""
    if chat_id is None:
        return False
    if lk and chat_id == lk.get("chat_id"):
        return True
    if INBOUND_CHAT.get() is not None and chat_id == INBOUND_CHAT.get():
        return True
    from . import auth  # noqa: PLC0415
    oid = auth.owner_id()
    return bool(oid) and str(chat_id) == oid


async def notify_owner(text: str, buttons: list | None = None, idem: str | None = None) -> bool:
    """A message to the owner from outside a conversation (alerts, new requests). True only if Telegram accepted
    it now; otherwise it stays queued and is retried. Never sent if it could not be stored."""
    lk = link() if enabled() else None
    if not lk:
        return False
    try:
        return (await send(lk["chat_id"], text, buttons, idem=idem)).get("ok") is True
    except tg_state.Unavailable:
        STATS["state_errors"] += 1
        return False


_LINK_SECRET = re.compile(r"(?i)[?&](?:token|access_token|code|session|sid|key|password)=")


def notify_event(text: str, idem: str, buttons: list | None = None) -> bool:
    """An operations notice to the owner (a hand-off is ready, a registration ended, a credential expires, a task
    stopped). Durable and de-duplicated by `idem` (notify_owner -> send). Refused if the text carries a link with a
    credential-looking query parameter; vault values are redacted by send(). Returns True if scheduled."""
    if _LINK_SECRET.search(text or ""):
        STATS["refused_notices"] = STATS.get("refused_notices", 0) + 1
        return False
    if not (enabled() and link()):
        return False
    try:
        asyncio.get_running_loop().create_task(notify_owner(text, buttons, idem=idem))
    except RuntimeError:  # no running loop (a sync caller outside the app): the owner sees it in Settings
        return False
    return True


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
        me = await bot_api("getMe", "owner")
        st["bot"] = {"username": (me.get("result") or {}).get("username")} if me.get("ok") else {"error": me.get("description")}
        wh = await bot_api("getWebhookInfo", "owner")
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
    me = await bot_api("getMe", actor)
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
    del sec  # the builtin reads it from the vault itself
    r = await bot_api("setWebhook", actor)
    if not r.get("ok"):
        raise HTTPException(502, "تعذر ضبط Webhook: " + str(r.get("description", ""))[:200])
    await bot_api("setMyCommands", actor)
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
    me = await bot_api("getMe", "owner")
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
        await bot_api("deleteWebhook", actor)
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
        want = vault.read("TELEGRAM_WEBHOOK_SECRET", "server:telegram", "webhook check") if enabled() else None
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
    try:  # stored (sealed) before Telegram is told "ok": a crash after this point loses nothing
        fresh = await tg_state.receive_update(_bot(), uid, "callback" if "callback_query" in upd else "message", upd)
    except tg_state.Unavailable:
        STATS["state_errors"] += 1
        raise HTTPException(503, "state store unavailable") from None  # Telegram retries later; nothing was done
    tg_state.crashpoint("inbox.after_receive")
    if not fresh:
        STATS["duplicates"] += 1
        return {"ok": True}
    STATS["received"] += 1
    background.add_task(process_update, tg_state.ukey(_bot(), uid))
    return {"ok": True}  # answer Telegram at once; the work happens after


async def _keep(renew, every: float):
    """While the work runs: its lease renewed every `every` seconds, so a live holder never looks dead. Stops when
    the lease is no longer ours (renew() False); a store outage is retried on the next beat."""
    while True:
        await asyncio.sleep(every)
        try:
            if not await renew():
                return
        except tg_state.Unavailable:
            STATS["state_errors"] += 1


def _keeping(renew) -> asyncio.Task:
    return asyncio.create_task(_keep(renew, max(0.05, tg_state.LEASE / 4)))


async def process_update(key: str) -> str | None:
    """Process one stored update under a lease (once at a time). Returns the final inbox status, or None if another
    worker holds a lease that has not expired / it is finished. Called by the webhook, the state loop and startup
    recovery alike; none of them takes a lease that is still held."""
    me = INSTANCE  # the holder, fixed for the whole lease
    try:
        got = await tg_state.lease_update(key, me)
    except tg_state.Unavailable:
        STATS["state_errors"] += 1
        return None
    if not got:
        return None
    keep = _keeping(lambda: tg_state.renew_update(key, me))
    try:
        return await _process_leased(key, got)
    finally:
        keep.cancel()


async def _process_leased(key: str, got: dict) -> str | None:
    if got.get("exhausted"):  # MAX_ATTEMPTS used up: given up, and the owner is told (never silently dropped)
        return await _give_up(key, got.get("error") or "attempts")
    if got["attempts"] > 1:
        STATS["replayed"] += 1
    if got.get("body") is None:  # the stored copy cannot be read (key changed, row damaged): retrying cannot help
        return await _give_up(key, "permanent: stored update unreadable")
    kind, reason = await _handle(key, got["body"])
    if kind == "done":
        try:
            await tg_state.finish_update(key, "done")
        except tg_state.Unavailable:
            STATS["state_errors"] += 1  # processed; re-processing it is idempotent
        return "done"
    outage = reason == STORE_DOWN  # the store itself: not the update's fault, does not use up an attempt
    if kind == "permanent" or (not outage and got["attempts"] >= tg_state.MAX_ATTEMPTS):
        return await _give_up(key, reason)
    try:  # transient (a dependency or the store, a bug a deploy may fix): kept whole and taken again later
        await tg_state.release_update(key, RETRY_AFTER * got["attempts"], error=reason, refund=outage)
    except tg_state.Unavailable:
        STATS["state_errors"] += 1  # the lease expires; the state loop takes it again
    return "received"


class Permanent(Exception):
    """An update that can never be processed (retrying cannot change the outcome)."""


STORE_DOWN = "state store unavailable"


async def _give_up(key: str, reason: str) -> str:
    """Final failure: the reason is recorded and the owner's notice is queued in the outbox BEFORE the stored update
    is marked failed and its sealed copy erased. If the notice cannot be stored, nothing is erased (retried later)."""
    STATS["update_failures"] += 1
    lk = link() if enabled() else None
    try:
        if lk:
            await send(lk["chat_id"], "تعذر علي معالجة رسالة منك بعد عدة محاولات، فتوقفت عن إعادة المحاولة. "
                                      "أعد إرسالها إن كانت ما زالت مطلوبة.", idem=f"{key}:failed")
        tg_state.crashpoint("inbox.after_failure_notice")
        await tg_state.fail_update(key, reason)
    except tg_state.Unavailable:
        STATS["state_errors"] += 1
        try:
            await tg_state.release_update(key, RETRY_AFTER)
        except tg_state.Unavailable:
            pass
        return "received"
    return "failed"


def _where(e: BaseException) -> str:
    tb = e.__traceback__
    while tb and tb.tb_next:
        tb = tb.tb_next
    # the type and the code line only: an exception message could quote the owner's text
    return f"{type(e).__name__}@{tb.tb_lineno if tb else '?'}"


async def _handle(key: str | None, upd: dict) -> tuple[str, str | None]:
    """("done" | "transient" | "permanent", reason). Store outages, network errors and unexpected exceptions are
    transient (retried up to MAX_ATTEMPTS, the stored update kept); Permanent is final at once."""
    tok, toks = UPDATE.set(key), _scope(key)
    try:
        if "callback_query" in upd:
            await _on_callback(upd["callback_query"])
        elif "message" in upd:
            await _on_message(upd["message"])
        return "done", None
    except tg_state.Unavailable:
        STATS["state_errors"] += 1
        return "transient", STORE_DOWN
    except Permanent as e:
        STATS["update_errors"] += 1
        return "permanent", "permanent: " + _where(e)
    except Exception as e:  # noqa: BLE001 - one bad update must not break the bot
        STATS["update_errors"] += 1
        LOG.warning("telegram update failed: %s", _where(e))
        return "transient", _where(e)
    finally:
        UPDATE.reset(tok)
        _unscope(toks)


async def handle_update(upd: dict) -> None:
    """Process an update that is not in the inbox (tests, internal callers): same handlers, no durability."""
    uid = upd.get("update_id")
    if isinstance(uid, int):
        k = tg_state.ukey(_bot(), uid)
        try:
            if await tg_state.receive_update(_bot(), uid, "callback" if "callback_query" in upd else "message", upd) \
                    or (await tg_state.get_update(k) or {}).get("status") in ("received", "processing"):
                await process_update(k)
                return
        except tg_state.Unavailable:
            STATS["state_errors"] += 1
            return
        STATS["duplicates"] += 1
        return
    await _handle(None, upd)


async def _route(compute) -> dict:
    """What the update being processed is, recorded the first time: a re-processing follows the same route."""
    r = compute()
    key = UPDATE.get()
    if not key:
        return r
    return await tg_state.set_route(key, r)


# ------------------------------------------------------------------ replies (outbox)
def _idem() -> str | None:
    base, seq = _BASE.get(), _SEQ.get()
    if not base or seq is None:
        return None
    seq[0] += 1
    return f"{base}:r{seq[0]}"


def _scope(base: str | None):
    """Messages sent from here on are keyed by `base` (an inbox update, or a run event) and their position."""
    return _BASE.set(base), _SEQ.set([0] if base else None)


def _unscope(toks) -> None:
    _BASE.reset(toks[0])
    _SEQ.reset(toks[1])


async def say(cid: int, text: str, buttons: list | None = None, idem: str | None = None) -> dict:
    """A message in a conversation. Its outbox key is given, or derived from what is being processed: the update
    (a re-processed update repeats no reply already sent) or the run event (a second watcher or recovery repeats
    nothing). If it cannot be stored it is not sent: Unavailable propagates and the caller's work is retried."""
    return await send(cid, text, buttons, idem=idem or _idem())


def _parts(text: str) -> list[str]:
    return [text[i:i + MSG_LIMIT] for i in range(0, max(1, len(text)), MSG_LIMIT)][:6] or [""]


# ------------------------------------------------------------------ the owner channel through the gateway (F3)
# Every Bot API call runs as a registered owner-action builtin through app/admin.py run_owner_effect (the registry
# tier, tool_contract.run with the recipient POLICY below, the usage line, the receipt verified by the gateway, an audit
# line): telegram_owner_send (one outbox row to the owner), telegram_owner_chat (delete the owner's message holding a
# secret, acknowledge his button), telegram_bot_admin (the bot's configuration from the owner's settings). `call` is
# the transport only; it is reached only from the three builtins below (tests/test_owner_effects_gateway.py).
SEND_TOOL, CHAT_TOOL, BOT_TOOL = "telegram_owner_send", "telegram_owner_chat", "telegram_bot_admin"


def _recipient_class(chat_id, lk: dict | None) -> str:
    if lk and chat_id == lk.get("chat_id"):
        return "owner_chat"
    if INBOUND_CHAT.get() is not None and chat_id == INBOUND_CHAT.get():
        return "inbound_private"
    return "owner_id"


def send_policy(args: dict) -> str:
    """tool_contract.POLICIES: telegram_owner_send. Owner-only recipients (_recipient_ok), decided by the contract."""
    return "" if _recipient_ok(args.get("chat_id"), link() if enabled() else None) else "recipient_not_owner"


def chat_policy(args: dict) -> str:
    """tool_contract.POLICIES: telegram_owner_chat. Only the linked owner chat; a message id / callback id is given."""
    lk = link() if enabled() else None
    if not lk or args.get("chat_id") != lk.get("chat_id"):
        return "recipient_not_owner"
    if args.get("method") == "deleteMessage" and not isinstance(args.get("message_id"), int):
        return "message_required"
    if args.get("method") == "answerCallbackQuery" and not args.get("callback_query_id"):
        return "callback_required"
    return ""


def bot_admin_policy(args: dict) -> str:
    """tool_contract.POLICIES: telegram_bot_admin. A configured bot; the webhook only to this server over https."""
    if not enabled():
        return "not_configured"
    if args.get("method") == "setWebhook" and \
            not (os.environ.get("AGOS_PUBLIC_URL") or "").rstrip("/").startswith("https://"):
        return "no_tls"
    return ""


def _receipt(tool: str, ok: bool, **facts) -> str:
    from .admin import OWNER_EFFECT_SCHEMA  # noqa: PLC0415
    return json.dumps({"schema": OWNER_EFFECT_SCHEMA, "tool": tool, "ok": ok, **facts}, ensure_ascii=False,
                      sort_keys=True, default=str)


def _not_admitted(tool: str) -> str:
    from . import tool_contract  # noqa: PLC0415
    return (f"{tool_contract.ERROR_MARK}: {tool} يُشغَّل فقط عبر سجل الأدوات وعقدها؛ لم يُرسل شيء إلى Telegram. "
            "[403|gateway:not_admitted]")


def _answer(r: dict | None) -> dict | None:
    """What a receipt keeps of Telegram's answer: never a message text."""
    if r is None:
        return None
    res = r.get("result")
    mid = res.get("message_id") if isinstance(res, dict) else None
    return {"ok": r.get("ok"), "description": str(r.get("description") or "")[:200], "message_id": mid,
            "result_true": res is True}


async def send_effect(spec: dict) -> str:
    """The telegram_owner_send builtin (app/tools.py): one outbox row, under a lease, to the chat the policy admitted.
    The leased row must be for that very chat (else it is cancelled, nothing is sent)."""
    from . import tool_contract  # noqa: PLC0415
    if tool_contract.GATEWAY.get() != SEND_TOOL:
        return _not_admitted(SEND_TOOL)
    key, chat, retry = str(spec.get("key") or ""), spec.get("chat_id"), bool(spec.get("retry"))
    me = INSTANCE  # the holder, fixed for the whole lease
    try:
        it = await tg_state.lease_out(key, me)
    except tg_state.Unavailable:
        STATS["state_errors"] += 1
        it = False
    if not it:
        return _receipt(SEND_TOOL, False, key=key[:120], leased=False, answer=None,
                        state="unavailable" if it is False else "not_due")
    if it.get("chat_id") != chat:  # the row is not the one the policy admitted: never sent
        STATS["refused_recipient"] = STATS.get("refused_recipient", 0) + 1
        await tg_state.out_cancel(key, it["rev"], "recipient_not_owner")
        return _receipt(SEND_TOOL, False, key=key[:120], leased=True,
                        answer={"ok": False, "description": "recipient_not_owner"})
    tg_state.crashpoint("outbox.before_send")
    cur = {"rev": it["rev"]}  # the version the lease is renewed on (each confirmed part makes a new one)
    keep = _keeping(lambda: tg_state.renew_out(key, cur["rev"], me))
    try:
        r = await _send_leased(key, it, retry, cur)
    finally:
        keep.cancel()
    return _receipt(SEND_TOOL, bool(r and r.get("ok") is True), key=key[:120], leased=True,
                    recipient=_recipient_class(chat, link() if enabled() else None), answer=_answer(r))


async def chat_effect(spec: dict) -> str:
    """The telegram_owner_chat builtin (app/tools.py): deleteMessage / answerCallbackQuery in the owner's chat."""
    from . import tool_contract  # noqa: PLC0415
    if tool_contract.GATEWAY.get() != CHAT_TOOL:
        return _not_admitted(CHAT_TOOL)
    m = spec.get("method")
    if m == "deleteMessage":
        r = await call("deleteMessage", {"chat_id": spec["chat_id"], "message_id": spec["message_id"]})
    else:
        r = await call("answerCallbackQuery", {"callback_query_id": spec["callback_query_id"]})
    return _receipt(CHAT_TOOL, r.get("ok") is True, method=m, answer=_answer(r))


async def bot_admin_effect(spec: dict) -> str:
    """The telegram_bot_admin builtin (app/tools.py): the bot's own configuration. Every payload is built here (the
    webhook URL from AGOS_PUBLIC_URL, its secret from the vault): no caller supplies one."""
    from . import tool_contract  # noqa: PLC0415
    if tool_contract.GATEWAY.get() != BOT_TOOL:
        return _not_admitted(BOT_TOOL)
    m = spec.get("method")
    if m == "setWebhook":
        base = (os.environ.get("AGOS_PUBLIC_URL") or "").rstrip("/")
        try:
            sec = vault.read("TELEGRAM_WEBHOOK_SECRET", "server:telegram", "set webhook")
        except vault.VaultError:
            sec = None
        r = await call("setWebhook", {"url": base + "/api/telegram/webhook", "secret_token": sec or "",
                                      "allowed_updates": ["message", "callback_query"], "drop_pending_updates": True})
        del sec
    elif m == "setMyCommands":
        r = await call("setMyCommands", {"commands": [{"command": c, "description": d} for c, d in COMMANDS]})
    elif m == "deleteWebhook":
        r = await call("deleteWebhook", {"drop_pending_updates": True})
    else:
        r = await call(m)
    res = r.get("result") if isinstance(r.get("result"), dict) else {}
    keep = {"getMe": ("username",), "getWebhookInfo": ("url", "pending_update_count", "last_error_message",
                                                       "last_error_date")}.get(m, ())
    pub = {k: res.get(k) for k in keep if k in res}
    if "url" in pub:
        pub["url"] = bool(pub["url"])
    return _receipt(BOT_TOOL, r.get("ok") is True, method=m,
                    answer={"ok": r.get("ok"), "description": str(r.get("description") or "")[:200], "result": pub})


def _refusal(res: dict) -> dict:
    return {"ok": False, "description": (res.get("code") or "refused").split(":", 1)[-1]}


async def _send_out(key: str, retry: bool = True) -> dict | None:
    """Send one outbox message under a lease, through the telegram_owner_send builtin. Recorded "sent" only with
    Telegram's ok in hand; anything else is a retry (backoff) and, after OUT_MAX_ATTEMPTS, "dead" (kept, counted in
    /health). A long message is sent part by part, each confirmed part recorded before the next: a retry continues
    after the last confirmed part. A row the recipient policy refuses is cancelled (never sent)."""
    from . import admin  # noqa: PLC0415
    try:
        chat = await tg_state.out_chat(key)
    except tg_state.Unavailable:
        STATS["state_errors"] += 1
        return None
    if chat is None:
        return None
    res = await admin.run_owner_effect(SEND_TOOL, {"key": key, "chat_id": chat, "retry": bool(retry)}, "telegram",
                                       task=SEND_TOOL, chain=key)
    if res["status"] != "ok":
        if res.get("code") == "policy:recipient_not_owner":
            STATS["refused_recipient"] = STATS.get("refused_recipient", 0) + 1
            try:
                it = await tg_state.lease_out(key, INSTANCE)
                if it:
                    await tg_state.out_cancel(key, it["rev"], "recipient_not_owner")
            except tg_state.Unavailable:
                STATS["state_errors"] += 1
        return _refusal(res)
    a = res["receipt"].get("answer")
    if a is None:
        return None
    return {"ok": a.get("ok"), "description": a.get("description") or "",
            "result": {"message_id": a.get("message_id")}}


async def chat_action(method: str, chat_id: int, **kw) -> dict:
    """deleteMessage / answerCallbackQuery in the owner's chat, through the telegram_owner_chat builtin."""
    from . import admin  # noqa: PLC0415
    args = {"method": method, "chat_id": chat_id, **{k: v for k, v in kw.items() if v is not None}}
    res = await admin.run_owner_effect(CHAT_TOOL, args, "telegram", task=CHAT_TOOL, chain=f"{chat_id}")
    if res["status"] != "ok":
        return _refusal(res)
    a = res["receipt"].get("answer") or {}
    return {"ok": a.get("ok"), "description": a.get("description") or "", "result": True if a.get("result_true")
            else None}


async def bot_api(method: str, actor: str) -> dict:
    """The bot's configuration call `method`, through the telegram_bot_admin builtin (owner endpoints only)."""
    from . import admin  # noqa: PLC0415
    res = await admin.run_owner_effect(BOT_TOOL, {"method": method, "actor": (actor or "owner")[:40]}, actor,
                                       task=BOT_TOOL, chain=method)
    if res["status"] != "ok":
        return _refusal(res)
    a = res["receipt"].get("answer") or {}
    return {"ok": a.get("ok"), "description": a.get("description") or "", "result": a.get("result") or {}}


async def _send_leased(key: str, it: dict, retry: bool, cur: dict) -> dict | None:
    c = it["content"] or {}
    rev = it["rev"]
    try:
        if not _recipient_ok(it.get("chat_id"), link() if enabled() else None):  # F3: the last check before Telegram
            STATS["refused_recipient"] = STATS.get("refused_recipient", 0) + 1
            await tg_state.out_cancel(key, rev, "recipient_not_owner")
            return {"ok": False, "description": "recipient_not_owner"}
        if it["method"] == "sendDocument":
            r = await _send_doc(it["chat_id"], c)
        else:
            r, rev = await _send_parts(key, it, c.get("text") or "", c.get("buttons"), cur)
        if rev is None:
            return r  # the lease was lost (another sender took over): nothing more is recorded here
        tg_state.crashpoint("outbox.after_send")
        if r.get("ok") is True:
            STATS["sent"] += 1
            await tg_state.out_sent(key, rev, {"message_id": (r.get("result") or {}).get("message_id")
                                               if isinstance(r.get("result"), dict) else None})
        elif not retry:
            await tg_state.out_cancel(key, rev, str(r.get("description") or "not ok"))
        else:
            STATS["outbox_retries"] += 1
            await tg_state.out_failed(key, rev, str(r.get("description") or "not ok"), it["attempts"])
        if it.get("run_id"):
            await _maybe_delivered(it["run_id"])
    except tg_state.Unavailable:
        STATS["state_errors"] += 1  # the lease expires and the message is retried (at least once)
        return None
    return r


async def _send_parts(key: str, it: dict, text: str, buttons: list | None,
                      cur: dict | None = None) -> tuple[dict, str | None]:
    """The parts not yet confirmed, in order. Stops at the first part Telegram did not accept. Returns Telegram's
    last answer and the row version to record the outcome on (None: the lease was lost)."""
    parts, rev, out = _parts(text), it["rev"], {}
    for n in range(min(it.get("parts_done") or 0, len(parts) - 1), len(parts)):
        p = {"chat_id": it["chat_id"], "text": parts[n], "disable_web_page_preview": True}
        if buttons and n == len(parts) - 1:
            p["reply_markup"] = {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in buttons]}
        out = await call("sendMessage", p)
        if out.get("ok") is not True:
            return out, rev
        if n < len(parts) - 1:
            tg_state.crashpoint("outbox.after_part")
            mid = (out.get("result") or {}).get("message_id") if isinstance(out.get("result"), dict) else None
            rev = await tg_state.out_part(key, rev, n + 1, mid)
            if cur is not None and rev is not None:
                cur["rev"] = rev
            if rev is None:
                return out, None
    return out, rev


async def flush_outbox() -> int:
    n = 0
    for row in await tg_state.due_outbox():
        r = await _send_out(row["key"])
        n += bool(r and r.get("ok") is True)
    return n


def _is_owner(lk: dict | None, chat: dict, user: dict) -> bool:
    return bool(lk) and chat.get("type") == "private" and chat.get("id") == lk.get("chat_id") and user.get("id") == lk.get("user_id")


async def _on_message(m: dict) -> None:
    chat, user, text = m.get("chat") or {}, m.get("from") or {}, (m.get("text") or "").strip()
    if chat.get("type") != "private":
        return
    tok = INBOUND_CHAT.set(chat.get("id"))
    try:
        await _on_private_message(m, chat, user, text)
    finally:
        INBOUND_CHAT.reset(tok)


async def _on_private_message(m: dict, chat: dict, user: dict, text: str) -> None:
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
            await say(chat["id"], "أهلًا بك. هذا البوت مربوط بحسابك في AGOS.\n"
                                   "ستصلك هنا رموز الدخول، وتقدّم المهام، والأسئلة، وطلبات الموافقة.\n\n" + HELP)
            return
        code = text[len("/start"):].strip().upper() if text.startswith("/start") else ""
        pr = None
        if code:
            try:  # the code is looked up by its hash and can be used once (atomic), even after a restart
                pr = await tg_state.consume_pair(hashlib.sha256(code.encode()).hexdigest(), by=UPDATE.get())
            except tg_state.Unavailable:
                if UPDATE.get():
                    raise  # the stored update is processed again when the store is back
                STATS["state_errors"] += 1
                await say(chat["id"], STATE_DOWN)
                return
        if pr:
            new = {"chat_id": chat["id"], "user_id": user.get("id"), "username": user.get("username") or user.get("first_name", ""),
                   "owner": pr["owner"], "memory_space": (pr.get("payload") or {}).get("memory_space"), "provider": "auto",
                   "approve_plan": False, "at": int(time.time())}
            _save_link(new)
            await say(chat["id"], "تم الربط. أنا AGOS، وهذه محادثتك الخاصة معي.\n\n" + HELP)
            return
        STATS["rejected"] += 1
        if text.startswith("/start"):
            await say(chat["id"], "هذا البوت خاص بمالكه. للربط أنشئ رمزًا من إعدادات AGOS ثم أرسله هنا.")
        return
    cid = chat["id"]
    try:
        pend = await _pending(cid, lk)
    except tg_state.Unavailable:  # unknown conversation state: never guess (a reply must not become a task)
        if UPDATE.get():
            raise  # stored: processed again when the store is back, the owner does not resend it
        STATS["state_errors"] += 1
        await say(cid, STATE_DOWN)
        return

    def compute() -> dict:
        if pend and pend["kind"] == "secret" and text and not text.startswith("/"):
            return {"r": "secret", "name": pend["name"], "ask": pend.get("ask"), "rev": pend.get("rev")}
        if text.startswith("/"):
            return {"r": "command"}
        if pend and pend["kind"] == "clarify" and text:
            left = [q["key"] for q in pend["questions"] if q["key"] not in (pend.get("answers") or {})]
            return {"r": "clarify", "run": pend.get("run"), "qkey": left[0] if left else None}
        if pend and pend["kind"] == "ask" and text:
            return {"r": "ask", "qid": pend["qid"], "rev": pend.get("rev")}
        return {"r": "task"} if text else {"r": "none"}
    route = await _route(compute)
    r = route["r"]
    if r == "secret":
        await _secret_answer(cid, lk, m, text, route)
        return
    if text and not text.startswith("/"):
        from . import sensitive
        found = sensitive.detect(text, expect_otp=bool(pend and pend["kind"] == "otp"))
        if found:  # a password / key / code never becomes a task, a prompt or a log line
            await _store_sensitive(cid, m, found)
            return
    if r == "command":
        await _command(cid, lk, text)
    elif r == "clarify":
        await _clarify_answer(cid, lk, route, text)
    elif r == "ask":
        await _record_answer(cid, lk, route["qid"], text, pointer_rev=route.get("rev"))
    elif r == "task":
        await start_task(cid, lk, text)


async def _secret_answer(cid: int, lk: dict, m: dict, text: str, route: dict) -> None:
    """The value goes to the vault, the message leaves the chat; then (if an agent asked) the answer is saved, and
    only then is the chat's pending pointer closed. Each step is safe to repeat."""
    await chat_action("deleteMessage", cid, message_id=m.get("message_id"))  # the value leaves the chat
    try:
        d = vault.put(route["name"], text, "telegram")
    except vault.VaultError as e:
        await say(cid, f"تعذر حفظ {route['name']}: {e}")
        return
    STATS["secrets_stored"] += 1
    tg_state.crashpoint("secret.after_vault")
    if route.get("ask"):  # an agent asked for this: it gets the name, never the value
        await _record_answer(cid, lk, route["ask"], None, vault_name=route["name"], pointer_rev=route.get("rev"),
                             confirm=f"حُفظ {route['name']} في الخزنة (البصمة {d['fingerprint']}). حذفتُ رسالتك "
                                     "من المحادثة، ولا تظهر القيمة في أي سجل.")
        return
    await _close_pending(cid, lk, {"rev": route.get("rev")}, "answered")
    await say(cid, f"حُفظ {route['name']} في الخزنة (البصمة {d['fingerprint']}). حذفتُ رسالتك من المحادثة، ولا تظهر القيمة في أي سجل.")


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
        if a and a.get("status") == "answered":  # answered (web, or this update before a crash): the pointer follows
            p["closed_as"] = "answered"
    if not alive:
        await tg_state.close_pending(cid, lk["owner"], p["rev"], p.get("closed_as", "closed"))
        return None
    return p


async def _close_pending(cid: int, lk: dict, p: dict, status: str) -> None:
    """Close the chat's pointer, only the version that was read (rev): a newer question is never closed by it."""
    if not p.get("rev"):
        return
    try:
        await tg_state.close_pending(cid, lk["owner"], p.get("rev"), status)
    except tg_state.Unavailable:  # the question row is the truth; a stale pointer is closed on the next read
        STATS["state_errors"] += 1


async def _record_answer(cid: int, lk: dict, qid: str, text: str | None, vault_name: str | None = None,
                         pointer_rev: str | None = None, confirm: str | None = None) -> bool:
    """1) save the answer (question row, tagged with this update), 2) close the chat's pointer, 3) wake the waiting
    agent, 4) tell the owner. Re-processing the same update after a crash at any step completes the rest."""
    by = UPDATE.get()
    try:
        ok = await tg_state.answer_ask(qid, lk["owner"], text, vault_name=vault_name, by=by)
    except tg_state.Unavailable:
        if by:
            raise  # nothing saved yet; the stored update is processed again
        STATS["state_errors"] += 1
        await say(cid, "لم أستطع حفظ إجابتك الآن، فلم أرسلها إلى الفريق. أعد إرسالها بعد قليل.")
        return False
    tg_state.crashpoint("answer.after_save")
    if not ok:
        await _close_pending(cid, lk, {"rev": pointer_rev}, "closed")
        await say(cid, "هذا السؤال أُجيب عنه أو انتهت مهلته؛ لم أعدّ رسالتك إجابة ولا مهمة جديدة.")
        return False
    await _close_pending(cid, lk, {"rev": pointer_rev}, "answered")
    tg_state.crashpoint("answer.after_close")
    a = await tg_state.get_ask(qid, lk["owner"])
    reply = _answer_text(text, vault_name)
    fut = _WAITERS.get(qid)
    if confirm:
        await say(cid, confirm)
    if fut and not fut.done():
        fut.set_result(reply)
        tg_state.crashpoint("answer.after_wake")
        if text is not None:
            await say(cid, "وصلت إجابتك، ويكمل الفريق العمل.")
    elif fut is None:
        rid = (a or {}).get("run", "")
        await say(cid, f"حفظتُ إجابتك. المهمة {rid} ليست قيد التشغيل الآن (توقفت بإعادة تشغيل الخادم)، "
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
        await say(cid, HELP)
    elif cmd == "/new":
        if not arg:
            await say(cid, "اكتب نص المهمة بعد /new، أو أرسله مباشرة دون أمر.")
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
        await say(cid, "\n".join(lines[:8]) or "لا توجد مهام بعد.")
    elif cmd == "/status":
        from . import providers, resumer
        running = [r for r in main.RUNS.values() if r.status == "running"]
        await say(cid, f"AGOS يعمل. مهام جارية الآن: {len(running)}.\nمزودو النماذج: {', '.join(providers.names()) or 'لا شيء'}\n"
                        f"الاستئناف التلقائي: {'مفعّل' if resumer.enabled() else 'غير مفعّل'}\n"
                        f"مصدر النماذج لمهام Telegram: {lk.get('provider', 'auto')}")
    elif cmd == "/cancel":
        run = main.RUNS.get(arg)
        t = main.TASKS.get(arg)
        if not run or run.owner != lk["owner"] or not t:
            await say(cid, "لا توجد مهمة جارية بهذا المعرف.")
        else:
            t.cancel()
            await say(cid, f"أوقفتُ المهمة {arg}. عملها المنجز محفوظ ويمكن استكماله بـ /resume {arg}.")
    elif cmd == "/resume":
        await resume_task(cid, lk, arg)
    elif cmd == "/requests":
        await _send_requests(cid)
    elif cmd == "/secret":
        name = arg.upper()
        if not SECRET_NAME.match(name) or name in PROTECTED:
            await say(cid, "اكتب اسمًا بالأحرف الإنجليزية الكبيرة، مثل: /secret GROQ_API_KEY")
        else:
            try:
                await tg_state.set_pending(cid, lk["owner"], {"kind": "secret", "name": name}, PAIR_TTL)
            except tg_state.Unavailable:
                STATS["state_errors"] += 1
                await say(cid, STATE_DOWN)
                return
            await say(cid, f"أرسل الآن قيمة {name} في رسالة واحدة. سأحفظها مشفرة وأحذف رسالتك من المحادثة.")
    elif cmd == "/secrets":
        items = vault.listing()
        await say(cid, "\n".join(f"{s['name']} — {s['fingerprint']}" for s in items) or "الخزنة فارغة.")
    elif cmd == "/mode":
        if arg not in ("auto", "free"):
            await say(cid, "استخدم /mode auto (كل المزودين المجانيين) أو /mode free (Pollinations فقط).")
        else:
            lk["provider"] = arg
            _save_link(lk)
            await say(cid, f"مصدر النماذج لمهام Telegram: {arg}.")
    else:
        await say(cid, "أمر غير معروف.\n\n" + HELP)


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
    r = await chat_action("deleteMessage", cid, message_id=m.get("message_id"))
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
    await say(cid, "\n".join(lines))


def _run_id_for(kind: str) -> str | None:
    """The id of the run this update starts: derived from the update, so processing it again names the same run."""
    key = UPDATE.get()
    return hashlib.sha256(f"{key}|{kind}".encode()).hexdigest()[:12] if key else None


# Lifecycle of a Telegram-started run (the watch row is its recovery record):
#   registered (intent sealed in the row) -> claimed by the run's task: running (holder = this process)
#   -> first save of the run record -> "executing" recorded in the watch row -> the run executes.
# A process that dies after the claim and before "executing" leaves a run that did nothing durable: recovery starts
# it again from the intent, under the same run id (claim_relaunch: one recovering process wins). After "executing"
# it is never started again automatically: the owner is told, truthfully, whether its record was saved.
MAX_RELAUNCHES = 2


async def _launch_once(cid: int, lk: dict, kind: str, make, intent: dict | None = None):
    """Start at most one run for the update being processed. The watch row (where the result goes, and what to
    start) is written first; the run claims it (registered -> running) inside its own task before any step.
    Returns (run, state): "started", "duplicate" (an earlier attempt started it), or raises Unavailable (nothing
    started; retried)."""
    from . import main
    rid = _run_id_for(kind)
    if rid is None:  # not from a stored update (direct internal call): no recovery record to key it on
        return await make(None, None, None), "started"
    if rid in main.RUNS:
        return main.RUNS[rid], "duplicate"
    w = await tg_state.get_watch(rid)
    if w and w["status"] != "registered":
        return None, "duplicate"  # started by an earlier attempt (that process died: reconciled from the watch row)
    await tg_state.register_watch(rid, lk["owner"], cid, True, origin=UPDATE.get(), intent=intent)
    tg_state.crashpoint("launch.after_register")
    fut = asyncio.get_running_loop().create_future()
    here = asyncio.current_task()

    async def gate(run) -> bool:
        if asyncio.current_task() is not here:  # the run's own task: its messages are not replies to this update
            UPDATE.set(None)
            _scope(None)
        try:
            ok = await tg_state.start_watch(run.id, INSTANCE)
        except tg_state.Unavailable:
            ok = None
        if ok:
            tg_state.crashpoint("launch.after_claim")
        if not fut.done():
            fut.set_result(ok)
        return bool(ok)
    run = await make(rid, gate, _on_start)
    try:  # the gate is the first thing the run's task does
        res = await asyncio.wait_for(asyncio.shield(fut), 30)
    except asyncio.TimeoutError:
        res = None  # if it starts later it owns the watch row, and a retry of this update sees it as started
    tg_state.crashpoint("launch.after_gate")
    if res is None:
        raise tg_state.Unavailable("watch row could not be claimed")
    if res is False:
        return None, "duplicate"
    STATS["runs_started"] += 1
    return run, "started"


async def _on_start(run, saved: bool) -> bool:
    """main.launch on_start: after the run's first save, before its first step. "executing" is recorded in the watch
    row (with whether the run record was saved); if it cannot be, the run does not execute (recovery starts it)."""
    tg_state.crashpoint("launch.after_first_save")
    try:
        # only the holder of the claim may execute: if its lease expired and another process took the run over
        # (relaunch), this one stops here and the other one runs it
        ok = await tg_state.mark_executing(run.id, INSTANCE, bool(saved))
    except tg_state.Unavailable:
        STATS["state_errors"] += 1
        return False
    tg_state.crashpoint("launch.after_executing")
    return ok


def _maker(lk: dict, intent: dict):
    """How to start what `intent` says (a new task, or the resumption of a stopped run). The same function serves
    the first start and a recovery start, so both start the same thing."""
    from . import main
    cfg = _cfg(lk)
    if intent["kind"] == "task":
        req = main.RunRequest(goal=intent["goal"][:20000], memory_space=intent.get("memory_space"),
                              approve_plan=bool(intent.get("approve_plan")))

        async def make(rid, gate, on_start):
            return await main.launch(req, lk["owner"], cfg, source="telegram", run_id=rid, gate=gate,
                                     on_start=on_start)
        return make

    async def make(rid, gate, on_start):
        prior = await main._resumable(intent["from"], lk["owner"])
        return await main.launch(main.RunRequest(goal=prior["goal"], resume_from=intent["from"],
                                                 memory_space=lk.get("memory_space")),
                                 lk["owner"], cfg, prior=prior, source="telegram", run_id=rid, gate=gate,
                                 on_start=on_start)
    return make


async def start_task(cid: int, lk: dict, goal: str):
    from . import main
    if main._running() >= main.MAX_CONCURRENT_RUNS:
        await say(cid, "الخادم مشغول بمهام أخرى الآن؛ أرسل المهمة بعد قليل.")
        return None
    intent = {"kind": "task", "goal": goal[:20000], "memory_space": lk.get("memory_space"),
              "approve_plan": bool(lk.get("approve_plan"))}
    try:
        make = _maker(lk, intent)
    except Exception as e:  # noqa: BLE001
        await say(cid, f"لا يمكن البدء: {e}")
        return None
    run, state = await _launch_once(cid, lk, "task", make, intent)
    if UPDATE.get():
        try:
            await tg_state.note_update(UPDATE.get(), _run_id_for("task"))
        except tg_state.Unavailable:
            STATS["state_errors"] += 1
    rid = run.id if run else _run_id_for("task")
    await say(cid, f"استلمتُ المهمة ({rid}). أبدأ بالتحليل والتخطيط، وسأرسل لك التقدم هنا.")
    return run


async def resume_task(cid: int, lk: dict, run_id: str):
    from . import main
    try:
        await main._resumable(run_id, lk["owner"])  # checked before anything is registered
        intent = {"kind": "resume", "from": run_id}
        run, state = await _launch_once(cid, lk, f"resume:{run_id}", _maker(lk, intent), intent)
    except tg_state.Unavailable:
        raise
    except HTTPException as e:
        if UPDATE.get() and _run_id_for(f"resume:{run_id}") and (e.status_code == 409):
            w = await tg_state.get_watch(_run_id_for(f"resume:{run_id}"))
            if w and w["status"] != "registered":  # this same button press already resumed it
                await say(cid, f"أستكمل {run_id} من حيث توقفت، في المهمة الجديدة {w['run_id']}. لن يُعاد العمل المنجز.")
                return None
        await say(cid, f"لا يمكن الاستكمال: {e.detail}")
        return None
    except Exception as e:  # noqa: BLE001
        await say(cid, f"لا يمكن الاستكمال: {e}")
        return None
    rid = run.id if run else _run_id_for(f"resume:{run_id}")
    await say(cid, f"أستكمل {run_id} من حيث توقفت، في المهمة الجديدة {rid}. لن يُعاد العمل المنجز.")
    return run


def on_launch(run, source: str) -> None:
    """main.LAUNCH_HOOKS: follow every run of the linked owner (web runs only report waits and the end)."""
    lk = link() if enabled() else None
    if not lk or run.owner != lk.get("owner") or run.id in _WATCH:
        return
    _WATCH[run.id] = asyncio.create_task(_watch(run, lk, verbose=source in ("telegram", "auto_resume")))


WATCH_RETRIES = 30  # an event whose messages cannot be stored is retried this many times (STATE_TICK apart)


async def _watch(run, lk: dict, verbose: bool) -> None:
    cid = lk["chat_id"]
    UPDATE.set(None)  # this task's messages are not replies to the update that may have started the run
    _scope(None)
    q = run.subscribe()
    try:
        try:  # the durable side (Telegram runs: written before the run started; web runs: now)
            await tg_state.watch(run.id, lk["owner"], cid, verbose, holder=INSTANCE)
        except tg_state.Unavailable:
            STATS["state_errors"] += 1
        for ev in list(run.events):
            await _report_durably(run, lk, ev, verbose)
        while True:
            ev = await q.get()
            await _report_durably(run, lk, ev, verbose)
            if ev["type"] in ("run_finished",):
                return
    finally:
        run.unsubscribe(q)
        _WATCH.pop(run.id, None)


async def _report_durably(run, lk: dict, ev: dict, verbose: bool) -> None:
    """One run event to the owner. Its messages are keyed by the run, the event and their position in it (a second
    watcher or a retry repeats none of them). Nothing is sent unless it is stored first: while the store is down the
    event is retried; the final result is also queued by the state loop from the watch row."""
    toks = _scope(f"ev:{run.id}:a{getattr(run, 'tg_attempt', 0)}:{ev.get('seq', ev.get('type'))}")
    try:
        for n in range(WATCH_RETRIES):
            try:
                await _report(run, lk, ev, verbose)
                return
            except tg_state.Unavailable:
                STATS["state_errors"] += 1
                _SEQ.get()[0] = 0  # the same messages, under the same keys
                await asyncio.sleep(STATE_TICK)
    finally:
        _unscope(toks)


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
        await say(cid, f"عادت حصة النموذج، فاستأنفتُ المهمة تلقائيًا ({rid}): {run.goal[:120]}")
    elif t == "plan" and ev.get("scope") == "root" and verbose:
        lines = [f"- {x['id']}: {x['title']}" for x in ev.get("tasks") or []]
        await say(cid, f"الخطة ({rid}):\n{ev.get('summary', '')}\n\n" + "\n".join(lines))
    elif t == "plan_awaiting_approval":
        await _plan_waiting(run, lk)
    elif t == "plan_decision":
        if ev.get("persisted") is False:
            return  # the run did not save it: the saved decision stays "decided" and is applied on resume
        try:
            src = (getattr(run, "plan_decision", None) or {}).get("restored_from")
            if src:
                await tg_state.mark_applied("plan", src, rid)
            own = await tg_state.get_plan(rid, lk["owner"])
            if own and own.get("status") == "decided":
                await tg_state.mark_applied("plan", rid, rid)
            else:  # decided elsewhere (web) or timed out: the open row is closed with what happened
                await tg_state.close_plan(rid, "closed", {k: ev.get(k) for k in ("action", "dropped", "note")})
        except tg_state.Unavailable:
            STATS["state_errors"] += 1
    elif t == "clarification_needed":
        qs = [x for x in ev.get("questions") or [] if x.get("key")]
        if qs:
            await _clarify_waiting(run, lk, qs, ev.get("blocking") or [])
    elif t in ("clarification_answered", "clarification_timeout"):
        try:
            if t == "clarification_answered" and ev.get("persisted") is not False:
                src = (getattr(run, "clarification", None) or {}).get("restored_from")
                await tg_state.mark_applied("clarify", src or rid, rid)
            p = await tg_state.get_pending(cid, lk["owner"])
            if p and p.get("kind") == "clarify" and p.get("run") == rid:
                await tg_state.close_pending(cid, lk["owner"], p["rev"], "closed")
        except tg_state.Unavailable:
            STATS["state_errors"] += 1
    elif t == "task_finished" and verbose and not str(ev.get("task", "")).count("."):
        task = run.tasks.get(ev.get("task")) or {}
        word = "أُنجزت" if ev.get("status") == "done" else "لم تنجح"
        await say(cid, f"{word} المهمة الفرعية {ev.get('task')}: {task.get('title', '')}")
    elif t == "provider_switched":
        await say(cid, f"انتقلتُ إلى مزود نماذج مجاني آخر ({ev.get('to')}) لأن السابق توقف ({ev.get('reason')}). العمل مستمر.")
    elif t == "owner_question":
        pass  # sent by ask() itself, with its own pending state
    elif t == "run_paused":
        when = ev.get("resume_after")
        at = time.strftime("%Y-%m-%d %H:%M", time.gmtime(when + 3 * 3600)) + " بتوقيت الرياض" if when else "عند عودة المزود"
        await say(cid, f"توقفت المهمة {rid} مؤقتًا: {ev.get('message', '')[:300]}\nكل العمل محفوظ. الاستئناف المتوقع: {at}.",
                   [[("استكمل الآن", f"rs:{rid}")]])
    elif t == "run_finished":
        await _deliver(run, cid)


async def _deliver(run, cid: int) -> None:
    """Queue the result (outbox rows keyed by the run: a second watcher or recovery queues nothing new), then send.
    The watch row says "result_queued" until every part is confirmed by Telegram, then "delivered"."""
    lk = link() if enabled() else None
    if not lk:
        return
    paused = run.status in ("paused_quota", "paused_provider")
    try:
        if paused:  # run_paused already told the owner; a resumed run has its own watch
            await tg_state.set_watch(run.id, "paused", ("registered", "running"), run_status=run.status)
            return
        await _queue_result(run, lk, cid)
    except tg_state.Unavailable:  # not queued: the watch row stays open and the state loop queues it later
        STATS["state_errors"] += 1
        return
    for k in ("text", "doc"):
        await _send_out(tg_state.okey(f"res:{run.id}:{k}"))


async def _queue_result(run, lk: dict, cid: int) -> None:
    from . import export
    st = STATUS_AR.get(run.status, run.status)
    body = (run.result or "").strip()
    head = f"انتهت المهمة {run.id}: {st}."
    await tg_state.enqueue(f"res:{run.id}:text", lk["owner"], cid, run.id, "sendMessage",
                           {"text": head + ("\n\n" + body[:MSG_LIMIT * 2] if body else "")})
    name = next((f["name"] for f in run.files if f.get("verified")), f"agos-{run.id}.md")
    content = run.deliverable or (export.to_markdown(run.full()) if body else "")
    if content:
        await tg_state.enqueue(f"res:{run.id}:doc", lk["owner"], cid, run.id, "sendDocument",
                               {"name": name, "content": content, "run_id": run.id})
    tg_state.crashpoint("deliver.after_enqueue")
    await tg_state.set_watch(run.id, "result_queued", ("registered", "running"), run_status=run.status)


async def _send_doc(chat_id: int, c: dict) -> dict:
    from . import formats
    name, content, rid = c.get("name") or "agos.md", c.get("content") or "", c.get("run_id") or ""
    try:  # a Word file opens on any phone; the Markdown is the fallback
        blob, _ = await asyncio.to_thread(formats.build, "docx", content, formats.title_of(content, rid))
        doc = (re.sub(r"\.md$", "", name) + ".docx", blob, formats.FORMATS["docx"])
    except Exception:  # noqa: BLE001
        doc = (name, content.encode("utf-8"), "text/markdown")
    return await call("sendDocument", {"chat_id": chat_id, "caption": f"تقرير المهمة {rid}"}, files={"document": doc})


async def _maybe_delivered(run_id: str) -> None:
    """result_queued -> delivered once every result part of the run was confirmed sent."""
    rows = [r for r in await tg_state.outbox_for_run(run_id) if r["key"].startswith(tg_state.okey(f"res:{run_id}:"))]
    if rows and all(r["status"] == "sent" for r in rows):
        await tg_state.set_watch(run_id, "delivered", ("result_queued",))


async def _plan_waiting(run, lk: dict) -> None:
    cid, rid = lk["chat_id"], run.id
    fp = _plan_fp(run)
    try:
        await _remember_lineage(run)
        saved = await tg_state.saved_plan_decision(_lineage(run), lk["owner"], fp)
        if saved and run.awaiting == "plan" and run._decision and not run._decision.is_set():
            run.plan_decision = {"action": saved["action"], "dropped": saved.get("dropped") or [], "note": saved.get("note"),
                                 "at": time.time(), "restored_from": saved["run"]}
            run._decision.set()  # marked applied when the run reports it saved the decision (plan_decision event)
            word = "اعتمادها" if saved["action"] == "approve" else "رفضها"
            await say(cid, f"طبقتُ قرارك المحفوظ على الخطة نفسها ({word}) من المهمة {saved['run']}، دون أن أسألك مرة أخرى.")
            return
        await tg_state.open_plan(rid, lk["owner"], cid, fp)
    except tg_state.Unavailable:
        STATS["state_errors"] += 1
    lines = [f"- {t['id']}: {t.get('title', '')}" for t in (getattr(run, "tasks", None) or {}).values() if not t.get("parent")]
    await say(cid, f"الخطة تنتظر موافقتك ({rid}).\n" + "\n".join(lines[:20]),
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
            run._decision.set()  # marked applied on clarification_answered (after the run saved it)
            await say(cid, f"استخدمتُ إجاباتك المحفوظة من المهمة {saved['run']} على أسئلة ما قبل البدء، دون أن أسألك مرة أخرى.")
            return
        await tg_state.set_pending(cid, lk["owner"], {"kind": "clarify", "run": rid, "questions": qs, "blocking": blocking},
                                   APPROVAL_TIMEOUT, answers={})
    except tg_state.Unavailable:
        STATS["state_errors"] += 1
        await say(cid, f"تنتظر المهمة {rid} إجاباتك، لكن سجل المحادثة غير متاح الآن؛ أجب من صفحة المهمة.")
        return
    await _ask_next_clarify(cid, lk)


async def _ask_next_clarify(cid: int, lk: dict, p: dict | None = None) -> None:
    p = p or await tg_state.get_pending(cid, lk["owner"])
    if not p or p.get("kind") != "clarify":
        return
    answers = p.get("answers") or {}
    left = [q for q in p["questions"] if q["key"] not in answers]
    if not left:
        return await _finish_clarify(cid, lk, assume=False)
    q = left[0]
    await say(cid, f"سؤال قبل البدء ({p['run']}): {q.get('question')}\n{q.get('why', '')}\n{q.get('example', '')}",
               [[("تابع بافتراضات موسومة", f"ca:{p['run']}")]])


async def _clarify_answer(cid: int, lk: dict, route: dict, text: str) -> None:
    """Save this message as the answer to the question it was routed to (route["qkey"]), on the version read.
    Processed again after a crash: that question already has its answer, nothing is overwritten."""
    p = None
    for _ in range(3):
        p = await tg_state.get_pending(cid, lk["owner"])
        if not p or p.get("kind") != "clarify" or p.get("run") != route.get("run"):
            return  # finished meanwhile (a re-processed update, or answered another way)
        answers = dict(p.get("answers") or {})
        q = route.get("qkey")
        if not q or q in answers:
            break
        answers[q] = text[:300]
        rev = await tg_state.save_pending_answers(cid, lk["owner"], p["rev"], answers)
        if rev:
            p = {**p, "answers": answers, "rev": rev}
            break
    tg_state.crashpoint("clarify.after_save")
    await _ask_next_clarify(cid, lk, p)


async def _finish_clarify(cid: int, lk: dict, assume: bool) -> None:
    """Save the decision durably, then apply it to the waiting run; if the run is not running in this process
    (restart), the saved decision is applied when it is resumed."""
    from . import intake, main
    try:
        p = await tg_state.get_pending(cid, lk["owner"])
        if not p or p.get("kind") != "clarify":
            await say(cid, "هذه الأسئلة لم تعد تنتظر إجابة.")
            return
        run = main.RUNS.get(p["run"])
        if run is not None and (run.awaiting != "clarification" or not run._decision or run._decision.is_set()):
            await tg_state.close_pending(cid, lk["owner"], p["rev"], "closed")
            await say(cid, "هذه الأسئلة لم تعد تنتظر إجابة.")
            return
        answers = {k: v for k, v in (p.get("answers") or {}).items() if k in intake.QUESTIONS}
        blocking = (run.brief or {}).get("blocking") if run is not None else p.get("blocking")
        missing = [k for k in blocking or [] if k not in answers]
        decision = {"action": "answer", "answers": answers, "assume": assume or bool(missing), "at": time.time()}
        await tg_state.save_clarify(p["run"], lk["owner"], cid, decision)  # once per run: a replay keeps the first
        tg_state.crashpoint("clarify.after_decision")
        if not await tg_state.close_pending(cid, lk["owner"], p["rev"], "answered"):
            return  # another message finished it first
    except tg_state.Unavailable:
        if UPDATE.get():
            raise
        STATS["state_errors"] += 1
        await say(cid, "لم أستطع حفظ إجاباتك الآن؛ أعد المحاولة بعد قليل.")
        return
    if run is None:
        await say(cid, f"حفظتُ إجاباتك. المهمة {p['run']} ليست قيد التشغيل الآن (توقفت بإعادة تشغيل الخادم)، "
                        "وستُستخدم عند استكمالها دون أن أسألك مرة أخرى.", [[("استكمل الآن", f"rs:{p['run']}")]])
        return
    run.clarification = decision
    run._decision.set()  # "applied" only after the run saved it (clarification_answered, _report)
    await say(cid, "شكرًا، بدأ التخطيط." if not assume else "سأتابع بافتراضات موسومة وأذكرها في التقرير.")


async def _on_callback(cq: dict) -> None:
    lk = link()
    msg = cq.get("message") or {}
    if not _is_owner(lk, msg.get("chat") or {}, cq.get("from") or {}):
        return
    cid, data = msg["chat"]["id"], cq.get("data") or ""
    await chat_action("answerCallbackQuery", cid, callback_query_id=str(cq.get("id") or "") or None)
    kind, _, ref = data.partition(":")
    if kind in ("pa", "pr"):
        await _plan_button(cid, lk, ref, kind == "pa")
    elif kind == "ca":
        try:
            p = await tg_state.get_pending(cid, lk["owner"])
        except tg_state.Unavailable:
            STATS["state_errors"] += 1
            await say(cid, STATE_DOWN)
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
        await say(cid, "هذه الخطة لم تعد تنتظر قرارًا.")
        return
    decision = {"action": "approve" if approve else "reject", "dropped": [], "note": None, "at": time.time()}
    try:  # durable first: the decision survives a restart between this button and the plan starting
        if run is not None and await tg_state.get_plan(ref, lk["owner"]) is None:  # waiting, but not seen by a watcher
            await tg_state.open_plan(ref, lk["owner"], cid, _plan_fp(run))
        ok = await tg_state.decide_plan(ref, lk["owner"], decision, by=UPDATE.get())
        tg_state.crashpoint("plan.after_decide")
        # not "applied" here: that happens when the run has saved the decision (plan_decision event, _report)
    except tg_state.Unavailable:
        if UPDATE.get():
            raise
        STATS["state_errors"] += 1
        await say(cid, "لم أستطع حفظ قرارك الآن؛ اضغط الزر مرة أخرى بعد قليل.")
        return
    if not ok:
        await say(cid, "هذه الخطة لم تعد تنتظر قرارًا.")
        return
    if run is None:
        word = "اعتماد" if approve else "رفض"
        await say(cid, f"حفظتُ قرارك ({word} الخطة). المهمة {ref} ليست قيد التشغيل الآن (توقفت بإعادة تشغيل الخادم)، "
                        "وسيُطبق القرار على الخطة نفسها عند استكمالها.", [[("استكمل الآن", f"rs:{ref}")]])
        return
    run.plan_decision = decision
    run._decision.set()
    await say(cid, "اعتمدتُ الخطة وبدأ التنفيذ." if approve else "رُفضت الخطة؛ لن ينفذ شيء منها.")


# ------------------------------------------------------------------ AGOS Requests
async def _send_requests(cid: int) -> None:
    from . import approvals
    if not approvals.enabled():
        await say(cid, "مركز الطلبات غير مفعّل.")
        return
    rs = approvals.listing("pending")[:5]
    if not rs:
        await say(cid, "لا توجد طلبات تنتظر موافقتك.")
    for r in rs:
        await say(cid, f"طلب {r['id']} ({approvals.KINDS.get(r['kind'], r['kind'])}): {r['title']}", _buttons(r))


def on_request(r: dict) -> None:
    """approvals.HOOKS: tell the owner about a new request at once, with buttons."""
    from . import approvals
    if enabled() and link():
        asyncio.get_running_loop().create_task(notify_owner(
            f"طلب جديد يحتاج موافقتك ({approvals.KINDS.get(r['kind'], r['kind'])}): {r['title']}",
            _buttons(r), idem=f"req:{r['id']}"))


def _review_kinds() -> tuple:
    from . import approvals
    return approvals.REVIEW_ONLY


def _buttons(r: dict) -> list:
    from . import approvals
    if r["kind"] in approvals.REVIEW_ONLY:  # nothing to execute: the owner only records that he reviewed it
        return [[("راجعته (لا يُنفَّذ شيء)", f"ra:{r['id']}"), ("أغلق", f"rr:{r['id']}")]]
    return [[("وافق", f"ra:{r['id']}"), ("ارفض", f"rr:{r['id']}")]]


async def _decide_request(cid: int, req_id: str, approve: bool) -> None:
    from . import admin
    try:
        if approve:
            out = await admin.execute_request(req_id, "telegram")
            await say(cid, f"سُجّلت مراجعتك للطلب {req_id}؛ لم يُنفَّذ أي إجراء." if out.get("kind") in _review_kinds()
                      else f"نُفذ الطلب {req_id}: {out.get('status', 'done')}.")
        else:
            admin.reject_request(req_id, "telegram", "رُفض من Telegram")
            await say(cid, f"رُفض الطلب {req_id}.")
    except HTTPException as e:
        await say(cid, f"تعذر: {e.detail}")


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
        try:
            if sensitive_name:
                await say(cid, f"سؤال من فريق المهمة {run_id}: {question[:600]}\n\nأرسل القيمة في رسالة واحدة؛ ستُحفظ في "
                               f"الخزنة باسم {sensitive_name} وتُحذف رسالتك، ولن يراها أي وكيل.", idem=f"ask:{qid}")
            else:
                await say(cid, f"سؤال من فريق المهمة {run_id}:\n{question[:600]}\n\nاكتب ردك هنا.", idem=f"ask:{qid}")
        except tg_state.Unavailable:  # the question could not be queued: it was not sent, so nobody can answer it
            STATS["state_errors"] += 1
            try:
                await tg_state.end_ask(qid, "cancelled")
            except tg_state.Unavailable:
                pass
            await run.emit("owner_answer_timeout", {"qid": qid})
            return "تعذر إرسال السؤال إلى المالك الآن؛ تابع بافتراض موسوم واذكره في ناتجك."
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


# ------------------------------------------------------------------ restart recovery and the state loop
async def recover() -> dict:
    """At startup: expire old rows; process again every update an earlier process left unfinished (from its stored
    copy, under the same keys, so nothing is done twice); reconcile the watches; send what the outbox still holds."""
    out = {"updates": 0, "delivered": 0, "interrupted": 0, "cleanup": None, "sent": 0}
    lk = link() if enabled() else None
    if not lk:
        return out
    out["cleanup"] = await tg_state.cleanup()
    out["orphans"] = await tg_state.requeue_orphans(INSTANCE)
    for u in await tg_state.unfinished_updates():
        # a "processing" update is taken only if its lease expired (lease_update decides, atomically); one still
        # held by a live process, whatever its id, is left to it. An expired one left now is taken by the state loop.
        if await process_update(u["key"]):
            out["updates"] += 1
    r = await reconcile(lk)
    out["delivered"], out["interrupted"], out["relaunched"] = r["queued"], r["interrupted"], r["relaunched"]
    out["sent"] = await flush_outbox()
    STATS["recovered"] += out["updates"] + out["delivered"] + out["interrupted"]
    return out


def _progress(data: dict | None) -> bool:
    """The stored run record holds something done (an event, a task, an end), not only its first save."""
    return bool(data) and bool(data.get("events") or data.get("tasks") or data.get("finished_at"))


async def reconcile(lk: dict) -> dict:
    """Every open watch whose run is not running here: a finished run's result is queued (keyed by the run: never
    twice); a run claimed by a process that died before it executed anything durable is started again (same id);
    an interrupted one gets one notice (a resume button only if its record was saved); a watch registered by an
    update that ended without starting its run is closed."""
    from . import main, store
    out = {"queued": 0, "interrupted": 0, "relaunched": 0}
    for w in await tg_state.open_watches():
        rid = w["run_id"]
        if w.get("owner") != lk["owner"]:
            continue
        live = main.RUNS.get(rid)
        if live is not None and (live.status == "running" or rid in _WATCH):
            continue  # its watcher delivers it
        if tg_state.watch_held(w, INSTANCE):
            continue  # another process holds it and is alive (its lease renewed): not ours to judge
        if w["status"] == "registered":
            origin = (w.get("payload") or {}).get("origin")
            u = await tg_state.get_update(origin) if origin else None
            if live is None and (not u or u["status"] in ("done", "failed")):
                await tg_state.set_watch(rid, "abandoned", ("registered",))
            continue  # otherwise the update is re-processed and starts it
        if w["status"] == "result_queued":
            await _maybe_delivered(rid)
            continue
        if live is not None:
            data, st = None, live.status
        else:
            try:
                data = await store.load_checked(rid) if store.enabled() else None
            except store.Unreachable:
                continue  # unknown is not "missing": decided on a later pass, never on a guess
            st = store.effective_status(data, live=False) if data else None
            p = w.get("payload") or {}
            if w["status"] == "running" and p.get("intent") and not p.get("executing") and not _progress(data) \
                    and (p.get("holder") != INSTANCE or rid not in main.TASKS):
                await _relaunch(w, lk)
                out["relaunched"] += 1
                continue
        if st in FINAL:
            await _queue_result(live if live is not None else _Stored(data, st), lk, w["chat_id"])
            out["queued"] += 1
        elif st in ("paused_quota", "paused_provider"):
            await tg_state.set_watch(rid, "paused", ("running",), run_status=st)
        else:
            if data:  # its record exists: what it did is saved and it can be resumed from there
                waiting = [a for a in await tg_state.asks_for_run(rid, lk["owner"]) if a["status"] == "open"]
                note = "\nسؤال الفريق لك ما زال محفوظًا؛ إجابتك تُحفظ وتُستخدم عند الاستكمال." if waiting else ""
                msg = {"text": f"توقفت المهمة {rid} بإعادة تشغيل الخادم. العمل المنجز محفوظ ولن يُعاد.{note}",
                       "buttons": [[("استكمل الآن", f"rs:{rid}")]]}
            else:  # it had begun executing but no record of it was saved: say so, and do not run it a second time
                msg = {"text": f"توقفت المهمة {rid} بإعادة تشغيل الخادم بعد أن بدأت التنفيذ، ولم يُحفظ لها سجل يمكن "
                               "الاستكمال منه. لم أُعد تشغيلها تلقائيًا حتى لا يتكرر ما نُفذ منها؛ أرسلها من جديد إن "
                               "كانت ما زالت مطلوبة.", "buttons": None}
            await tg_state.enqueue(f"intr:{rid}", lk["owner"], w["chat_id"], None, "sendMessage", msg)
            await tg_state.set_watch(rid, "interrupted_notified", ("running",), run_status=st)
            out["interrupted"] += 1
    return out


async def _relaunch(w: dict, lk: dict) -> None:
    """Start again, under the same id, a run whose process died after claiming it and before it executed anything
    durable. The claim is a compare-and-set on the watch row: of two recovering processes, one starts it."""
    from . import main
    rid, intent = w["run_id"], tg_state.watch_intent(w)
    n = int((w.get("payload") or {}).get("relaunches") or 0)
    if intent is None or n >= MAX_RELAUNCHES:
        if await tg_state.set_watch(rid, "abandoned", ("running",), reason="relaunch limit" if intent else "no intent"):
            await tg_state.enqueue(f"abandon:{rid}", lk["owner"], w["chat_id"], None, "sendMessage", {
                "text": f"تعذر بدء المهمة {rid} بعد إعادة تشغيل الخادم. لم يُنفذ منها شيء؛ أرسلها من جديد.",
                "buttons": None})
        return
    if rid in main.RUNS:
        return
    attempt = await tg_state.claim_relaunch(w, INSTANCE)
    if attempt is None:
        return  # another process took it
    tg_state.crashpoint("relaunch.after_claim")
    UPDATE.set(None)
    _scope(None)
    try:
        make = _maker(lk, intent)
        run = await make(rid, None, _on_start)  # claimed above: no gate
    except Exception as e:  # noqa: BLE001 - e.g. the run to resume is no longer resumable
        LOG.warning("telegram relaunch failed: %s", _where(e))
        await tg_state.set_watch(rid, "abandoned", ("running",), reason=_where(e))
        await tg_state.enqueue(f"abandon:{rid}", lk["owner"], w["chat_id"], None, "sendMessage", {
            "text": f"تعذر بدء المهمة {rid} بعد إعادة تشغيل الخادم. لم يُنفذ منها شيء؛ أرسلها من جديد.",
            "buttons": None})
        return
    run.tg_attempt = attempt  # its messages are keyed apart from the attempt that died
    STATS["relaunched"] += 1
    await tg_state.enqueue(f"relaunch:{rid}:{attempt}", lk["owner"], w["chat_id"], None, "sendMessage", {
        "text": f"أُعيد تشغيل الخادم قبل أن تبدأ المهمة {rid} فعليًا، فبدأتُها الآن بالمعرّف نفسه. لم يُنفذ منها شيء "
                "قبل ذلك، فلا تكرار.", "buttons": None})


async def tick() -> None:
    """One pass of the state loop: updates left "received" (their background task died) or with an expired lease are
    processed; watches are reconciled; due outbox messages are (re)sent."""
    lk = link() if enabled() else None
    if not lk:
        return
    from . import main
    mine = [rid for rid, r in main.RUNS.items() if r.status == "running"] + [r for r in main.TASKS if r not in main.RUNS]
    if mine:
        await tg_state.touch_watches(mine, INSTANCE)  # heartbeat: the runs executing here keep their watch lease
    t = tg_state.now()
    for u in await tg_state.unfinished_updates():
        due = tg_state.epoch(u.get("next_at")) or 0
        if u["status"] == "received" and t - (tg_state.epoch(u.get("updated_at")) or t) >= RETRY_AFTER and due <= t:
            await process_update(u["key"])
        elif u["status"] == "processing" and due <= t:
            await process_update(u["key"])  # lease expired: its worker is gone
    await reconcile(lk)
    await flush_outbox()


class _Stored:
    """A stored run (store.load) in the shape _send_result reads."""
    def __init__(self, data: dict, status: str):
        self._d, self.id, self.status = data, data["id"], status
        self.result, self.files, self.deliverable = data.get("result"), data.get("files") or [], data.get("deliverable")

    def full(self) -> dict:
        return self._d


async def recover_loop(tries: int = 10, wait: float = 30) -> None:
    """main.lifespan: recover() at startup (retried while the store is unreachable), then the state loop."""
    for _ in range(tries):
        try:
            await recover()
            break
        except tg_state.Unavailable:
            STATS["state_errors"] += 1
        except Exception as e:  # noqa: BLE001 - recovery must never stop the app
            LOG.warning("telegram recovery failed: %s", type(e).__name__)
            break
        await asyncio.sleep(wait)
    while True:
        await asyncio.sleep(min(STATE_TICK, tg_state.LEASE / 4))  # often enough to renew the watch leases
        try:
            await tick()
        except tg_state.Unavailable:
            STATS["state_errors"] += 1
        except Exception as e:  # noqa: BLE001
            LOG.warning("telegram state loop: %s", type(e).__name__)


# Phase 0 of the split (tests/test_import_contract.py): the orchestrator reaches the owner through app/ports.py.
# The adapter looks enabled/link up at call time, so a monkeypatch of telegram.enabled/link still applies.
class _OwnerChannel:
    def enabled(self) -> bool:
        return enabled()

    def link(self) -> dict | None:
        return link()


def _install_owner_channel() -> None:
    from . import ports  # noqa: PLC0415
    ports.install_owner_channel(_OwnerChannel())


_install_owner_channel()


# ---- contract policies (tool_contract.POLICIES), registered at import (app/ports.py) ---------------------------
# Each rule is looked up by name at call time, so a monkeypatched module attribute is the rule that runs.
def _register_policies() -> None:
    from . import ports  # noqa: PLC0415
    ports.register_policy("telegram_owner_send", lambda args: send_policy(args))
    ports.register_policy("telegram_owner_chat", lambda args: chat_policy(args))
    ports.register_policy("telegram_bot_admin", lambda args: bot_admin_policy(args))


_register_policies()
