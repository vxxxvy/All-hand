"""Owner sign-in: the owner's Telegram ID, then a one-time code that AGOS sends through the owner's bot.

Flow
1. The owner types their Telegram ID on the sign-in screen (POST /api/auth/request).
2. If it is the owner's ID (vault OWNER_TELEGRAM_ID, or env AGOS_OWNER_TELEGRAM_ID), AGOS sends a 6-digit code to that
   Telegram account through the bot (vault TELEGRAM_BOT_TOKEN). The code lives 5 minutes, is kept only as a salted
   SHA-256, and allows 5 tries.
3. The owner types the code (POST /api/auth/verify): AGOS sets an HttpOnly, Secure, SameSite=Strict session cookie
   (30 days). The server keeps only the cookie's SHA-256 in the encrypted vault (AUTH_SESSIONS), so a restart does
   not sign the owner out and a vault reader cannot reuse a session.
4. The response gives the browser the owner's profile (OWNER_PROFILE in the vault: the client key and the memory space).
   Every device the owner signs in from therefore sees the same history and memory. On the first sign-in the
   browser's existing keys are adopted, so the history made before sign-in existed stays visible.

When sign-in is enabled (an owner ID and a bot token are configured), every /api route needs the session except the
sign-in routes themselves and the webhooks and callbacks that outside services call. /health, the static files and
the page itself stay open, because the sign-in screen needs them. A signed-in session also counts as the admin code for
the owner console, and as the access code for the platform (server key) models.

Without sign-in configured the API is closed (audit 2026-12-27 H-4: it used to be open to anyone who reached the
port, with "ownership" a client-chosen X-Client-Key header). Open mode is a development opt-in, AGOS_OPEN_MODE=1, and
is refused in production (AGOS_ENV=production): every /api route except the sign-in routes and the webhooks answers
503 «sign-in not configured». The emergency X-Admin-Code path for /api/admin/ stays.

Codes (audit 2026-12-27 M-4): the Telegram ID is not a secret, so a request must not be able to replace or burn the
owner's code. Each request gets its own code (8 digits) bound to a random challenge returned to that browser only;
verify needs both, and wrong tries count against that challenge only. New requests never invalidate a live code. At
most MAX_LIVE codes are live at once, at most DAY_MAX are sent per day (report 7, M-10: the resend gap is per
address and ID, IP_LIVE and IP_DAY bound each address, the owner's admin code passes the daily total, and an ID that
is not the owner's gets the same answer as a sent code; re-audit N-4: the per-address quotas are per IPv6 /64 or IPv4 /24,
the admin code also passes MAX_LIVE, and the code is sent in the background so both paths answer alike) (bounding Telegram spam and the guessing budget:
DAY_MAX × CODE_TRIES guesses a day against 10^8), and the per-address tables are bounded.

Telegram rule: a bot can message a person only after that person has pressed Start in the bot. If not, the sign-in
screen says so and links to the bot.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import time

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from . import vault

router = APIRouter()
COOKIE = "agos_session"
CODE_TTL = 300
CODE_TRIES = 5
SESSION_TTL = 30 * 86400
MAX_SESSIONS = 20
RESEND_GAP = 45
IP_WINDOW, IP_MAX = 900, 6
OPEN = ("/api/auth/", "/api/telegram/webhook", "/api/whatsapp/webhook", "/api/oauth/google/callback")
CODE_DIGITS = 8
MAX_LIVE = 20  # live codes, all addresses (report 7, M-10: was 5 and global, so one stranger locked the owner out)
DAY_MAX = 100  # codes sent per day, all addresses; the owner's admin code passes it
IP_LIVE, IP_DAY = 2, 10  # per address: live codes, sends a day
TABLE_MAX = 4096  # addresses kept in _REQS / _FAILS; the oldest are dropped beyond it
_CODE: dict = {}  # challenge sha -> {"sha", "salt", "until", "tries", "at"}
_SENT: list[float] = []  # send times, last 24 h (DAY_MAX)
_IP_SENT: dict[str, list[float]] = {}  # per address: send times, last 24 h (IP_DAY)
_ID_SENT: dict[str, list[float]] = {}  # D-0085: per stranger ID (hashed): decoy times, last 24 h (DAY_MAX)
ID_TABLE_MAX = 16384  # D-0085: stranger IDs kept in _ID_SENT; evicting one needs about ID_TABLE_MAX / IP_DAY networks
_LAST: dict[str, float] = {}  # (address, id) -> last request (RESEND_GAP)
_REQS: dict[str, list[float]] = {}
_FAILS: dict[str, list[float]] = {}
_CACHE: dict = {"at": 0.0, "sessions": None}


def _admin_ok(request: Request) -> bool:
    """The owner's emergency admin code on this request (it lifts the global daily cap only)."""
    code = request.headers.get("x-admin-code")
    if not code:
        return False
    try:
        from . import admin  # noqa: PLC0415
        admin.require_admin(request, code)
        return True
    except Exception:  # noqa: BLE001
        return False


# ------------------------------------------------------------------ config
def owner_id() -> str:
    try:
        v = vault.read("OWNER_TELEGRAM_ID", "server:auth", "owner id")
    except vault.VaultError:
        v = None
    return (v or os.environ.get("AGOS_OWNER_TELEGRAM_ID") or "").strip()


def bot_username() -> str:
    try:
        v = vault.read("TELEGRAM_BOT_USERNAME", "server:auth", "bot username")
    except vault.VaultError:
        v = None
    return (v or os.environ.get("TELEGRAM_BOT_USERNAME") or "").strip().lstrip("@")


def enabled() -> bool:
    from . import telegram
    return bool(re.fullmatch(r"\d{4,15}", owner_id())) and telegram.enabled()


def open_mode() -> bool:
    """Without sign-in, the API is open only on an explicit development opt-in, never in production."""
    from .bootstrap import production
    return os.environ.get("AGOS_OPEN_MODE") == "1" and not production()


def _window(table: dict, key: str, now: float, span: float | None = None, cap: int | None = None) -> list[float]:
    """The times in the last IP_WINDOW (or span) for key; the table never holds more than TABLE_MAX (or cap) keys."""
    span = IP_WINDOW if span is None else span
    cap = TABLE_MAX if cap is None else cap
    if len(table) >= cap and key not in table:
        for k in [k for k, v in table.items() if not v or now - v[-1] >= span]:
            table.pop(k, None)
        while len(table) >= cap:
            table.pop(min(table, key=lambda k: table[k][-1] if table[k] else 0.0))
    v = [t for t in table.get(key, []) if now - t < span]
    table[key] = v
    return v


def _secure(request: Request) -> bool:
    from .bootstrap import production
    from .client_ip import trusted_peer
    if production() or request.url.scheme == "https":
        return True
    peer = request.client.host if request.client else None
    return trusted_peer(peer) and request.headers.get("x-forwarded-proto") == "https"


def _ip(request: Request) -> str:
    from .client_ip import client_ip  # cf-connecting-ip only from a trusted proxy (audit M-1)
    return client_ip(request)


def _net(ip: str) -> str:
    """The quota key of an address (report 7 re-audit, N-4): its IPv6 /64 or IPv4 /24. One host is handed a whole /64
    in IPv6, so a per-address quota gave it as many addresses as it liked."""
    import ipaddress  # noqa: PLC0415
    try:
        a = ipaddress.ip_address((ip or "").strip())
    except ValueError:
        return ip or "?"
    if a.version == 6 and a.ipv4_mapped:
        a = a.ipv4_mapped
    return str(ipaddress.ip_network(f"{a}/{64 if a.version == 6 else 24}", strict=False))


def _sha(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


# ------------------------------------------------------------------ sessions (hashes only, in the vault)
def _sessions() -> dict:
    if _CACHE["sessions"] is not None and time.time() - _CACHE["at"] < 30:
        return _CACHE["sessions"]
    try:
        raw = vault.read("AUTH_SESSIONS", "server:auth", "sessions")
        d = json.loads(raw) if raw else {}
    except (vault.VaultError, ValueError):
        d = {}
    now = time.time()
    d = {k: v for k, v in d.items() if v.get("exp", 0) > now}
    _CACHE.update(at=now, sessions=d)
    return d


def _save_sessions(d: dict) -> None:
    keep = dict(sorted(d.items(), key=lambda kv: -kv[1].get("created", 0))[:MAX_SESSIONS])
    vault.put("AUTH_SESSIONS", json.dumps(keep), "auth")
    _CACHE.update(at=time.time(), sessions=keep)


def session_ok(request: Request) -> bool:
    tok = request.cookies.get(COOKIE) or ""
    if len(tok) < 32:
        return False
    s = _sessions().get(_sha(tok))
    return bool(s) and s.get("exp", 0) > time.time()


def profile(client_key: str | None = None, memory_space: str | None = None) -> dict:
    """The owner's keys, shared by every signed-in device. Created on first use (adopting the browser's own keys)."""
    from . import memory
    try:
        raw = vault.read("OWNER_PROFILE", "server:auth", "owner profile")
        p = json.loads(raw) if raw else None
    except (vault.VaultError, ValueError):
        p = None
    if not p:
        p = {"client_key": client_key if memory.valid_space(client_key) else "ok-" + secrets.token_hex(16),
             "memory_space": memory_space if memory.valid_space(memory_space) else "ms-" + secrets.token_hex(16),
             "at": int(time.time())}
        vault.put("OWNER_PROFILE", json.dumps(p), "auth")
    return p


def aliases(owner: str) -> list[str]:
    """Owner hashes of browsers adopted at sign-in, only for the owner's own key (anyone else gets none)."""
    if not enabled():
        return []
    try:
        raw = vault.read("OWNER_PROFILE", "server:auth", "owner profile")
        p = json.loads(raw) if raw else None
    except (vault.VaultError, ValueError):
        return []
    if not p or not hmac.compare_digest(_sha(p["client_key"]), owner):
        return []
    return [a for a in p.get("aliases") or [] if isinstance(a, str)][:10]


def _adopt(p: dict, client_key: str | None) -> dict:
    """A browser that already had its own history before signing in: keep that history visible to the owner."""
    from . import memory
    if memory.valid_space(client_key) and client_key != p["client_key"]:
        h = _sha(client_key)
        al = [a for a in p.get("aliases") or [] if a != h]
        p["aliases"] = ([h] + al)[:10]
        vault.put("OWNER_PROFILE", json.dumps(p), "auth")
    return p


# ------------------------------------------------------------------ gate (used by the middleware in main.py)
# D-0046 (found while fixing audit 2026-12-29 §7): FastAPI's schema and docs live outside /api/, so they answered
# without sign-in and listed every route. They are gated exactly like /api; tests/adversarial/test_D0046.py keeps every
# other route outside /api/ on a closed list, so a router mounted elsewhere fails CI instead of being open.
_GATED_OUTSIDE_API = ("/openapi.json", "/docs", "/redoc")


def gate(request: Request) -> JSONResponse | None:
    path = request.url.path
    gated = path.startswith("/api/") or any(path == g or path.startswith(g + "/") for g in _GATED_OUTSIDE_API)
    if not gated or path.startswith(OPEN) or path == "/api/formats":
        return None
    if enabled():
        if session_ok(request):
            return None
    elif open_mode():
        return None
    if path.startswith("/api/admin/") and request.headers.get("x-admin-code"):
        # emergency CLI access. Report 7, L-7: the code was checked by each route (require_admin) only, so a route
        # that forgot it would be open. It is checked here, centrally, too (constant time, rate-limited).
        from . import admin  # noqa: PLC0415
        try:
            admin.require_admin(request, request.headers.get("x-admin-code"))
        except HTTPException as e:
            return JSONResponse({"detail": e.detail}, status_code=e.status_code)
        return None
    if not enabled():
        return JSONResponse({"detail": "تسجيل الدخول غير مهيأ على هذا الخادم (معرّف Telegram للمالك وتوكن البوت)، "
                                       "فالواجهة مغلقة.", "auth": "unconfigured"}, status_code=503)
    return JSONResponse({"detail": "سجّل الدخول أولًا.", "auth": "required"}, status_code=401)


# ------------------------------------------------------------------ API
class RequestIn(BaseModel):
    telegram_id: str = Field(min_length=3, max_length=20)


class VerifyIn(BaseModel):
    telegram_id: str = Field(min_length=3, max_length=20)
    code: str = Field(min_length=4, max_length=12)
    challenge: str = Field(default="", max_length=100)
    client_key: str | None = Field(default=None, max_length=200)
    memory_space: str | None = Field(default=None, max_length=200)


@router.get("/api/auth/state")
async def state(request: Request):
    on = enabled()
    return {"enabled": on, "signed_in": session_ok(request) if on else open_mode(), "bot": bot_username() or None,
            **({} if on or open_mode() else {"unconfigured": True})}


DECOY_MAX = 2000  # D-0066: live stranger challenges kept at most; per-address quotas bound each network
_DELIVERY_S = [0.3]  # D-0058: recent Telegram delivery time (moving average), what a decoy challenge waits


@router.post("/api/auth/request")
async def request_code(body: RequestIn, request: Request, background: BackgroundTasks):
    from . import telegram
    if not enabled():
        raise HTTPException(503, "تسجيل الدخول عبر Telegram غير مهيأ على هذا الخادم.")
    ip, now = _net(_ip(request)), time.time()  # report 7 re-audit, N-4: every per-address quota is per /64 or /24
    admin = _admin_ok(request)
    reqs = _window(_REQS, ip, now)
    if len(reqs) >= IP_MAX and not admin:
        raise HTTPException(429, "طلبات كثيرة. حاول بعد 15 دقيقة.")
    reqs.append(now)
    tid = re.sub(r"\D", "", body.telegram_id)
    for k in [k for k, v in _CODE.items() if now > v["until"] or v["tries"] >= CODE_TRIES]:
        _CODE.pop(k, None)
    _SENT[:] = [t for t in _SENT if now - t < 86400]
    ip_sent = _window(_IP_SENT, ip, now, 86400)
    # report 7, M-10: the gap and the quotas were global, so anyone knowing the owner's ID kept the owner at 429. They
    # are per address (and per ID for the gap); only the daily total is global, and the owner's admin code passes it.
    gk = f"{ip}|{tid}"
    if now - _LAST.get(gk, 0.0) < RESEND_GAP:
        raise HTTPException(429, f"أُرسل طلب قبل قليل. انتظر {int(RESEND_GAP - (now - _LAST[gk]))} ثانية قبل طلب رمز جديد.")
    if len(_LAST) > TABLE_MAX:
        for k in sorted(_LAST, key=_LAST.get)[: len(_LAST) - TABLE_MAX]:
            del _LAST[k]
    _LAST[gk] = now
    live_ip = sum(1 for v in _CODE.values() if v.get("ip") == ip)
    is_owner = hmac.compare_digest(tid.encode(), owner_id().encode())
    # report 7 re-audit, N-4: MAX_LIVE is global, so ten networks kept the owner at 429: the admin code passes it too.
    # D-0085 (review of #637, D10 option 4): the global MAX_LIVE / DAY_MAX applied before the branch on the ID, so a
    # stranger saw 429 once real codes filled them: 20 requests for a candidate from ten networks told whether it is
    # the owner's ID. They now apply to the owner's ID only (they hold real codes only), and every other ID has its
    # own decoy counters with the same numbers, so any ID answers 429 after the same requests, and nobody fills the
    # owner's quota without the owner's ID.
    if is_owner:
        live_id = sum(1 for v in _CODE.values() if not v.get("decoy"))
        sent_id = _SENT
    else:
        hid = _sha("id|" + tid)
        live_id = sum(1 for v in _CODE.values() if v.get("decoy") and v.get("tid") == hid)
        sent_id = _window(_ID_SENT, hid, now, 86400, ID_TABLE_MAX)
    if (live_ip >= IP_LIVE or len(ip_sent) >= IP_DAY) and not admin or \
            (live_id >= MAX_LIVE or len(sent_id) >= DAY_MAX) and not admin:
        raise HTTPException(429, "رموز كثيرة قيد الصلاحية أو أُرسلت اليوم. استعمل الرمز الذي وصلك، أو حاول لاحقًا.")
    if not is_owner:
        # report 7, M-10: a 403 here told a stranger which ID is the owner's. The answer is the same as a sent code and
        # nothing is sent. D-0058: the challenge matched no code, so verify said «expired» (the owner's ID: «wrong
        # code»), and only the owner's ID filled IP_LIVE / MAX_LIVE / DAY_MAX: both told which ID is the owner's. A
        # stranger's challenge now holds a code that was never sent and can never sign in, counted like a real one in
        # the per-address quotas. D-0066: not in the owner's MAX_LIVE / DAY_MAX, which only real codes fill: random IDs
        # from ten networks would otherwise keep the owner at 429 without knowing the owner's ID. D-0085: each ID has
        # its own (above). Decoys are bounded on their own (DECOY_MAX, oldest dropped first), never by refusing a
        # request. docs/security/DECISIONS.md D10.
        challenge = secrets.token_urlsafe(24)
        salt = secrets.token_hex(8)
        ip_sent.append(now)
        sent_id.append(now)
        decoys = [k for k, v in _CODE.items() if v.get("decoy")]
        for k in sorted(decoys, key=lambda k: _CODE[k]["at"])[: max(0, len(decoys) - DECOY_MAX + 1)]:
            _CODE.pop(k, None)
        decoy = {"sha": _sha(salt + secrets.token_hex(16)), "salt": salt, "until": now + CODE_TTL,
                 "tries": 0, "at": now, "ip": ip, "delivered": None, "decoy": True, "tid": hid}
        _CODE[_sha(challenge)] = decoy

        async def settle():  # verify waits for a real code's delivery: a decoy takes as long as deliveries do lately
            import asyncio  # noqa: PLC0415
            await asyncio.sleep(_DELIVERY_S[0])
            decoy["delivered"] = True
        background.add_task(settle)
        return {"sent": True, "expires_in": CODE_TTL, "challenge": challenge, "digits": CODE_DIGITS}
    code = f"{secrets.randbelow(10**CODE_DIGITS):0{CODE_DIGITS}d}"
    salt = secrets.token_hex(8)
    challenge = secrets.token_urlsafe(24)
    _SENT.append(now)
    ip_sent.append(now)
    # a new code never replaces a live one: each is bound to the challenge only this browser received
    ch = _sha(challenge)
    entry = {"sha": _sha(salt + code), "salt": salt, "until": now + CODE_TTL, "tries": 0, "at": now, "ip": ip,
             "delivered": None}
    _CODE[ch] = entry

    async def deliver():  # through the outbox like every message; a code Telegram refuses now is cancelled, never late
        t0 = time.monotonic()
        try:
            r = await telegram.send(int(tid), f"رمز الدخول إلى AGOS: {code}\n\nصالح 5 دقائق. لا تشاركه مع أحد. "
                                              "إن لم تطلبه فتجاهل هذه الرسالة.", idem=f"otp:{salt}", retry=False)
        except telegram.tg_state.Unavailable:
            r = {"ok": False, "unavailable": True}
        except Exception as e:  # noqa: BLE001
            r = {"ok": False, "description": type(e).__name__}
        if not r.get("ok"):
            entry["undelivered"] = r
        entry["delivered"] = bool(r.get("ok"))
        _DELIVERY_S[0] = min(15.0, 0.8 * _DELIVERY_S[0] + 0.2 * (time.monotonic() - t0))
    # report 7 re-audit, N-4: the owner's path awaited Telegram and a stranger's did not, so the reply time told
    # which ID is the owner's. The code is sent after the response (both paths answer at once); a failed delivery
    # is told at verify (409 «press Start», 502, 503), where only the browser holding this challenge asks.
    background.add_task(deliver)
    return {"sent": True, "expires_in": CODE_TTL, "challenge": challenge, "digits": CODE_DIGITS}


def _undelivered(r: dict) -> HTTPException:
    if r.get("unavailable"):
        return HTTPException(503, "تعذر إرسال الرمز الآن. حاول بعد دقيقة.")
    d = str(r.get("description", "")).lower()
    if "chat not found" in d or "blocked" in d:
        bot = bot_username()
        return HTTPException(409, {"msg": "افتح البوت في Telegram واضغط «Start» مرة واحدة، ثم اطلب الرمز من جديد.",
                                   "bot": bot, "link": f"https://t.me/{bot}" if bot else None})
    return HTTPException(502, "تعذر إرسال الرمز عبر Telegram الآن. حاول بعد دقيقة.")


@router.post("/api/auth/verify")
async def verify(body: VerifyIn, request: Request, response: Response):
    if not enabled():
        raise HTTPException(503, "تسجيل الدخول عبر Telegram غير مهيأ على هذا الخادم.")
    ip, now = _ip(request), time.time()
    fails = _window(_FAILS, _net(ip), now)
    if len(fails) >= 10:
        raise HTTPException(429, "محاولات خاطئة كثيرة. حاول بعد 15 دقيقة.")
    tid = re.sub(r"\D", "", body.telegram_id)
    ch = _sha(body.challenge or "")
    entry = _CODE.get(ch)
    if entry and entry.get("delivered", False) is None:  # its code is still being sent: wait for the outcome
        import asyncio  # noqa: PLC0415
        for _ in range(150):
            await asyncio.sleep(0.1)
            if entry.get("delivered") is not None:
                break
    if entry and entry.get("undelivered"):
        _CODE.pop(ch, None)
        raise _undelivered(entry["undelivered"])
    if not entry or now > entry["until"] or _CODE.get(ch) is not entry:
        _CODE.pop(ch, None)
        raise HTTPException(400, "انتهت صلاحية الرمز أو لم يُطلب من هذا المتصفح. اطلب رمزًا جديدًا.")
    # D-0049: the checks above the delivery wait were passed by every request that arrived while the code was being
    # sent, so each got one comparison. Both budgets are checked again here, after the last await, before comparing.
    fails = _window(_FAILS, _net(ip), time.time())
    if len(fails) >= 10:
        raise HTTPException(429, "محاولات خاطئة كثيرة. حاول بعد 15 دقيقة.")
    if entry["tries"] >= CODE_TRIES:
        _CODE.pop(ch, None)
        raise HTTPException(400, "الرمز غير صحيح. انتهت المحاولات؛ اطلب رمزًا جديدًا.")
    ok = hmac.compare_digest(tid.encode(), owner_id().encode()) and \
        hmac.compare_digest(_sha(entry["salt"] + re.sub(r"\D", "", body.code)), entry["sha"]) and \
        not entry.get("decoy")  # D-0058: a stranger's challenge never signs in
    if not ok:
        fails.append(now)
        entry["tries"] += 1
        left = CODE_TRIES - entry["tries"]
        if left <= 0:
            _CODE.pop(ch, None)
            raise HTTPException(400, "الرمز غير صحيح. انتهت المحاولات؛ اطلب رمزًا جديدًا.")
        raise HTTPException(400, f"الرمز غير صحيح. بقي {left} محاولات.")
    _CODE.clear()  # signed in: every other outstanding code is void
    tok = secrets.token_urlsafe(32)
    d = dict(_sessions())
    d[_sha(tok)] = {"created": int(now), "exp": int(now + SESSION_TTL), "ip": _sha(ip)[:8],
                    "ua": (request.headers.get("user-agent") or "")[:80]}
    _save_sessions(d)
    p = _adopt(profile(body.client_key, body.memory_space), body.client_key)
    _link_telegram(int(tid), p)
    # x-forwarded-proto counts only from a trusted proxy (the cloudflared tunnel); always Secure in production
    response.set_cookie(COOKIE, tok, max_age=SESSION_TTL, httponly=True, secure=_secure(request), samesite="strict",
                        path="/")
    return {"ok": True, "client_key": p["client_key"], "memory_space": p["memory_space"]}


@router.get("/api/auth/me")
async def me(request: Request):
    if not ((enabled() and session_ok(request)) or (not enabled() and open_mode())):
        raise HTTPException(401, "سجّل الدخول أولًا.")
    p = profile() if enabled() else None
    return {"enabled": enabled(), "client_key": p and p["client_key"], "memory_space": p and p["memory_space"],
            "sessions": len(_sessions()) if enabled() else 0, "bot": bot_username() or None}


@router.post("/api/auth/logout")
async def logout(request: Request, response: Response):
    tok = request.cookies.get(COOKIE) or ""
    d = dict(_sessions())
    if d.pop(_sha(tok), None) is not None:
        _save_sessions(d)
    response.delete_cookie(COOKIE, path="/")
    return {"ok": True}


@router.post("/api/auth/logout-all")
async def logout_all(request: Request, response: Response):
    if not (enabled() and session_ok(request)):
        raise HTTPException(401, "سجّل الدخول أولًا.")
    _save_sessions({})
    response.delete_cookie(COOKIE, path="/")
    return {"ok": True}


def _link_telegram(tid: int, p: dict) -> None:
    """Sign-in proves the owner holds this Telegram account: link the bot to the owner's history (no pairing code)."""
    from . import telegram
    lk = telegram.link()
    owner = _sha(p["client_key"])
    if lk and lk.get("user_id") == tid and lk.get("owner") == owner:
        return
    new = {"chat_id": tid, "user_id": tid, "username": (lk or {}).get("username", ""), "owner": owner,
           "memory_space": p["memory_space"], "provider": (lk or {}).get("provider", "auto"),
           "approve_plan": bool((lk or {}).get("approve_plan")), "at": int(time.time())}
    telegram._save_link(new, "auth")
