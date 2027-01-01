"""Owner (instance admin) API: secrets vault, Google account (OAuth 2.0 + PKCE) and AGOS Mail (Gmail API).

Admin access: header X-Admin-Code equal to AGOS_ADMIN_CODE (at least 16 characters; compared in constant time). After 5
wrong codes from one address in 15 minutes, that address is refused for the rest of the window. Without AGOS_ADMIN_CODE
every admin route answers 503: nothing is open by default.

Google: the official Authorization Code flow with PKCE. The owner's password never passes through AGOS. The client
ID/secret are entered by the owner in Settings (stored in the vault), and the refresh token Google returns is stored in
the vault; it is revoked at Google on disconnect. Scopes are the minimum for AGOS Mail: identity + gmail.readonly +
gmail.send. Sending mail to anyone other than the connected account itself is not exposed here: it will go through
AGOS Requests (owner approval) — see docs/HANDOVER_2026-11-30.md.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import contextvars
import hashlib
import hmac
import json
import os
import re
import secrets as pysecrets
import time
from email.message import EmailMessage
from email.utils import getaddresses, parseaddr
from urllib.parse import quote, urlencode

import httpx
from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

from . import approvals, vault
from . import tools  # noqa: F401  the owner's admin tools are builtins app/tools.py registers (ports.install_builtin_tools)

router = APIRouter()
GOOGLE_TRANSPORT = None  # tests: an httpx.MockTransport standing in for Google
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me"
SCOPES = ("openid", "email", "profile", "https://www.googleapis.com/auth/gmail.readonly",
          "https://www.googleapis.com/auth/gmail.send")
STATE_TTL = 600
_STATES: dict[str, dict] = {}
_FAILS: dict[str, list[float]] = {}
_TOKEN: dict = {}
FAIL_WINDOW, FAIL_MAX = 900, 5
FAIL_MAX_ALL = 20  # report 9, H-4: wrong codes from every address together, so spreading guesses over IPs does not help
# review 2026-12-29 L-2: this global cap cannot be filled from the internet in production, since a code without a
# Telegram session is refused (401) before it is counted unless it comes from the server's own shell; and a signed-in
# owner never reaches the counter. Outside production it is the dev console's cap.
_FAILS_ALL: list[float] = []


# ------------------------------------------------------------------ admin gate
def _ip(request: Request) -> str:
    from .client_ip import client_ip  # cf-connecting-ip only from a trusted proxy (audit M-1)
    return client_ip(request)


def _fail_key(ip: str) -> str:
    """The lockout key: an IPv6 client is counted by its /64 (review 2026-12-29 L-2), since one host holds a whole
    /64 and could otherwise rotate addresses for fresh attempts."""
    import ipaddress  # noqa: PLC0415
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if a.version == 6:
        if a.ipv4_mapped is not None:
            return str(a.ipv4_mapped)
        return str(ipaddress.ip_network(f"{a}/64", strict=False))
    return str(a)


FAIL_KEYS_MAX = 10000


def _evict_oldest() -> None:
    """Over FAIL_KEYS_MAX keys, drop the keys whose newest failure is oldest. Clearing the whole table (as before
    review 2026-12-29 L-2) let an attacker who filled it erase every lockout, his own included."""
    over = len(_FAILS) - FAIL_KEYS_MAX
    if over <= 0:
        return
    for k in sorted(_FAILS, key=lambda k: max(_FAILS[k], default=0.0))[:over]:
        _FAILS.pop(k, None)


def require_admin(request: Request, code: str | None) -> str:
    from . import auth
    if auth.enabled() and auth.session_ok(request):  # the owner signed in with Telegram: the console is theirs
        return "owner:" + hashlib.sha256(_ip(request).encode()).hexdigest()[:8]
    want = os.environ.get("AGOS_ADMIN_CODE", "")
    if len(want) < 16:
        raise HTTPException(503, "إدارة AGOS غير مفعّلة على هذا الخادم (AGOS_ADMIN_CODE).")
    from .bootstrap import production  # noqa: PLC0415
    from .client_ip import local_cli  # noqa: PLC0415
    if production() and not local_cli(request):
        # report 9, H-4: a static code alone (no Telegram session) opened the vault from anywhere. In production the
        # code without a session is the emergency path of the server's own shell only; from the internet the owner
        # signs in with Telegram.
        raise HTTPException(401, "سجّل الدخول أولًا. رمز الإدارة وحده يُقبل من الخادم نفسه فقط.")
    ip, now = _ip(request), time.time()
    key = _fail_key(ip)
    fails = [t for t in _FAILS.get(key, []) if now - t < FAIL_WINDOW]
    _FAILS[key] = fails
    _FAILS_ALL[:] = [t for t in _FAILS_ALL if now - t < FAIL_WINDOW]
    if len(fails) >= FAIL_MAX or len(_FAILS_ALL) >= FAIL_MAX_ALL:
        raise HTTPException(429, "محاولات خاطئة كثيرة. حاول بعد 15 دقيقة.")
    if not code or not hmac.compare_digest(code.encode(), want.encode()):
        fails.append(now)
        _FAILS_ALL.append(now)
        _evict_oldest()
        raise HTTPException(401, "رمز الإدارة غير صحيح.")
    return "admin:" + hashlib.sha256(ip.encode()).hexdigest()[:8]


# ------------------------------------------------------------------ vault
class SecretIn(BaseModel):
    value: str = Field(min_length=1, max_length=vault.MAX_VALUE)


def _vault_call(fn, *a):
    try:
        return fn(*a)
    except vault.VaultError as e:
        raise HTTPException(400 if str(e) in ("bad_name", "bad_value") else 503, str(e)) from e


@router.get("/api/admin/session")
async def admin_session(request: Request, x_admin_code: str | None = Header(None)):
    require_admin(request, x_admin_code)
    return {"ok": True, "vault": vault.status(), "known": vault.KNOWN}


@router.get("/api/admin/secrets")
async def list_secrets(request: Request, x_admin_code: str | None = Header(None)):
    require_admin(request, x_admin_code)
    return {"secrets": _vault_call(vault.listing), "audit": _vault_call(vault.audit, 30), "vault": vault.status()}


@router.put("/api/admin/secrets/{name}")
async def put_secret(name: str, body: SecretIn, request: Request, x_admin_code: str | None = Header(None)):
    actor = require_admin(request, x_admin_code)
    if name == "GOOGLE_REFRESH_TOKEN" or name == "GOOGLE_ACCOUNT":
        raise HTTPException(400, "يُضبط هذا تلقائيًا عند ربط حساب Google.")
    if name in ("AUTH_SESSIONS", "OWNER_PROFILE", "TELEGRAM_LINK", "TELEGRAM_WEBHOOK_SECRET"):
        raise HTTPException(400, "يديره AGOS تلقائيًا ولا يُكتب يدويًا.")
    return {"secret": _vault_call(vault.put, name, body.value, actor)}  # the value is never echoed back


class RotateIn(BaseModel):
    value: str = Field(min_length=1, max_length=vault.MAX_VALUE)
    expires: int | None = None


class RevokeIn(BaseModel):
    reason: str = Field("", max_length=120)


class PolicyIn(BaseModel):
    service: str | None = Field(None, max_length=60)
    readers: list[str] | None = Field(None, max_length=20)
    expires: int | None = None
    clear_expiry: bool = False


_MANAGED = ("GOOGLE_REFRESH_TOKEN", "GOOGLE_ACCOUNT", "AUTH_SESSIONS", "OWNER_PROFILE", "TELEGRAM_LINK",
            "TELEGRAM_WEBHOOK_SECRET")


def _vault_kw(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except vault.VaultError as e:
        code = 404 if str(e) == "not_found" else 400 if str(e).startswith(("bad_", "same_")) else 503
        raise HTTPException(code, str(e)) from e


@router.post("/api/admin/secrets/{name}/rotate")
async def rotate_secret(name: str, body: RotateIn, request: Request, x_admin_code: str | None = Header(None)):
    """A new value (version + 1). The value is never echoed back."""
    actor = require_admin(request, x_admin_code)
    if name in _MANAGED:
        raise HTTPException(400, "يديره AGOS تلقائيًا ولا يُدوَّر يدويًا.")
    return {"secret": _vault_kw(vault.rotate, name, body.value, actor, expires=body.expires)}


@router.post("/api/admin/secrets/{name}/revoke")
async def revoke_secret(name: str, body: RevokeIn, request: Request, x_admin_code: str | None = Header(None)):
    """Deletes the value, keeps a tombstone; every later read is refused and audited."""
    actor = require_admin(request, x_admin_code)
    if name == "GOOGLE_REFRESH_TOKEN":
        raise HTTPException(400, "افصل حساب Google من صفحته: يُلغى الرمز لدى Google أيضًا.")
    if not _vault_kw(vault.revoke, name, actor, body.reason):
        raise HTTPException(404, "غير موجود أو ملغى مسبقًا")
    return {"secret": vault.describe(name)}


@router.put("/api/admin/secrets/{name}/policy")
async def secret_policy(name: str, body: PolicyIn, request: Request, x_admin_code: str | None = Header(None)):
    actor = require_admin(request, x_admin_code)
    return {"secret": _vault_kw(vault.set_policy, name, actor, service=body.service, readers=body.readers,
                                expires=body.expires, clear_expiry=body.clear_expiry)}


@router.get("/api/admin/vault/access-log")
async def vault_access_log(request: Request, x_admin_code: str | None = Header(None), limit: int = 200):
    require_admin(request, x_admin_code)
    return {"log": vault.access_log(max(1, min(limit, 1000))), "expiring": _vault_call(vault.expiring)}


@router.delete("/api/admin/secrets/{name}")
async def delete_secret(name: str, request: Request, x_admin_code: str | None = Header(None)):
    actor = require_admin(request, x_admin_code)
    if not _vault_call(vault.delete, name, actor):
        raise HTTPException(404, "غير موجود")
    return {"ok": True}


# ------------------------------------------------------------------ Google OAuth 2.0 (Authorization Code + PKCE)
GOOGLE = "server:google"  # the vault principal of this Google client (app/vault.py readers_of)


def _client(purpose: str = "oauth client") -> tuple[str, str]:
    cid = vault.read("GOOGLE_OAUTH_CLIENT_ID", GOOGLE, purpose) or os.environ.get("GOOGLE_OAUTH_CLIENT_ID", "")
    sec = vault.read("GOOGLE_OAUTH_CLIENT_SECRET", GOOGLE, purpose) or os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET", "")
    return cid, sec


def _client_configured() -> bool:
    """Presence only: nothing decrypted."""
    return ((vault.exists("GOOGLE_OAUTH_CLIENT_ID") or bool(os.environ.get("GOOGLE_OAUTH_CLIENT_ID")))
            and (vault.exists("GOOGLE_OAUTH_CLIENT_SECRET") or bool(os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET"))))


def google_account(purpose: str) -> dict:
    return json.loads(vault.read("GOOGLE_ACCOUNT", GOOGLE, purpose) or "{}")


def redirect_uri() -> str:
    return os.environ.get("AGOS_PUBLIC_URL", "http://localhost:8000").rstrip("/") + "/api/oauth/google/callback"


# F3 (#579 review B1/B2/H2): the one Google client. It is built only inside a registered builtin that the registry
# admitted (tool_contract.GATEWAY): the owner's mail tools, the account connect / disconnect, the mailbox reads.
# Anywhere else it refuses before any connection exists (tests/test_outbound_inventory.py proves each caller).
GOOGLE_ACCOUNT_TOOL, MAILBOX_TOOL = "google_account_admin", "owner_mailbox_read"
GOOGLE_GATEWAY_TOOLS = ("owner_mail_self_test", "approved_mail_send", "monitor_alert_mail", GOOGLE_ACCOUNT_TOOL,
                        MAILBOX_TOOL)


class OutsideGateway(HTTPException):
    """A Google call was asked for outside an admitted builtin: nothing was sent."""

    def __init__(self):
        super().__init__(403, "اتصال Google خارج سجل الأدوات وعقدها مرفوض؛ لم يُرسل شيء. [403|gateway:not_admitted]")


def _http(timeout: float = 20) -> httpx.AsyncClient:
    from . import tool_contract  # noqa: PLC0415
    if tool_contract.GATEWAY.get() not in GOOGLE_GATEWAY_TOOLS:
        raise OutsideGateway()
    return httpx.AsyncClient(timeout=timeout, transport=GOOGLE_TRANSPORT)


@router.get("/api/admin/google")
async def google_status(request: Request, x_admin_code: str | None = Header(None)):
    require_admin(request, x_admin_code)
    acct = google_account("status")
    return {"client_configured": _client_configured(), "connected": vault.exists("GOOGLE_REFRESH_TOKEN"),
            "email": acct.get("email", ""), "scopes": acct.get("scopes", []), "connected_at": acct.get("connected_at"),
            "redirect_uri": redirect_uri(), "requested_scopes": list(SCOPES)}


@router.post("/api/admin/google/start")
async def google_start(request: Request, x_admin_code: str | None = Header(None)):
    require_admin(request, x_admin_code)
    cid, sec = _client()
    if not (cid and sec):
        raise HTTPException(400, "أدخل GOOGLE_OAUTH_CLIENT_ID وGOOGLE_OAUTH_CLIENT_SECRET أولًا.")
    now = time.time()
    for k in [k for k, v in _STATES.items() if now - v["at"] > STATE_TTL]:
        _STATES.pop(k, None)
    state, verifier = pysecrets.token_urlsafe(32), pysecrets.token_urlsafe(64)
    _STATES[state] = {"verifier": verifier, "at": now}
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    q = {"client_id": cid, "redirect_uri": redirect_uri(), "response_type": "code", "scope": " ".join(SCOPES),
         "access_type": "offline", "prompt": "consent", "include_granted_scopes": "true", "state": state,
         "code_challenge": challenge, "code_challenge_method": "S256"}
    return {"auth_url": AUTH_URL + "?" + urlencode(q)}


@router.get("/api/oauth/google/callback")
async def google_callback(state: str = "", code: str = "", error: str = ""):
    """Google redirects the owner's browser here. Protected by the single-use, 10-minute, unguessable state."""
    st = _STATES.pop(state, None) if state else None
    if not st or time.time() - st["at"] > STATE_TTL:
        return RedirectResponse("/?google=bad_state#settings", status_code=303)
    if error or not code:
        return RedirectResponse(f"/?google={'denied' if error == 'access_denied' else 'error'}#settings", status_code=303)
    # the code and the PKCE verifier never become contract inputs: staged here under a one-time handle that only the
    # google_account_admin builtin consumes (the usage line, the receipt and the audit never see them)
    h = pysecrets.token_hex(16)
    _EXCHANGES[h] = {"code": code, "verifier": st["verifier"], "at": time.time()}
    try:
        res = await run_owner_effect(GOOGLE_ACCOUNT_TOOL, {"method": "exchange", "handle": h, "actor": "owner"},
                                     "owner", task=GOOGLE_ACCOUNT_TOOL, chain="exchange:" + h)
    finally:
        _EXCHANGES.pop(h, None)
    outcome = (res.get("receipt") or {}).get("outcome") if res.get("status") == "ok" else None
    if outcome not in ("connected", "exchange_failed", "no_refresh_token"):
        outcome = "error"
    return RedirectResponse(f"/?google={outcome}#settings", status_code=303)


_EXCHANGES: dict[str, dict] = {}
_OTP_FOUND: dict[str, dict] = {}  # one-time handle -> OTP candidates found by owner_mailbox_read (never in a receipt)


def take_otp_found(handle: str, challenge_id: str) -> list[tuple[str, str]]:
    """Once, for the challenge it was read for, within 60 s; anything else gets nothing."""
    for k in [k for k, v in _OTP_FOUND.items() if time.time() - v["at"] > 60]:
        _OTP_FOUND.pop(k, None)
    ex = _OTP_FOUND.pop(handle or "", None)
    if not ex or ex["challenge"] != challenge_id:
        return []
    return [(str(a), str(b)) for a, b in ex["found"]]


def google_account_policy(args: dict) -> str:
    """tool_contract.POLICIES: google_account_admin. A configured OAuth client; an exchange only of a staged handle."""
    if args.get("method") == "exchange":
        ex = _EXCHANGES.get(args.get("handle") or "")
        if not ex or time.time() - ex["at"] > STATE_TTL:
            return "no_staged_exchange"
        if not _client_configured():
            return "not_configured"
    return ""


def _service_receipt(tool: str, ok: bool, **facts) -> str:
    return json.dumps({"schema": OWNER_EFFECT_SCHEMA, "tool": tool, "ok": ok, **facts}, ensure_ascii=False,
                      sort_keys=True, default=str)


def _not_admitted(tool: str) -> str:
    from . import tool_contract  # noqa: PLC0415
    return (f"{tool_contract.ERROR_MARK}: {tool} يُشغَّل فقط عبر سجل الأدوات وعقدها؛ لم يُرسل شيء. "
            "[403|gateway:not_admitted]")


async def google_account_effect(spec: dict) -> str:
    """The google_account_admin builtin (app/tools.py): the code exchange + userinfo of a connect, or the revoke of a
    disconnect. Every destination is fixed here (TOKEN_URL, USERINFO_URL, REVOKE_URL); no token is in the receipt."""
    from . import tool_contract  # noqa: PLC0415
    if tool_contract.GATEWAY.get() != GOOGLE_ACCOUNT_TOOL:
        return _not_admitted(GOOGLE_ACCOUNT_TOOL)
    if spec.get("method") == "revoke":
        actor = str(spec.get("actor") or "owner")[:40]
        refresh = vault.read("GOOGLE_REFRESH_TOKEN", GOOGLE, "revoke at google")
        revoked = False
        if refresh:
            async with _http() as c:
                r = await c.post(REVOKE_URL, data={"token": refresh})
            revoked = r.status_code == 200
        del refresh
        vault.delete("GOOGLE_REFRESH_TOKEN", actor)
        vault.delete("GOOGLE_ACCOUNT", actor)
        _TOKEN.clear()
        return _service_receipt(GOOGLE_ACCOUNT_TOOL, True, method="revoke", revoked=revoked)
    ex = _EXCHANGES.pop(str(spec.get("handle") or ""), None)
    if not ex:
        return _service_receipt(GOOGLE_ACCOUNT_TOOL, False, method="exchange", outcome="error")
    cid, sec = _client()
    async with _http() as c:
        r = await c.post(TOKEN_URL, data={"code": ex["code"], "client_id": cid, "client_secret": sec,
                                          "redirect_uri": redirect_uri(), "grant_type": "authorization_code",
                                          "code_verifier": ex["verifier"]})
        del ex
        if r.status_code != 200:
            return _service_receipt(GOOGLE_ACCOUNT_TOOL, False, method="exchange", outcome="exchange_failed",
                                    http=r.status_code)
        tok = r.json()
        refresh = tok.get("refresh_token")
        if not refresh:
            return _service_receipt(GOOGLE_ACCOUNT_TOOL, False, method="exchange", outcome="no_refresh_token")
        u = await c.get(USERINFO_URL, headers={"authorization": f"Bearer {tok.get('access_token', '')}"})
    email = u.json().get("email", "") if u.status_code == 200 else ""
    vault.put("GOOGLE_REFRESH_TOKEN", refresh, "oauth")
    vault.put("GOOGLE_ACCOUNT", json.dumps({"email": email, "scopes": str(tok.get("scope", "")).split(),
                                            "connected_at": int(time.time())}), "oauth")
    _TOKEN.clear()
    _TOKEN.update(access=tok.get("access_token", ""), exp=time.time() + int(tok.get("expires_in", 0)) - 60)
    return _service_receipt(GOOGLE_ACCOUNT_TOOL, True, method="exchange", outcome="connected",
                            email_known=bool(email))


async def access_token() -> str:
    """A fresh Google access token from the stored refresh token (cached until a minute before it expires).

    The gateway is checked before the cache (ledger D-0006): the cached token used to be returned to any caller, so
    a token a builtin had fetched was readable outside the registry, and the refusal test passed or failed with
    whatever an earlier test in the same worker had left in _TOKEN."""
    from . import tool_contract  # noqa: PLC0415
    if tool_contract.GATEWAY.get() not in GOOGLE_GATEWAY_TOOLS:
        raise OutsideGateway()
    if _TOKEN.get("access") and time.time() < _TOKEN.get("exp", 0):
        return _TOKEN["access"]
    refresh = vault.read("GOOGLE_REFRESH_TOKEN", GOOGLE, "refresh access token")
    if not refresh:
        raise HTTPException(409, "حساب Google غير مربوط.")
    cid, sec = _client("refresh access token")
    async with _http() as c:
        r = await c.post(TOKEN_URL, data={"client_id": cid, "client_secret": sec, "refresh_token": refresh,
                                          "grant_type": "refresh_token"})
    if r.status_code != 200:
        raise HTTPException(502, "رفضت Google تجديد الرمز: أعد ربط الحساب.")
    tok = r.json()
    _TOKEN.update(access=tok["access_token"], exp=time.time() + int(tok.get("expires_in", 3600)) - 60)
    return _TOKEN["access"]


@router.post("/api/admin/google/disconnect")
async def google_disconnect(request: Request, x_admin_code: str | None = Header(None)):
    actor = require_admin(request, x_admin_code)
    res = await run_owner_effect(GOOGLE_ACCOUNT_TOOL, {"method": "revoke", "actor": actor[:40]}, actor,
                                 task=GOOGLE_ACCOUNT_TOOL, chain="revoke:" + pysecrets.token_hex(8))
    if res["status"] != "ok":
        raise HTTPException(res.get("http") or 502, res.get("error") or "gateway")
    return {"ok": True, "revoked_at_google": res["receipt"].get("revoked") is True}


# ------------------------------------------------------------------ AGOS Mail (Gmail API)
def _hdr(msg: dict, name: str) -> str:
    for h in msg.get("payload", {}).get("headers", []):
        if h.get("name", "").lower() == name.lower():
            return h.get("value", "")
    return ""


@router.get("/api/admin/mail/inbox")
async def mail_inbox(request: Request, limit: int = 10, q: str = "", x_admin_code: str | None = Header(None)):
    actor = require_admin(request, x_admin_code)
    res = await run_owner_effect(MAILBOX_TOOL, {"method": "inbox", "limit": max(1, min(int(limit), 25)), "q": q[:200],
                                                "actor": actor[:40]}, actor, task=MAILBOX_TOOL,
                                 chain="inbox:" + pysecrets.token_hex(8))
    if res["status"] != "ok":
        raise HTTPException(res.get("http") or 502, res.get("error") or "gateway")
    rec = res["receipt"]
    if not rec["ok"]:
        raise HTTPException(int(rec.get("http") or 502), str(rec.get("error") or "Gmail")[:200])
    return {"messages": rec.get("messages") or []}


def mailbox_policy(args: dict) -> str:
    """tool_contract.POLICIES: owner_mailbox_read. The mailbox exists; a lookup only of an in_doubt mail.send request;
    an OTP read only of a waiting challenge (the query and the senders come from the stored challenge)."""
    m = args.get("method")
    if m == "otp_find":
        from . import operations  # noqa: PLC0415
        op = operations.get(args.get("challenge_id") or "")
        return "" if op and op.get("kind") == "otp" and op.get("status") == "waiting" else "challenge_not_waiting"
    if not vault.exists("GOOGLE_REFRESH_TOKEN"):
        return "not_connected"
    if m == "sent_lookup":
        r = approvals.get(args.get("request_id") or "")
        return "" if r and r.get("kind") == "mail.send" and r.get("status") == "in_doubt" else "not_reconcilable"
    return ""


async def mailbox_effect(spec: dict) -> str:
    """The owner_mailbox_read builtin (app/tools.py). Reads only; never sends."""
    from . import tool_contract  # noqa: PLC0415
    if tool_contract.GATEWAY.get() != MAILBOX_TOOL:
        return _not_admitted(MAILBOX_TOOL)
    m = spec.get("method")
    if m == "otp_find":
        from . import mail_otp  # noqa: PLC0415
        try:
            found = await mail_otp.find_candidates(str(spec.get("challenge_id") or ""))
        except mail_otp.OtpError as e:
            return _service_receipt(MAILBOX_TOOL, False, method=m, error=str(e)[:80])
        # The codes never enter the receipt (it is returned, audited and redacted like any tool output): they stay
        # in this process under a one-time handle that mail_otp._find_via_gateway takes, bound to the challenge.
        h = pysecrets.token_urlsafe(18)
        _OTP_FOUND[h] = {"challenge": str(spec.get("challenge_id") or ""), "found": list(found), "at": time.time()}
        return _service_receipt(MAILBOX_TOOL, True, method=m, handle=h, count=len(found),
                                messages=[hashlib.sha256(a.encode()).hexdigest()[:16] for a, _ in found])
    if m == "sent_lookup":
        rid = str(spec.get("request_id") or "")
        r = approvals.get(rid) or {}
        p = r.get("payload") or {}
        acct = google_account("reconcile mail")
        try:
            tok = await access_token()
            found = await resolve_unclear_send(request_message_id(rid), sender=acct.get("email", ""), to=p.get("to", ""),
                                               token=tok, unclear="reconcile")
        except Exception as e:  # noqa: BLE001 - nothing proves it either way
            why = str(e)[:300] if isinstance(e, MailOutcomeUnknown) else f"reconcile error: {type(e).__name__}"
            return _service_receipt(MAILBOX_TOOL, False, method=m, why=why)
        return _service_receipt(MAILBOX_TOOL, True, method=m, found=found)
    try:
        return _service_receipt(MAILBOX_TOOL, True, method="inbox",
                                messages=await _inbox(int(spec.get("limit") or 10), str(spec.get("q") or "")))
    except HTTPException as e:
        return _service_receipt(MAILBOX_TOOL, False, method="inbox", http=e.status_code, error=str(e.detail)[:200])


async def _inbox(limit: int, q: str) -> list[dict]:
    tok = await access_token()
    h = {"authorization": f"Bearer {tok}"}
    async with _http() as c:
        r = await c.get(f"{GMAIL}/messages", params={"maxResults": max(1, min(limit, 25)), "q": q[:200]}, headers=h)
        if r.status_code != 200:
            raise HTTPException(502, f"Gmail: {r.status_code}")
        out = []
        for m in r.json().get("messages", []):
            d = await c.get(f"{GMAIL}/messages/{m['id']}", params={"format": "metadata",
                                                                   "metadataHeaders": ["From", "Subject", "Date"]}, headers=h)
            if d.status_code == 200:
                j = d.json()
                out.append({"id": j["id"], "from": _hdr(j, "From"), "subject": _hdr(j, "Subject"),
                            "date": _hdr(j, "Date"), "snippet": j.get("snippet", "")[:200],
                            "unread": "UNREAD" in j.get("labelIds", [])})
    return out


class GmailSendError(HTTPException):
    """Gmail answered messages.send with a non-200 status (`status`). Still an HTTPException(502) for the callers that
    only report it."""

    def __init__(self, status: int):
        super().__init__(502, f"Gmail: {status}")
        self.status = status


class GmailUnclearReply(Exception):
    """Gmail answered messages.send with 200 but without a message id (or a body that is not JSON): no receipt, so no
    claim of success. Not an HTTPException: callers must not report it as a refusal either."""


# Statuses after which Gmail has, by the API's contract, rejected the request without sending: malformed (400),
# unauthenticated (401), forbidden/quota (403), not found (404), too large (413), rate-limited (429). Anything else
# (5xx, 408, 409, an unexpected 2xx/3xx) leaves the outcome unknown: the message may have been accepted.
GMAIL_DEFINITE_REFUSAL = frozenset({400, 401, 403, 404, 413, 429})


# Every message AGOS sends goes through gmail_send, and gmail_send sends only (a) inside a guarded effects-ledger slot
# of one of LEDGER_MAIL_TOOLS (tool_contract.run sets effects.ACTIVE after the ledger recorded the intent), or (b)
# under one of the declared, registered out-of-ledger paths in tool_registry.UNLEDGERED_EFFECTS, each send audited.
# Anything else is refused before a message is even built (MailOutsideLedger): there is no silent side path.
LEDGER_MAIL_TOOLS = ("owner_mail_self_test", "approved_mail_send", "monitor_alert_mail")
_UNLEDGERED: contextvars.ContextVar[str] = contextvars.ContextVar("agos_unledgered_mail", default="")


class MailOutsideLedger(RuntimeError):
    """A send was attempted outside the effects ledger and outside every declared path: nothing was sent."""


@contextlib.contextmanager
def unledgered_mail(path: str):
    """A declared out-of-ledger mail path (tool_registry.UNLEDGERED_EFFECTS). The register is empty since roadmap 1.7
    (the monitor's alert mail runs through the ledger, monitor_alert_mail): every name is refused today. Kept so that a
    future exception has to be declared, listed and audited, never silent."""
    from . import tool_registry
    if path not in tool_registry.UNLEDGERED_EFFECTS:
        raise MailOutsideLedger(f"undeclared mail path {path!r}")
    t = _UNLEDGERED.set(path)
    try:
        yield
    finally:
        _UNLEDGERED.reset(t)


def _mail_gate() -> str:
    from . import effects, tool_registry
    act = effects.ACTIVE.get()
    if act and act[0] and act[1] in LEDGER_MAIL_TOOLS:
        return "ledger:" + act[1]
    path = _UNLEDGERED.get()
    if path and path in tool_registry.UNLEDGERED_EFFECTS:
        tool_registry.audit("unledgered_send", path, "server", "mail (outside the effects ledger, declared)")
        return "declared:" + path
    raise MailOutsideLedger("لا يُرسل بريد خارج سجل الآثار (effects ledger).")


async def gmail_send(to: str, subject: str, body: str, extra: dict | None = None, *, token: str | None = None) -> dict:
    """Sends one message from the connected account, only through the effects ledger or a declared path (see
    _mail_gate). `token`: an access token the caller already obtained, so that a token failure precedes the send."""
    _mail_gate()  # before anything: a refused send never builds or sends a message
    acct = google_account("send mail")
    if not acct.get("email"):
        raise HTTPException(409, "حساب Google غير مربوط.")
    tok = token or await access_token()
    m = EmailMessage()
    m["To"], m["From"], m["Subject"] = to, acct["email"], subject
    for k, v in (extra or {}).items():
        m[k] = v
    m.set_content(body)
    raw = base64.urlsafe_b64encode(m.as_bytes()).decode()
    async with _http() as c:
        r = await c.post(f"{GMAIL}/messages/send", json={"raw": raw}, headers={"authorization": f"Bearer {tok}"})
    if r.status_code != 200:
        raise GmailSendError(r.status_code)
    try:
        j = r.json()
    except ValueError:
        j = {}
    if not isinstance(j, dict) or not j.get("id"):
        raise GmailUnclearReply("200 without a message id")
    return {"id": j.get("id"), "thread_id": j.get("threadId"), "to": to, "from": acct["email"]}


async def gmail_labels(msg_id: str) -> list[str]:
    """The labels Gmail shows for a message of the connected account (format=minimal: no content is read)."""
    tok = await access_token()
    async with _http() as c:
        r = await c.get(f"{GMAIL}/messages/{quote(msg_id, safe='')}", params={"format": "minimal"},
                        headers={"authorization": f"Bearer {tok}"})
    if r.status_code != 200:
        raise HTTPException(502, f"Gmail: {r.status_code}")
    return [str(x) for x in (r.json().get("labelIds") or [])]


class GmailBadResponse(Exception):
    """Gmail answered 200 with a body that is not the expected JSON shape (not JSON, not an object, a field of the
    wrong type, another message's id, a further result page). It proves nothing either way: inconclusive."""


# One lookup asks for up to this many candidates. A further page (nextPageToken) or a full page means the candidate
# list may be incomplete, so uniqueness cannot be decided: inconclusive. More than one candidate is in_doubt anyway.
MAIL_LOOKUP_MAX = 10


def _json_obj(r: httpx.Response) -> dict:
    try:
        j = r.json()
    except ValueError as e:
        raise GmailBadResponse("not JSON") from e
    if not isinstance(j, dict):
        raise GmailBadResponse("not a JSON object")
    return j


async def gmail_find_sent(message_id_header: str, *, token: str | None = None) -> list[str]:
    """Gmail ids of ALL the account's SENT messages whose RFC 822 Message-ID is `message_id_header` (no content is
    read). `in:sent` is required: a Message-ID is chosen by whoever writes the message, so an incoming message may
    carry the same one (roadmap P0). Every hit is only a candidate (see resolve_unclear_send).
    Raises GmailBadResponse if the answer is malformed or may be incomplete (another page, a full page)."""
    tok = token or await access_token()
    async with _http() as c:
        r = await c.get(f"{GMAIL}/messages", params={"q": f"in:sent rfc822msgid:{message_id_header}",
                                                    "maxResults": MAIL_LOOKUP_MAX},
                        headers={"authorization": f"Bearer {tok}"})
    if r.status_code != 200:
        raise HTTPException(502, f"Gmail: {r.status_code}")
    j = _json_obj(r)
    msgs = j.get("messages", [])
    if not isinstance(msgs, list) or not all(isinstance(m, dict) and isinstance(m.get("id"), str) and m["id"]
                                             for m in msgs):
        raise GmailBadResponse("search: unexpected shape")
    if j.get("nextPageToken") or len(msgs) >= MAIL_LOOKUP_MAX:
        raise GmailBadResponse("search: the candidate list may be incomplete")
    return [m["id"] for m in msgs]


async def gmail_mailbox(*, token: str) -> str:
    """The address of the mailbox this token really reads (users/me/profile), lower-cased: the account identity that a
    lookup or read-back proves something about. Not the address stored at connect time."""
    async with _http() as c:
        r = await c.get(f"{GMAIL}/profile", headers={"authorization": f"Bearer {token}"})
    if r.status_code != 200:
        raise HTTPException(502, f"Gmail: {r.status_code}")
    addr = _json_obj(r).get("emailAddress")
    if not isinstance(addr, str) or "@" not in addr:
        raise GmailBadResponse("profile: no emailAddress")
    return addr.strip().lower()


async def gmail_metadata(msg_id: str, *, token: str) -> dict:
    """Labels and the Message-ID/From/To headers of one message (format=metadata: the body is never read).
    Raises GmailBadResponse on an unexpected shape."""
    async with _http() as c:
        r = await c.get(f"{GMAIL}/messages/{quote(msg_id, safe='')}",
                        params={"format": "metadata", "metadataHeaders": ["Message-ID", "From", "To"]},
                        headers={"authorization": f"Bearer {token}"})
    if r.status_code != 200:
        raise HTTPException(502, f"Gmail: {r.status_code}")
    j = _json_obj(r)
    labels, payload = j.get("labelIds"), j.get("payload")
    headers = payload.get("headers") if isinstance(payload, dict) else None
    if (not isinstance(labels, list) or not all(isinstance(x, str) for x in labels) or not isinstance(headers, list)
            or not all(isinstance(h, dict) and isinstance(h.get("name"), str) and isinstance(h.get("value"), str)
                       for h in headers)):
        raise GmailBadResponse("metadata: unexpected shape")
    if j.get("id") != msg_id:
        raise GmailBadResponse("metadata: another message id")
    return {"id": msg_id, "labels": list(labels),
            "message_id": _hdr(j, "Message-ID").strip(), "from": parseaddr(_hdr(j, "From"))[1].strip().lower(),
            "to": sorted({a.strip().lower() for _, a in getaddresses([_hdr(j, "To")]) if a.strip()})}


def sent_proof_problems(meta: dict, *, message_id_header: str, sender: str, to: str, mailbox: str) -> list[str]:
    """Deterministic checks that a read-back is evidence that AGOS's account sent this exact message (no LLM).
    An empty list means: exact Message-ID, From is the connected account, To is exactly the intended recipient, the
    token's mailbox is the connected account, and Gmail shows the SENT label."""
    sender, to = sender.strip().lower(), to.strip().lower()
    out = []
    if meta.get("message_id") != message_id_header:
        out.append("message_id_mismatch")
    if mailbox != sender:
        out.append("mailbox_mismatch")
    if meta.get("from") != sender:
        out.append("sender_mismatch")
    if meta.get("to") != [to]:
        out.append("recipient_mismatch")
    if "SENT" not in (meta.get("labels") or []):
        out.append("no_sent_label")
    return out


def sent_proof(meta: dict, mailbox: str) -> dict:
    return {"message_id": meta["message_id"], "from": meta["from"], "to": meta["to"], "mailbox": mailbox,
            "sent_label": "SENT" in meta["labels"]}


async def sent_candidates(message_id_header: str, *, sender: str, to: str, token: str) -> tuple[str, list[dict]]:
    """One complete lookup: the token's mailbox and EVERY sent message carrying the Message-ID, each with what
    sent_proof_problems() finds (empty = it passes). Raises on any Gmail or parsing error: inconclusive."""
    mailbox = await gmail_mailbox(token=token)
    out = []
    for gid in await gmail_find_sent(message_id_header, token=token):
        meta = await gmail_metadata(gid, token=token)
        out.append({**meta, "problems": sent_proof_problems(meta, message_id_header=message_id_header, sender=sender,
                                                            to=to, mailbox=mailbox)})
    return mailbox, out


async def resolve_unclear_send(message_id_header: str, *, sender: str, to: str, token: str, unclear: str) -> dict:
    """After an answer that leaves the send open: look the message up in EVERY lookup of MAIL_LOOKUP_DELAYS (never
    stopping at the first hit, since Gmail's index can lag). It is resolved only if every lookup completed, all of
    them together saw exactly ONE candidate, the last lookup still sees it, and it passed every check each time.
    Anything else raises MailOutcomeUnknown (never a resend): no candidate, several in one lookup or across lookups
    (even if only one passes), a candidate that fails a check, or any lookup that failed in any way (HTTP,
    transport, malformed or incomplete answer)."""
    # The whole window is always used (review of #511): Gmail's index can lag, so a second message with the same
    # Message-ID may appear only in a later lookup. Every lookup must complete, and the union of the candidates seen
    # across all of them must be exactly one message, seen in the last lookup, passing every check each time.
    seen: dict[str, list[dict]] = {}
    mailbox, n, cands = "", len(MAIL_LOOKUP_DELAYS), []
    for i, wait in enumerate(MAIL_LOOKUP_DELAYS):
        if wait:
            await asyncio.sleep(wait)
        try:
            mailbox, cands = await sent_candidates(message_id_header, sender=sender, to=to, token=token)
        except Exception as e:  # noqa: BLE001 - any failure of the lookup is inconclusive, never a verdict
            raise MailOutcomeUnknown(f"{unclear}; lookup {i + 1}/{n} failed ({type(e).__name__})") from e
        if len(cands) > 1:
            ok = sum(1 for m in cands if not m["problems"])
            raise MailOutcomeUnknown(f"{unclear}; {len(cands)} sent messages carry the Message-ID ({ok} pass the "
                                     f"checks, lookup {i + 1}/{n})")
        for m in cands:
            seen.setdefault(m["id"], []).append(m)
        if len(seen) > 1:
            raise MailOutcomeUnknown(f"{unclear}; {len(seen)} different sent messages carry the Message-ID across "
                                     f"lookups (up to {i + 1}/{n})")
    if not seen:
        raise MailOutcomeUnknown(f"{unclear}; not found by Message-ID after {n} lookups")
    if not cands:
        raise MailOutcomeUnknown(f"{unclear}; the candidate is no longer found in lookup {n}/{n}")
    bad = sorted({p for m in next(iter(seen.values())) for p in m["problems"]})
    if bad:
        raise MailOutcomeUnknown(f"{unclear}; the only candidate fails: {','.join(bad)}")
    m = cands[0]
    return {"message_id": m["id"], "thread_id": None, "resolved_by": "in:sent rfc822msgid", "unclear_answer": unclear,
            "proof": sent_proof(m, mailbox)}


async def confirm_sent(gid: str, message_id_header: str, *, sender: str, to: str, token: str) -> dict:
    """Read-back after Gmail returned an id. Returns {"state": "confirmed", proof} when every check passes, or
    {"state": "accepted", "confirm_error"} when the read-back itself was inconclusive (an HTTP, transport or parsing
    error: Gmail's id is the only evidence, so accepted, never confirmed). A read-back that contradicts the send (no
    SENT label, other headers, other mailbox) raises MailOutcomeUnknown: not a note on an accepted receipt."""
    try:
        mailbox = await gmail_mailbox(token=token)
        meta = await gmail_metadata(gid, token=token)
    except Exception as e:  # noqa: BLE001 - an inconclusive read-back is never a verdict either way
        return {"state": "accepted", "confirm_error": type(e).__name__}
    probs = sent_proof_problems(meta, message_id_header=message_id_header, sender=sender, to=to, mailbox=mailbox)
    if probs:
        raise MailOutcomeUnknown(f"read-back of {gid} contradicts the send: {','.join(probs)}")
    return {"state": "confirmed", "confirmed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "labels": [x for x in meta["labels"] if x in ("SENT", "INBOX", "UNREAD")], "proof": sent_proof(meta, mailbox)}


class MailOutcomeUnknown(Exception):
    """The send request may have reached Gmail and nothing proves either way: raised so that the tool contract records
    the effect as unknown (in_doubt). The ledger then never sends again under this key; the owner decides."""


MAIL_TEST_SUBJECT = "AGOS Mail: رسالة اختبار"
# Waits (seconds) before each Message-ID lookup after an unclear answer: Gmail's search index may lag a just-accepted
# message. The total stays far below the tool contract's 40 s timeout.
MAIL_LOOKUP_DELAYS = (0.0, 2.0, 5.0)


def mail_test_message_id(key: str) -> str:
    """The Message-ID of the test message for this idempotency key: deterministic, so an unknown outcome can be
    resolved by looking the message up in the account (never by sending again)."""
    return f"<agos-mt-{hashlib.sha256(b'agos-mail-test-v1|' + key.encode()).hexdigest()[:32]}@agos.invalid>"  # one line


async def mail_self_test(spec: dict) -> str:
    """The owner_mail_self_test builtin (reached only through tool_registry/tool_contract with the effects ledger, from
    mail_test below). Sends one message from the connected account to itself and returns a receipt (JSON text):
    - "accepted": Gmail returned a message id and the read-back could not be done (Gmail's id is the only evidence).
    - "confirmed": the message was read back (by id, or found with `in:sent` by its Message-ID after an unclear answer)
      and every check of sent_proof_problems() passed: exact Message-ID, sender, recipient, mailbox, SENT label.
      A read-back that contradicts the send is not a note on an accepted receipt: it raises MailOutcomeUnknown.
    How each send outcome is classified (owner review of PR #506):
    - nothing left AGOS (no account, no token, connection refused before the request was sent), or Gmail answered
      with a status in GMAIL_DEFINITE_REFUSAL: an error text, the ledger marks it failed, and the same key may try
      again;
    - anything else (5xx, a lost answer, a 200 without an id): the message may have been accepted. It is looked up by
      its deterministic Message-ID: exactly one verified sent message resolves it (no second send); anything else raises
      MailOutcomeUnknown, so the ledger records "unknown" and never sends again under this key. Not finding it is
      not proof that it was not accepted."""
    from . import effects
    acct = google_account("mail test")
    to, key = str(spec.get("to") or ""), str(spec.get("idempotency_key") or "")
    if not acct.get("email") or to != acct["email"]:
        return "خطأ: حساب Google المربوط تغيّر منذ الطلب؛ لم يُرسل شيء."
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    mid = mail_test_message_id(key)
    try:
        tok = await access_token()  # a token failure happens before anything is sent: a definite failure
    except HTTPException as e:
        return f"خطأ: تعذّر الحصول على إذن Google ({e.detail}). لم يُرسل شيء."
    except httpx.HTTPError as e:
        return f"خطأ: تعذّر الحصول على إذن Google ({type(e).__name__}). لم يُرسل شيء."
    unclear = ""
    try:
        sent = await gmail_send(to, MAIL_TEST_SUBJECT,
                                f"رسالة اختبار من AGOS في {now}.\nمفتاح الطلب: {key[:8]}…\nلا حاجة للرد.",
                                {"Message-ID": mid, "X-AGOS-Idempotency-Key": hashlib.sha256(key.encode()).hexdigest()[:32]},
                                token=tok)
    except GmailUnclearReply as e:
        unclear, sent = str(e), None
    except GmailSendError as e:
        if e.status in GMAIL_DEFINITE_REFUSAL:
            return f"خطأ: رفض Gmail الإرسال (HTTP {e.status}). لم يُقبل شيء."
        unclear, sent = f"HTTP {e.status}", None
    except (httpx.ConnectError, httpx.ConnectTimeout) as e:  # the connection was never made: nothing was sent
        return f"خطأ: تعذّر الاتصال بـ Gmail ({type(e).__name__}). لم يُرسل شيء."
    except httpx.HTTPError as e:  # the request may have left (write, read, protocol): unknown
        unclear, sent = type(e).__name__, None
    rec = {"schema": "agos-mail-test-v1", "state": "accepted", "to": to, "message_id_header": mid,
           "idempotency_key_sha": hashlib.sha256(key.encode()).hexdigest()[:32], "accepted_at": now}
    if unclear:  # only a verified sent message resolves it; otherwise MailOutcomeUnknown (the ledger holds the key)
        rec.update(await resolve_unclear_send(mid, sender=acct["email"], to=to, token=tok, unclear=unclear))
        rec.update(state="confirmed", confirmed_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    else:
        rec.update(message_id=sent["id"], thread_id=sent["thread_id"])
        rec.update(await confirm_sent(sent["id"], mid, sender=acct["email"], to=to, token=tok))
    rec["mac"] = effects.mac({k: v for k, v in rec.items() if k != "mac"})
    return json.dumps(rec, ensure_ascii=False, sort_keys=True)


_IDEM = re.compile(r"^[A-Za-z0-9_-]{16,128}$")


@router.post("/api/admin/mail/test")
async def mail_test(request: Request, x_admin_code: str | None = Header(None),
                    idempotency_key: str | None = Header(None)):
    """Sends one message from the connected account to itself (no one else is mailed), as an owner-authorized
    external action: through the tool registry (owner_mail_self_test, its tier and contract) and the effects ledger,
    under the owner's Idempotency-Key. The same key again never sends twice: a finished send is replayed with its
    receipt; an unknown outcome (crash/timeout mid-send) is held for the owner, not retried. Without a key the server
    issues one (returned) so that a retry can reuse it. The answer says "accepted" (Gmail took it) or "confirmed"
    (read back with the SENT label)."""
    actor = require_admin(request, x_admin_code)
    acct = google_account("mail test")
    if not acct.get("email"):
        raise HTTPException(409, "حساب Google غير مربوط.")
    key = idempotency_key or pysecrets.token_urlsafe(24)
    if not _IDEM.match(key):
        raise HTTPException(400, "Idempotency-Key: من 16 إلى 128 حرفًا (A-Z a-z 0-9 _ -).")
    from . import approvals, effects, receipts, tool_contract, tool_registry
    spec = tool_registry.get("owner_mail_self_test")
    eff = tool_registry.effective(spec) if spec else None
    if eff is None or eff.tier == "forbidden":
        raise HTTPException(409, "أداة اختبار البريد محظورة بقرار المالك.")
    chain = "owner-mail-test:" + hashlib.sha256(key.encode()).hexdigest()[:40]
    toks = (effects.CHAIN.set(chain), effects.SLOTS.set({}), receipts.TASK.set("mail_test"),
            # a run id per request: the contract's per-run call limit counts this request, not every retry of the
            # key (a retry beyond it would be refused instead of replayed); the ledger slot is keyed by the chain
            approvals.RUN_ID.set("owner-mail-test:" + pysecrets.token_hex(8)), tool_contract.LAST_STATUS.set(""))
    try:
        out = await tool_registry.run_owner_action(eff, {"to": acct["email"], "idempotency_key": key})
        status = tool_contract.LAST_STATUS.get()
    finally:
        for var, t in zip((effects.CHAIN, effects.SLOTS, receipts.TASK, approvals.RUN_ID, tool_contract.LAST_STATUS),
                          toks):
            var.reset(t)
    tool_registry.audit("owner_mail_test", "owner_mail_self_test", actor, status or "error", run_id=chain)
    if status in ("ok", "replayed"):
        rec = json.loads(out)
        return {"ok": True, "state": rec["state"], "replayed": status == "replayed", "id": rec["message_id"],
                "to": rec["to"], "idempotency_key": key, "receipt": rec}
    if status in ("in_doubt", "held", "replay_conflict"):
        raise HTTPException(409, {"code": status, "idempotency_key": key, "message":
                                  "إرسال سابق بهذا المفتاح نتيجته غير معروفة أو تختلف مدخلاته؛ لم يُرسل شيء جديد. "
                                  "تحقق من «المرسل» في Gmail، والقرار في «طلبات AGOS»."})
    if status == "error":  # the ledger knows whether this error was a definite failure or an unknown outcome
        try:
            rows = [r for r in await effects.chain_effects(chain) if r.get("tool") == "owner_mail_self_test"]
        except Exception:  # noqa: BLE001 - unreadable now: report the error below; the ledger still holds the key
            rows = []
        if rows and rows[-1].get("status") == "unknown":
            raise HTTPException(409, {"code": "in_doubt", "idempotency_key": key, "message":
                                      "قد يكون Gmail قبل الرسالة ولا دليل على ذلك أو على عكسه؛ لن تُرسل مرة أخرى بهذا "
                                      "المفتاح. تحقق من «المرسل» في Gmail، والقرار في «طلبات AGOS»."})
    if status == "refused":
        raise HTTPException(503, {"code": "ledger_unavailable", "message": "تعذّر تسجيل الإجراء قبل تنفيذه؛ لم يُرسل شيء."})
    raise HTTPException(502, {"code": status or "error", "idempotency_key": key, "message": out[:300]})


# ------------------------------------------------------------------ monitor alert mail (roadmap 1.7)
MONITOR_ALERT_TOOL = "monitor_alert_mail"
MONITOR_ALERT_TASK = "monitor_alert"
_ALERT_ID = re.compile(r"^[0-9a-f]{32,64}$")


def monitor_alert_chain(alert_id: str) -> str:
    """The effects-ledger chain of one monitor alert: derived from the alert id only (app/monitor.py alert_id(): the
    check time and the exact changes), so a retry, a second notifier or a re-entry of the same alert is one slot."""
    return "monitor-alert:" + hashlib.sha256(b"agos-monitor-alert-v1|" + alert_id.encode()).hexdigest()[:40]


def monitor_alert_effect_key(alert_id: str) -> str:
    from . import effects
    return effects.key(monitor_alert_chain(alert_id), MONITOR_ALERT_TASK, MONITOR_ALERT_TOOL, 1)


def monitor_alert_message_id(alert_id: str) -> str:
    """Deterministic per alert: an unclear answer is resolved by a verified lookup, never by sending again."""
    return f"<agos-ma-{hashlib.sha256(b'agos-monitor-alert-v1|' + alert_id.encode()).hexdigest()[:32]}@agos.invalid>"


async def monitor_alert_mail(spec: dict) -> str:
    """The monitor_alert_mail builtin: reached only from send_monitor_alert below, through tool_registry and
    tool_contract.run, i.e. after the effects ledger recorded the intent under monitor_alert_effect_key(alert id).
    The recipient is never an input: it is always the connected account itself (self-addressed, nobody else is ever
    mailed). Outcomes as mail_self_test: an error text = evidence that nothing was sent (failed); a receipt (JSON) =
    Gmail returned an id or one verified sent message was found; MailOutcomeUnknown = unknown (never re-sent)."""
    from . import effects
    alert_id = str(spec.get("alert_id") or "")
    subject, body = str(spec.get("subject") or ""), str(spec.get("body") or "")
    if not _ALERT_ID.match(alert_id) or effects.CHAIN.get() != monitor_alert_chain(alert_id):
        return "خطأ: تنبيه المراقبة يُرسل فقط من مساره في سجل الآثار. لم يُرسل شيء."
    acct = google_account("monitor alert")
    to = acct.get("email") or ""
    if not to:
        return "خطأ: حساب Google غير مربوط. لم يُرسل شيء."
    mid, now = monitor_alert_message_id(alert_id), time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    act = effects.ACTIVE.get() or ("", "")
    try:
        tok = await access_token()
    except HTTPException as e:
        return f"خطأ: تعذّر الحصول على إذن Google ({e.detail}). لم يُرسل شيء."
    except httpx.HTTPError as e:
        return f"خطأ: تعذّر الحصول على إذن Google ({type(e).__name__}). لم يُرسل شيء."
    unclear, sent = "", None
    try:
        sent = await gmail_send(to, subject, body, {"Message-ID": mid, "X-AGOS-Alert": alert_id[:32]}, token=tok)
    except MailOutsideLedger as e:  # raised before anything is built or sent
        return f"خطأ: {e} لم يُرسل شيء."
    except GmailUnclearReply as e:
        unclear = str(e)
    except GmailSendError as e:
        if e.status in GMAIL_DEFINITE_REFUSAL:
            return f"خطأ: رفض Gmail الإرسال (HTTP {e.status}). لم يُقبل شيء."
        unclear = f"HTTP {e.status}"
    except (httpx.ConnectError, httpx.ConnectTimeout) as e:
        return f"خطأ: تعذّر الاتصال بـ Gmail ({type(e).__name__}). لم يُرسل شيء."
    except httpx.HTTPError as e:  # the request may have left: unknown
        unclear = type(e).__name__
    except Exception as e:  # noqa: BLE001 - anything unexpected after the request may have left: unknown, not failed
        unclear = f"unexpected {type(e).__name__}"
    rec = {"schema": "agos-monitor-alert-v1", "state": "accepted", "alert_id": alert_id, "effect_key": act[0],
           "to": to, "message_id_header": mid, "accepted_at": now}
    if unclear:  # only a verified sent message resolves it; otherwise MailOutcomeUnknown (the ledger holds the key)
        rec.update(await resolve_unclear_send(mid, sender=to, to=to, token=tok, unclear=unclear))
        rec.update(state="confirmed", confirmed_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    else:
        rec.update(message_id=sent["id"], thread_id=sent["thread_id"])
        rec.update(await confirm_sent(sent["id"], mid, sender=to, to=to, token=tok))
    rec["verification"] = rec.get("state")
    rec["mac"] = effects.mac({k: v for k, v in rec.items() if k != "mac"})
    return json.dumps(rec, ensure_ascii=False, sort_keys=True)


async def send_monitor_alert(alert_id: str, subject: str, body: str) -> dict:
    """One monitor alert mail through the tool registry, the tool contract and the effects ledger. Never raises.
    Returns {"status": sent|replayed|failed|in_doubt|refused|skipped, "effect_key", "receipt"|"error"}:
    - sent / replayed: a receipt exists (Gmail id or a verified sent message); replayed = this alert was already sent;
    - failed: evidence that nothing was sent (the same alert may be tried again under the same key);
    - in_doubt: the outcome is unknown; never sent again under this key (the ledger holds it);
    - refused: the ledger could not record the intent, or the tool is forbidden: nothing was sent;
    - skipped: no Google account connected: nothing to send."""
    from . import approvals, effects, receipts, tool_contract, tool_registry
    k = monitor_alert_effect_key(alert_id) if _ALERT_ID.match(alert_id or "") else ""
    if not k:
        return {"status": "refused", "effect_key": "", "error": "bad alert id"}
    try:
        if not google_account("monitor alert").get("email"):
            return {"status": "skipped", "effect_key": k}
    except Exception:  # noqa: BLE001 - vault off or unreadable: nothing to send, the event stays in /health
        return {"status": "skipped", "effect_key": k}
    spec = tool_registry.get(MONITOR_ALERT_TOOL)
    eff = tool_registry.effective(spec) if spec else None
    if eff is None or eff.tier == "forbidden":
        tool_registry.audit("monitor_alert", MONITOR_ALERT_TOOL, "server", "forbidden")
        return {"status": "refused", "effect_key": k, "error": "forbidden by the owner"}
    chain = monitor_alert_chain(alert_id)
    # a run id per attempt (the contract's per-run call limit counts this attempt); the ledger slot is keyed by chain
    toks = (effects.CHAIN.set(chain), effects.SLOTS.set({}), receipts.TASK.set(MONITOR_ALERT_TASK),
            approvals.RUN_ID.set(chain + ":" + pysecrets.token_hex(8)), tool_contract.LAST_STATUS.set(""))
    try:
        text = await tool_registry.run_owner_action(eff, {"alert_id": alert_id, "subject": subject[:300],
                                                          "body": body[:4000]})
        status = tool_contract.LAST_STATUS.get()
    except Exception as e:  # noqa: BLE001 - anything unrecorded after the slot opened: the send may have happened
        text, status = type(e).__name__, "exception"
    finally:
        for var, t in zip((effects.CHAIN, effects.SLOTS, receipts.TASK, approvals.RUN_ID, tool_contract.LAST_STATUS),
                          toks):
            var.reset(t)
    tool_registry.audit("monitor_alert", MONITOR_ALERT_TOOL, "server", status or "error", run_id=chain)
    if status in ("ok", "replayed"):
        try:
            rec = json.loads(text)
        except ValueError:
            rec = None
        if isinstance(rec, dict) and rec.get("alert_id") == alert_id:
            return {"status": "sent" if status == "ok" else "replayed", "effect_key": k, "receipt": rec}
        return {"status": "in_doubt", "effect_key": k, "error": "the recorded receipt is not this alert's"}
    if status in ("refused", "invalid_input", "limit"):  # the contract never ran the tool: nothing was sent
        return {"status": "refused", "effect_key": k, "error": text[:300]}
    if status == "error":
        try:
            row = await effects.row(k)
        except Exception:  # noqa: BLE001
            row = None
        if row and row.get("status") == "failed":
            return {"status": "failed", "effect_key": k, "error": text[:300]}
    return {"status": "in_doubt", "effect_key": k, "error": (text or status or "?")[:300]}


# ------------------------------------------------------------------ owner input and owner channel (F3)
# The owner's own input into a live browser context (app/browser_sessions.py login / hand-off input and fills,
# app/accounts.py api_fill) and every Telegram Bot API call (app/telegram.py) run only as registered owner-action
# builtins (tool_registry.OWNER_EFFECT_TOOLS), here: the owner's tier re-checked by the registry (forbidden = nothing
# runs), tool_contract.run (schema, the tool's security POLICY, per-run limit, durable usage line, timeout), the
# builtin, and its receipt (JSON, schema agos-owner-effect-v1) verified below; plus one audit line per call.
# No ledger slot (effects.CHAIN is cleared): each call is a distinct owner act (a keystroke batch, one outbox row
# whose own durable state already makes it at most once), never a replay of an earlier one.
OWNER_EFFECT_SCHEMA = "agos-owner-effect-v1"
OWNER_EFFECTS = ("owner_browser_input", "owner_browser_fill", "telegram_owner_send", "telegram_owner_chat",
                 "telegram_bot_admin", GOOGLE_ACCOUNT_TOOL, MAILBOX_TOOL, "credential_probe_read", "mcp_server_admin",
                 "owner_browser_login")
_EFFECT_CODE = re.compile(r"\[(\d{3})\|([a-z][a-z0-9_]{0,30}):([a-z][a-z0-9_]{0,60})\]")


async def run_owner_effect(tool: str, args: dict, actor: str, *, task: str, chain: str) -> dict:
    """One owner act through the registry gateway. Never raises. Returns {"status", "receipt"} on a verified receipt
    (status ok), else {"status": refused|invalid_input|limit|error|timeout|exception, "error", "http", "code"}:
    refused / invalid_input / limit = the contract (schema, policy, limit) never ran the builtin, nothing was done."""
    from . import effects, receipts, tool_contract, tool_registry
    actor = (actor or "owner")[:40]
    spec = tool_registry.get(tool) if tool in OWNER_EFFECTS and tool in tool_registry.OWNER_EFFECT_TOOLS else None
    eff = tool_registry.effective(spec) if spec else None
    run_id = f"{task}:" + hashlib.sha256(f"agos-owner-effect-v1|{tool}|{chain}".encode()).hexdigest()[:32]
    if eff is None or eff.tier == "forbidden":
        tool_registry.audit(task, tool, actor, "forbidden", run_id=run_id)
        return {"status": "refused", "error": "forbidden by the owner", "http": 403, "code": "gateway:forbidden"}
    toks = (effects.CHAIN.set(""), receipts.TASK.set(task), approvals.RUN_ID.set(run_id),
            tool_contract.LAST_STATUS.set(""))
    try:
        text = await tool_registry.run_owner_action(eff, args)
        status = tool_contract.LAST_STATUS.get()
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001  the type only: an exception text may carry a value
        text, status = type(e).__name__, "exception"
    finally:
        for var, t in zip((effects.CHAIN, receipts.TASK, approvals.RUN_ID, tool_contract.LAST_STATUS), toks):
            var.reset(t)
    tool_registry.audit(task, tool, actor, status or "error", run_id=run_id)
    if status == "ok":
        try:
            rec = json.loads(text)
        except ValueError:
            rec = None
        if isinstance(rec, dict) and rec.get("schema") == OWNER_EFFECT_SCHEMA and rec.get("tool") == tool \
                and isinstance(rec.get("ok"), bool):
            return {"status": "ok", "receipt": rec}
        return {"status": "error", "error": "not this tool's receipt", "http": 502, "code": "gateway:bad_receipt"}
    m = _EFFECT_CODE.search(text or "")
    if m:
        return {"status": status or "error", "error": (text or "")[:300], "http": int(m.group(1)),
                "code": f"{m.group(2)}:{m.group(3)}"}
    http = {"refused": 403, "invalid_input": 400, "limit": 429, "timeout": 504}.get(status, 502)
    return {"status": status or "error", "error": (text or status or "?")[:300], "http": http,
            "code": f"gateway:{status or 'error'}"}


# ------------------------------------------------------------------ registration verification read (F3)
# accounts.verify_registration (owner's API click or the operations sweep) needs one read-only render of the
# service's identity endpoint with the registration's captured browser session. That read runs only as the builtin
# registration_verify_read: classified `read` (risk high: the owner's authorized session), the owner's tier/policy
# re-checked by the registry (forbidden = nothing is read), tool_contract.run (schema, per-run limit, timeout, usage
# line), the session's own policy in browser_sessions.use (active, unexpired, allowed domain, final URL), and a receipt
# (operations receipt registration.verify + the usage line + this audit line). No other path reaches the session.
REGISTRATION_VERIFY_TOOL = "registration_verify_read"
REGISTRATION_VERIFY_TASK = "registration_verify"


async def run_registration_verify(op_id: str, actor: str) -> dict:
    """One verification read of registration `op_id` through the registry gateway. Never raises.
    Returns {"status": ok|refused|invalid_input|limit|error|timeout|exception, "receipt"|"error"}:
    ok = the builtin ran and returned its receipt (op_id, ok, why, facts); refused/invalid_input/limit = the
    contract never ran it (nothing was read); anything else = the read-only render failed (nothing outside changed)."""
    from . import receipts, tool_contract, tool_registry
    spec = tool_registry.get(REGISTRATION_VERIFY_TOOL)
    eff = tool_registry.effective(spec) if spec else None
    chain = "registration-verify:" + hashlib.sha256(f"agos-registration-verify-v1|{op_id}".encode()).hexdigest()[:40]
    if eff is None or eff.tier == "forbidden":
        tool_registry.audit("registration_verify", REGISTRATION_VERIFY_TOOL, actor[:40], "forbidden", run_id=chain)
        return {"status": "refused", "error": "forbidden by the owner"}
    toks = (receipts.TASK.set(REGISTRATION_VERIFY_TASK), approvals.RUN_ID.set(chain + ":" + pysecrets.token_hex(8)),
            tool_contract.LAST_STATUS.set(""))
    try:
        text = await tool_registry.run_owner_action(eff, {"op_id": op_id, "actor": (actor or "agos")[:40]})
        status = tool_contract.LAST_STATUS.get()
    except Exception as e:  # noqa: BLE001 - a read-only render: whatever failed, nothing outside AGOS changed
        text, status = type(e).__name__, "exception"
    finally:
        for var, t in zip((receipts.TASK, approvals.RUN_ID, tool_contract.LAST_STATUS), toks):
            var.reset(t)
    tool_registry.audit("registration_verify", REGISTRATION_VERIFY_TOOL, actor[:40], status or "error", run_id=chain)
    if status == "ok":
        try:
            rec = json.loads(text)
        except ValueError:
            rec = None
        if (isinstance(rec, dict) and rec.get("schema") == "agos-registration-verify-v1"
                and rec.get("op_id") == op_id and isinstance(rec.get("ok"), bool)):
            return {"status": "ok", "receipt": rec}
        return {"status": "error", "error": (text or "not this registration's receipt")[:300]}
    return {"status": status or "error", "error": (text or status or "?")[:300]}


# ------------------------------------------------------------------ AGOS Requests (owner approvals)
def _appr(fn, *a):
    try:
        return fn(*a)
    except approvals.ApprovalError as e:
        code = {"not_found": 404, "not_pending": 409}.get(str(e), 400)
        raise HTTPException(code, approvals.ERR_AR.get(str(e), str(e))) from e


@router.get("/api/admin/requests")
async def requests_list(request: Request, status: str = "", x_admin_code: str | None = Header(None)):
    require_admin(request, x_admin_code)
    if not approvals.enabled():
        raise HTTPException(503, "مركز الطلبات غير مفعّل على هذا الخادم.")
    try:  # what a stopped process left open is shown honestly (closed as failed/in_doubt, never resent)
        approvals.recover_stale()
    except approvals.ApprovalError:
        pass
    return {"requests": _appr(approvals.listing, status)[:100], "counts": _appr(approvals.counts),
            "kinds": approvals.KINDS}


class RejectIn(BaseModel):
    reason: str = Field("", max_length=300)


@router.post("/api/admin/requests/{req_id}/approve")
async def requests_approve(req_id: str, request: Request, x_admin_code: str | None = Header(None)):
    """Executes exactly the stored payload, once. A failed send is recorded and not retried automatically."""
    actor = require_admin(request, x_admin_code)
    return {"request": await execute_request(req_id, actor)}


async def execute_request(req_id: str, actor: str) -> dict:
    """Approve and run one AGOS Request (the web page and the Telegram buttons both come here)."""
    if not approvals.enabled():
        raise HTTPException(503, "مركز الطلبات غير مفعّل على هذا الخادم.")
    r = next((x for x in _appr(approvals.listing) if x["id"] == req_id), None)
    if not r:
        raise HTTPException(404, "الطلب غير موجود.")
    if r["kind"] == "mail.send" and not vault.exists("GOOGLE_REFRESH_TOKEN"):
        raise HTTPException(409, "اربط حساب Google أولًا؛ الطلب باقٍ بانتظارك.")
    if r["kind"] == "tool.call":
        from . import tool_registry
        if tool_registry.tier_of(r["payload"].get("tool", "")) == "forbidden":
            raise HTTPException(409, "هذه الأداة محظورة الآن؛ ارفض الطلب أو غيّر صلاحيتها أولًا.")
    if r["kind"] == "whatsapp.send":  # window/paid/caps re-checked before the claim; blocked stays pending
        from . import whatsapp
        try:
            whatsapp.precheck(r["payload"])
        except whatsapp.WhatsAppError as e:
            raise HTTPException(409, whatsapp.ERR_AR.get(str(e), str(e))) from e
    r = _appr(approvals.claim, req_id, actor)
    if r["kind"] == "mail.send":
        return await _execute_mail_request(r)
    return await _execute_other_request(r, actor)


# Execution budget of a claimed request other than mail.send (asyncio.wait_for), and the lease around it: the lease
# always ends EXEC_LEASE_MARGIN after the budget, so recover_stale() never takes a live execution for a stopped one.
EXEC_TIMEOUT = 240.0
EXEC_LEASE_MARGIN = 60.0


def exec_budget(r: dict) -> float:
    """Seconds a claimed request may execute. tool.call: its contract's whole run (every attempt, the backoffs, and a
    margin) so the contract's own timeout (which records the ledger slot first) always fires before this one."""
    if r.get("kind") in approvals.GATEWAY_TOOLS:  # the builtin's contract timeout (recorded in the ledger) fires first
        from . import tool_contract, tool_registry
        spec = tool_registry.get(approvals.GATEWAY_TOOLS[r["kind"]])
        if spec is not None:
            return float(tool_contract.contract_of(spec).timeout_s) + 30.0
    if r.get("kind") == "tool.call":
        from . import tool_contract, tool_registry
        spec = tool_registry.get(r["payload"].get("tool", ""))
        if spec is not None:
            c = tool_contract.contract_of(tool_registry.effective(spec) or spec)
            n = max(1, c.retry.attempts if c.idempotent else 1)
            back = sum(c.retry.backoff_s * 2 ** (k - 2) for k in range(2, n + 1))
            return float(c.timeout_s) * n + back + 30.0
    return EXEC_TIMEOUT


async def _execute_other_request(r: dict, actor: str) -> dict:
    """A claimed request of any kind but mail.send. Every kind that executes is recorded durably as `executing`
    (approvals.start) before it does anything, so a stopped process is recovered per kind (approvals.recover_stale:
    failed when nothing outside AGOS can have changed, in_doubt otherwise) and never executed again. Outcomes:
    done; failed only with evidence that nothing took effect; in_doubt when the effect is unknown (never retried)."""
    req_id, kind = r["id"], r["kind"]
    if kind in approvals.REVIEW_ONLY:  # the owner reviewed it: recorded, nothing is executed
        return approvals.finish(req_id, True, {"reviewed": True, "executed": False})
    budget = exec_budget(r)
    try:
        approvals.start(req_id, lease_s=budget + EXEC_LEASE_MARGIN)  # durable before anything is executed
    except approvals.ApprovalError as e:  # recovered, changed meanwhile, or not durable: nothing is executed
        if str(e) == "store_not_durable":
            try:
                approvals.finish(req_id, False, {"error": "requests store not durable", "executed": False})
            except Exception:  # noqa: BLE001 - stays approved: recover_stale() closes it as failed (never started)
                pass
        raise HTTPException(409, approvals.ERR_AR.get(str(e), str(e))) from e
    possible = approvals.crash_effect(r) == "possible"

    def failed(err: str, code: int = 502, **kw):
        approvals.finish(req_id, False, {"error": err[:1000], **kw})
        return HTTPException(code, err[:1000])

    def in_doubt(why: str, **kw):
        if kind == "account.register":  # D-0060: the registration operation decides, as in recover_stale()
            from . import accounts  # noqa: PLC0415
            op_id = (r.get("payload") or {}).get("op_id", "")
            outcome, ev = accounts.registration_outcome(op_id)
            if outcome == "not_started":  # stopped before any step (e.g. a timeout in the preamble): nothing made
                return failed(f"{why} before any registration step started", 502, executed=False, evidence=ev)
            if outcome == "failed":  # the operation itself recorded that nothing (more) was done
                return failed(f"{why}: registration {ev.get('op_status')}", 502, executed="failed", evidence=ev)
            if outcome in ("in_doubt", "done"):  # done: cancelled after the hand-off opened; the owner decides
                accounts.mark_registration_in_doubt(op_id, f"approval request in_doubt: {why}")
        approvals.finish(req_id, False, {"why": why[:300], **kw}, in_doubt=True)
        return HTTPException(409, IN_DOUBT_ACTION_AR)

    try:
        out = await asyncio.wait_for(_run_kind(r, actor), budget)
    except _Outcome as o:
        raise (in_doubt(o.why, **o.extra) if o.unknown else failed(o.why, o.code, **o.extra)) from None
    except HTTPException as e:  # a handler's own definite refusal (checked before it acted)
        raise failed(str(e.detail), e.status_code) from None
    except Exception as e:  # noqa: BLE001 - a timeout or anything unexpected: unknown if it could have acted
        why = "execution timed out" if isinstance(e, (asyncio.TimeoutError, TimeoutError)) else type(e).__name__
        if possible:
            raise in_doubt(why, unclear_answer=why) from e
        raise failed(f"{why} (read-only: nothing outside AGOS changed)", 502, external_effect=False) from e
    return approvals.finish(req_id, True, out)


class _Outcome(Exception):
    def __init__(self, why: str, unknown: bool, code: int = 502, **extra):
        super().__init__(why)
        self.why, self.unknown, self.code, self.extra = why, unknown, code, extra


IN_DOUBT_ACTION_AR = ("لا يُعرف إن كان الإجراء قد نُفّذ؛ سُجّل الطلب «نتيجة غير معروفة» ولن يُعاد تنفيذه تلقائيًا. "
                      "تحقق منه بنفسك ثم قرّر.")


async def _run_kind(r: dict, actor: str) -> dict:
    """Every executing kind runs through the tool registry, its contract and the effects ledger; none has a direct
    path: tool.call → tool_registry.execute_approved; the kinds of approvals.GATEWAY_TOOLS → _gateway_run (their
    owner-action builtin through tool_registry.run_owner_action). mail.send never reaches here (_execute_mail_request,
    approved_mail_send)."""
    kind = r["kind"]
    if kind == "tool.call":  # the stored arguments, once (claim() is the once), through the contract and ledger
        from . import tool_registry
        ok, out = await tool_registry.execute_approved(r)
        if ok:
            return out
        extra = {k: out[k] for k in ("tool", "status", "effect_key") if out.get(k)}
        raise _Outcome(out.get("error") or "تعذّر التنفيذ.", out.get("outcome") == "in_doubt", **extra)
    if kind in approvals.GATEWAY_TOOLS:
        return await _gateway_run(r, actor)
    raise HTTPException(400, "نوع طلب غير مدعوم.")  # pragma: no cover - KINDS is closed


# ------------------------------------------------------------------ the approved-request gateway
# browser.session_read, account.register, tool.promote and whatsapp.send: each executes only as its owner-action
# builtin (approvals.GATEWAY_TOOLS) through tool_registry.run_owner_action → tool_contract.run (schema, per-run
# limit, durable usage line, timeout) → the effects ledger under gateway_effect_key(request id, kind). A guarded
# builtin (message / write_external) records its intent before acting: a request restored and approved again, or a
# retry after a stop, is replayed from the ledger (done) or held for the owner (started / unknown), never repeated.
GATEWAY_TASK = "approved_request"
# The detail of the outcome of one gateway execution (the contract reduces an exception to a generic text).
GATEWAY_OUTCOME: contextvars.ContextVar[dict | None] = contextvars.ContextVar("agos_gateway_outcome", default=None)


def gateway_chain(req_id: str, kind: str) -> str:
    """The effects-ledger chain of an approved request: from its kind and id only (never the attempt)."""
    return "approved-request:" + hashlib.sha256(f"agos-approved-request-v1|{kind}|{req_id}".encode()).hexdigest()[:40]


def gateway_effect_key(req_id: str, kind: str) -> str:
    from . import effects
    return effects.key(gateway_chain(req_id, kind), GATEWAY_TASK, approvals.GATEWAY_TOOLS[kind], 1)


async def _gateway_run(r: dict, actor: str) -> dict:
    """One claimed, executing request of a GATEWAY_TOOLS kind, through its builtin. Raises like the executors did:
    HTTPException (a definite refusal: failed), _Outcome (failed or in_doubt with its detail)."""
    from . import effects, receipts, tool_contract, tool_registry
    req_id, kind = r["id"], r["kind"]
    tool = approvals.GATEWAY_TOOLS[kind]
    spec = tool_registry.get(tool)
    eff = tool_registry.effective(spec) if spec else None
    if eff is None or eff.tier == "forbidden":  # decided before anything ran
        raise HTTPException(409, f"أداة تنفيذ هذا الطلب ({tool}) محظورة بقرار المالك؛ لم يُنفَّذ شيء.")
    chain, k = gateway_chain(req_id, kind), gateway_effect_key(req_id, kind)
    box: dict = {"actor": actor}
    toks = (effects.CHAIN.set(chain), effects.SLOTS.set({}), receipts.TASK.set(GATEWAY_TASK),
            approvals.RUN_ID.set(chain), tool_contract.LAST_STATUS.set(""), GATEWAY_OUTCOME.set(box))
    try:
        text = await tool_registry.run_owner_action(eff, {"request_id": req_id,
                                                          "payload_sha": approvals.args_sha(r.get("payload"))})
        status = tool_contract.LAST_STATUS.get()
    finally:
        for var, t in zip((effects.CHAIN, effects.SLOTS, receipts.TASK, approvals.RUN_ID, tool_contract.LAST_STATUS,
                           GATEWAY_OUTCOME), toks):
            var.reset(t)
    tool_registry.audit("approved_request", tool, actor, status or "error", run_id=chain)
    guarded = eff.side_effect in effects.GUARDED
    if status in ("ok", "replayed"):
        try:
            rec = json.loads(text)
        except ValueError:
            rec = None
        if not isinstance(rec, dict) or rec.get("request_id") != req_id or rec.get("kind") != kind:
            raise _Outcome("the recorded receipt is not this request's", True, effect_key=k, status=status)
        out = rec.get("result") if isinstance(rec.get("result"), dict) else {"result": rec.get("result")}
        return {**out, "effect_key": k, **({"replayed": True} if status == "replayed" else {})}
    if status in ("refused", "invalid_input", "limit"):  # the contract never ran the builtin: nothing was done
        raise _Outcome(text[:300], False, 503 if status == "refused" else 502, status=status, executed=False)
    exc = box.get("raise")
    if status == "error" and isinstance(exc, (HTTPException, _Outcome)):  # the executor's own answer
        if isinstance(exc, _Outcome) and exc.unknown:
            exc.extra.setdefault("effect_key", k)
        raise exc
    # timeout, in_doubt, held, replay_conflict or an unexpected error: whatever the executor did is not known
    if guarded or approvals.crash_effect(r) == "possible":
        raise _Outcome(f"ledger: {status or 'error'}", True, effect_key=k, status=status or "error",
                       unclear_answer=status or "error")
    raise _Outcome(f"{status or 'error'} (read-only: nothing outside AGOS changed)", False, status=status or "error",
                   external_effect=False)


async def _exec_session_read(r: dict, actor: str) -> dict:  # one read-only render with the owner's session
    from . import browser_sessions
    return await browser_sessions.execute_request(r, actor)


async def _exec_account_register(r: dict, actor: str) -> dict:  # account record + hand-off, never auto-filled
    from . import accounts
    try:
        return await accounts.execute_registration(r, actor)
    except accounts.RegistrationInDoubt as e:  # the operation is in_doubt too: the same story in both records
        raise _Outcome(accounts.ERR_AR.get(str(e), str(e)), True, unclear_answer=str(e),
                       op_id=(r.get("payload") or {}).get("op_id", "")) from None
    except accounts.AccountError as e:
        raise HTTPException(409, accounts.ERR_AR.get(str(e), str(e))) from e


async def _exec_tool_promote(r: dict, actor: str) -> dict:  # sha256 re-checked; any change cancels the approval
    from . import toolsmith
    try:
        return toolsmith.promote(r, actor)
    except toolsmith.ToolsmithError as e:
        raise HTTPException(409, "تغيّر محتوى الأداة بعد طلب الموافقة؛ أُلغيت الموافقة وأُعيدت مسودة."
                            if str(e) == "hash_mismatch" else str(e)) from e


async def _exec_whatsapp_send(r: dict, actor: str) -> dict:
    from . import whatsapp
    try:
        return await whatsapp.execute(r)
    except whatsapp.WhatsAppUnclear as e:  # it may have been sent: never "failed", never resent
        raise _Outcome(str(e), True, unclear_answer=str(e)[:200], sent="unknown") from None
    except whatsapp.WhatsAppError as e:
        raise _Outcome(whatsapp.ERR_AR.get(str(e), str(e)), False, sent=False) from None


_GATEWAY_EXEC = {"browser.session_read": _exec_session_read, "account.register": _exec_account_register,
                 "tool.promote": _exec_tool_promote, "whatsapp.send": _exec_whatsapp_send}


async def approved_request_effect(kind: str, spec: dict) -> str:
    """The builtins of approvals.GATEWAY_TOOLS (app/tools.py): reached only from _gateway_run, through tool_registry
    and tool_contract.run, i.e. after the effects ledger recorded the intent of a guarded kind. Runs the STORED
    payload of the executing request `spec.request_id` once (its executor checks approvals.require_gateway) and
    returns a receipt (JSON). An error text: evidence that nothing was done (wrong request/state/hash, a definite
    refusal). Raises (contract: unknown → in_doubt) when the executor's effect is unknown."""
    from . import effects
    box = GATEWAY_OUTCOME.get()
    box = box if box is not None else {}
    req_id, want = str(spec.get("request_id") or ""), str(spec.get("payload_sha") or "")

    def failed(err: str) -> str:
        return f"خطأ: {err} لم يُنفَّذ شيء."
    r = approvals.get(req_id)
    if not r or r.get("kind") != kind or r.get("status") != "executing" or kind not in _GATEWAY_EXEC:
        box["raise"] = HTTPException(409, "الطلب ليس قيد التنفيذ؛ لم يُنفَّذ شيء.")
        return failed("الطلب ليس قيد التنفيذ.")
    if approvals.args_sha(r.get("payload")) != want:
        box["raise"] = HTTPException(409, "محتوى الطلب تغيّر بعد الموافقة؛ لم يُنفَّذ شيء.")
        return failed("محتوى الطلب تغيّر بعد الموافقة.")
    try:
        out = await _GATEWAY_EXEC[kind](r, box.get("actor") or r.get("decided_by") or "owner")
    except HTTPException as e:  # the executor's definite refusal (checked before it acted)
        box["raise"] = e
        return failed(str(e.detail)[:300])
    except _Outcome as o:
        box["raise"] = o
        if o.unknown:  # the contract records the ledger slot as unknown: never repeated
            raise
        return failed(o.why[:300])
    act = effects.ACTIVE.get() or ("", "")
    return json.dumps({"schema": "agos-approved-request-v1", "request_id": req_id, "kind": kind, "effect_key": act[0],
                       "result": out}, ensure_ascii=False, sort_keys=True, default=str)


def request_message_id(req_id: str) -> str:
    """The Message-ID of an approved mail.send: deterministic per request, so an unclear answer can be resolved by a
    verified lookup in the account (never by sending again)."""
    return f"<agos-rq-{hashlib.sha256(b'agos-request-v1|' + req_id.encode()).hexdigest()[:32]}@agos.invalid>"


IN_DOUBT_AR = ("قد يكون Gmail قبل الرسالة ولا دليل على ذلك أو على عكسه؛ سُجّل الطلب «نتيجة غير معروفة» ولن يُعاد "
               "إرساله تلقائيًا. تحقق من «المرسل» في Gmail.")


# Below approvals.lease_seconds() (300 s by default), so a live execution is never taken for a stopped one; above the
# contract's own timeout for approved_mail_send (140 s), which records the ledger slot as unknown first.
MAIL_EXEC_TIMEOUT = 150.0
MAIL_REQUEST_TOOL = "approved_mail_send"
MAIL_REQUEST_TASK = "mail_request"
# Each execution of an approved mail.send records the detail of its outcome here (one dict per execution, shared with
# the builtin through a context variable: the contract reduces an exception to a generic text).
MAIL_OUTCOME: contextvars.ContextVar[dict | None] = contextvars.ContextVar("agos_mail_outcome", default=None)


def mail_request_chain(req_id: str) -> str:
    """The effects-ledger chain of an approved mail.send: derived from the request id only (never from the attempt),
    so the slot is the same for every execution, restart or re-approval of that request."""
    return "mail-request:" + hashlib.sha256(b"agos-mail-request-v1|" + req_id.encode()).hexdigest()[:40]


def mail_request_effect_key(req_id: str) -> str:
    from . import effects
    return effects.key(mail_request_chain(req_id), MAIL_REQUEST_TASK, MAIL_REQUEST_TOOL, 1)


def mail_payload_sha(payload: dict) -> str:
    return hashlib.sha256(json.dumps({k: payload.get(k) for k in ("to", "subject", "body")}, ensure_ascii=False,
                                     sort_keys=True).encode()).hexdigest()


async def approved_mail_send(spec: dict) -> str:
    """The approved_mail_send builtin: reached only from _execute_mail_request below, through tool_registry and
    tool_contract.run, i.e. after the effects ledger recorded the intent under mail_request_effect_key(). Sends the
    STORED payload of an executing mail.send request once and returns its receipt (JSON). Outcomes:
    - an error text (contract: failed): evidence that nothing was sent (the request is not executing, the payload
      hash differs, no account, no token, the connection never made, a status in GMAIL_DEFINITE_REFUSAL);
    - a receipt: Gmail returned an id (accepted, or confirmed by a verified read-back), or an unclear answer was
      resolved by exactly one verified sent message (confirmed);
    - raises MailOutcomeUnknown (contract: unknown → in_doubt): anything else. Never retried; the owner reconciles
      by Message-ID (reconcile_request) or decides."""
    from . import effects
    out = MAIL_OUTCOME.get()
    out = out if out is not None else {}
    req_id, want_sha = str(spec.get("request_id") or ""), str(spec.get("payload_sha") or "")

    def failed(err: str) -> str:
        out.update(kind="failed", error=err)
        return f"خطأ: {err} لم يُرسل شيء."
    r = approvals.get(req_id)
    if not r or r.get("kind") != "mail.send" or r.get("status") != "executing":
        return failed("الطلب ليس قيد التنفيذ.")
    p = r["payload"]
    if mail_payload_sha(p) != want_sha:
        return failed("محتوى الطلب تغيّر بعد الموافقة.")
    acct = google_account("send mail")
    if not acct.get("email"):
        return failed("حساب Google غير مربوط.")
    mid = request_message_id(req_id)
    act = effects.ACTIVE.get() or ("", "")
    base = {"schema": "agos-mail-request-v2", "request_id": req_id, "effect_key": act[0], "to": p["to"],
            "message_id_header": mid, "accepted_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    out["base"] = base
    try:
        tok = await access_token()  # before the send: a token failure is a definite failure
    except HTTPException as e:
        return failed(f"إذن Google ({e.detail})")
    except httpx.HTTPError as e:
        return failed(f"إذن Google ({type(e).__name__})")
    unclear, sent = "", None
    try:
        sent = await gmail_send(p["to"], p["subject"], p["body"], {"Message-ID": mid, "X-AGOS-Request": req_id},
                                token=tok)
    except MailOutsideLedger as e:  # raised before anything is built or sent
        return failed(str(e))
    except GmailUnclearReply as e:
        unclear = str(e)
    except GmailSendError as e:
        if e.status in GMAIL_DEFINITE_REFUSAL:
            return failed(f"رفض Gmail الإرسال (HTTP {e.status})")
        unclear = f"HTTP {e.status}"
    except (httpx.ConnectError, httpx.ConnectTimeout) as e:
        return failed(f"تعذّر الاتصال بـ Gmail ({type(e).__name__})")
    except httpx.HTTPError as e:  # the request may have left: unknown
        unclear = type(e).__name__
    except Exception as e:  # noqa: BLE001 - anything unexpected after the request may have left: unknown, not failed
        unclear = type(e).__name__
    try:
        if unclear:
            res = {**base, **await resolve_unclear_send(mid, sender=acct["email"], to=p["to"], token=tok,
                                                       unclear=unclear)}
            res.update(state="confirmed", confirmed_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        else:
            res = {**base, "id": sent["id"], "message_id": sent["id"], "thread_id": sent["thread_id"],
                   "from": sent["from"], "state": "accepted"}
            res.update(await confirm_sent(sent["id"], mid, sender=acct["email"], to=p["to"], token=tok))
    except Exception as e:  # noqa: BLE001 - after the send nothing here proves it did not happen: in_doubt, never failed
        why = str(e)[:300] if isinstance(e, MailOutcomeUnknown) else f"reconciliation error: {type(e).__name__}"
        out.update(kind="in_doubt", why=why, unclear_answer=unclear or "read-back")
        raise MailOutcomeUnknown(why) from e
    res.setdefault("id", res.get("message_id"))
    res["verification"] = res.get("state")
    res["mac"] = effects.mac({k: v for k, v in res.items() if k != "mac"})
    out.update(kind="ok")
    return json.dumps(res, ensure_ascii=False, sort_keys=True)


async def _execute_mail_request(r: dict) -> dict:
    """An approved mail.send, already claimed (pending → approved, once). It runs only through the tool registry, the
    tool contract and the effects ledger (approved_mail_send, under mail_request_effect_key(request id)):
    - approvals.start() (approved → executing, durable) before anything can leave;
    - the ledger records the intent (started) before Gmail is called; a slot that already acted is replayed with its
      receipt, a slot whose outcome is unknown (or started by a stopped process) is never run again;
    Outcomes: done (a receipt: accepted or confirmed), failed (evidence that nothing was sent, including the ledger
    refusing to record the intent), in_doubt (anything else). in_doubt is never retried; reconcile_request() may
    resolve it by Message-ID and Gmail proofs only."""
    from . import effects, receipts, tool_contract, tool_registry
    p, req_id = r["payload"], r["id"]
    acct = google_account("send mail")
    mid = request_message_id(req_id)
    base = {"schema": "agos-mail-request-v2", "request_id": req_id, "effect_key": mail_request_effect_key(req_id),
            "to": p["to"], "message_id_header": mid}

    def failed(err: str, code: int = 502):
        approvals.finish(req_id, False, {**base, "error": err, "sent": False})
        return HTTPException(code, f"تعذّر الإرسال ولم يُرسل شيء: {err}")

    def in_doubt(why: str, unclear: str):
        approvals.finish(req_id, False, {**base, "unclear_answer": unclear, "why": why[:300]}, in_doubt=True)
        return HTTPException(409, IN_DOUBT_AR)

    if not acct.get("email"):
        raise failed("حساب Google غير مربوط.")
    spec = tool_registry.get(MAIL_REQUEST_TOOL)
    eff = tool_registry.effective(spec) if spec else None
    if eff is None or eff.tier == "forbidden":
        raise failed("أداة إرسال البريد المعتمد محظورة بقرار المالك.", 409)
    try:
        approvals.start(req_id)  # durable before anything can leave: a crash after it is recovered as in_doubt
    except approvals.ApprovalError as e:  # recovered, changed meanwhile, or not durable: nothing is sent
        if str(e) == "store_not_durable":
            # The executing record may be visible but is not proven durable, so Gmail is never called. Best effort:
            # record that nothing was sent. If that write fails too, the request stays approved/executing and
            # recover_stale() closes it later (failed or in_doubt): never a send either way.
            try:
                approvals.finish(req_id, False, {**base, "error": "requests store not durable", "sent": False})
            except Exception:  # noqa: BLE001
                pass
        raise HTTPException(409, approvals.ERR_AR.get(str(e), str(e))) from e
    chain, outcome = mail_request_chain(req_id), {}
    toks = (effects.CHAIN.set(chain), effects.SLOTS.set({}), receipts.TASK.set(MAIL_REQUEST_TASK),
            approvals.RUN_ID.set(chain), tool_contract.LAST_STATUS.set(""), MAIL_OUTCOME.set(outcome))
    try:
        text = await asyncio.wait_for(
            tool_registry.run_owner_action(eff, {"request_id": req_id, "payload_sha": mail_payload_sha(p)}),
            MAIL_EXEC_TIMEOUT)
        status = tool_contract.LAST_STATUS.get()
    except Exception as e:  # noqa: BLE001 - a timeout or anything unrecorded: the send may have happened
        why = "execution timed out" if isinstance(e, (asyncio.TimeoutError, TimeoutError)) else type(e).__name__
        raise in_doubt(why, why) from e
    finally:
        for var, t in zip((effects.CHAIN, effects.SLOTS, receipts.TASK, approvals.RUN_ID, tool_contract.LAST_STATUS,
                           MAIL_OUTCOME), toks):
            var.reset(t)
    tool_registry.audit("mail_request", MAIL_REQUEST_TOOL, "owner", status or "error", run_id=chain)
    if status in ("ok", "replayed"):
        try:
            rec = json.loads(text)
        except ValueError:
            raise in_doubt("the recorded receipt is unreadable", "receipt") from None
        if not isinstance(rec, dict) or rec.get("request_id") != req_id:
            raise in_doubt("the recorded receipt is not this request's", "receipt")
        return approvals.finish(req_id, True, {**rec, "replayed": status == "replayed"})
    if status in ("refused", "invalid_input", "limit"):  # the contract never ran the tool: nothing was sent
        raise failed(text[:300] if status != "refused" else "تعذّر تسجيل الإجراء في سجل الآثار قبل تنفيذه.",
                     503 if status == "refused" else 502)
    if status == "error":  # the ledger knows whether this was a definite failure or an unknown outcome
        try:
            row = await effects.row(mail_request_effect_key(req_id))
        except Exception:  # noqa: BLE001 - unreadable now: whether it was sent is not known
            row = None
        if row and row.get("status") == "failed" and outcome.get("kind") == "failed":
            raise failed(outcome.get("error") or text[:300])
    # in_doubt / held / replay_conflict / timeout / an unknown error: the send may have happened
    raise in_doubt(outcome.get("why") or f"ledger: {status or 'error'}", outcome.get("unclear_answer") or status or "?")


async def reconcile_request(req_id: str, actor: str) -> dict:
    """The owner asks AGOS to settle an in_doubt mail.send. Nothing is ever sent: the message is looked up by its
    Message-ID with the same verified window as an unclear answer (resolve_unclear_send). Exactly one verified sent
    message settles it (request done, ledger row done, both with the receipt); anything else leaves it in_doubt."""
    from . import effects
    r = approvals.get(req_id)
    if not r:
        raise HTTPException(404, "الطلب غير موجود.")
    if r.get("kind") != "mail.send" or r.get("status") != "in_doubt":
        raise HTTPException(409, "المصالحة متاحة فقط لطلب بريد نتيجته غير معروفة.")
    acct = google_account("reconcile mail")
    if not acct.get("email"):
        raise HTTPException(409, "حساب Google غير مربوط.")
    p, mid, k = r["payload"], request_message_id(req_id), mail_request_effect_key(req_id)
    # the Gmail lookup is a read through the gateway (owner_mailbox_read): recipient, sender and Message-ID are
    # taken from the stored request inside the builtin, never from this caller
    res = await run_owner_effect(MAILBOX_TOOL, {"method": "sent_lookup", "request_id": req_id, "actor": actor[:40]},
                                 actor, task="mail_reconcile", chain=f"reconcile:{req_id}:{pysecrets.token_hex(4)}")
    got = res.get("receipt") if res.get("status") == "ok" else None
    if not got or not got.get("ok") or not isinstance(got.get("found"), dict):
        why = (got or {}).get("why") or f"reconcile error: {res.get('code') or 'gateway'}"
        tool_registry_audit("mail_reconcile", actor, "in_doubt")
        raise HTTPException(409, {"code": "in_doubt", "why": str(why)[:300]})
    found = got["found"]
    rec = {"schema": "agos-mail-request-v2", "request_id": req_id, "effect_key": k, "to": p["to"],
           "message_id_header": mid, **found, "state": "confirmed", "verification": "confirmed",
           "reconciled_by": actor[:20], "confirmed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    rec["id"] = rec.get("message_id")
    rec["mac"] = effects.mac({x: v for x, v in rec.items() if x != "mac"})
    try:
        rec["ledger_updated"] = await effects.reconcile_done(k, json.dumps(rec, ensure_ascii=False, sort_keys=True))
    except Exception:  # noqa: BLE001 - the Gmail proof stands; the ledger row stays unknown (never re-run either way)
        rec["ledger_updated"] = False
    try:
        out = approvals.reconcile(req_id, rec, actor)
    except approvals.ApprovalError as e:
        raise HTTPException(409, approvals.ERR_AR.get(str(e), str(e))) from e
    tool_registry_audit("mail_reconcile", actor, "done")
    return out


def tool_registry_audit(event: str, actor: str, detail: str) -> None:
    from . import tool_registry
    tool_registry.audit(event, MAIL_REQUEST_TOOL, actor, detail)


@router.post("/api/admin/requests/{req_id}/reconcile")
async def requests_reconcile(req_id: str, request: Request, x_admin_code: str | None = Header(None)):
    """Settle an in_doubt mail.send by its Message-ID and Gmail's proofs only. Never sends."""
    actor = require_admin(request, x_admin_code)
    if not approvals.enabled():
        raise HTTPException(503, "مركز الطلبات غير مفعّل على هذا الخادم.")
    return {"request": await reconcile_request(req_id, actor)}


def reject_request(req_id: str, actor: str, reason: str = "") -> dict:
    if not approvals.enabled():
        raise HTTPException(503, "مركز الطلبات غير مفعّل على هذا الخادم.")
    out = _appr(approvals.reject, req_id, actor, reason)
    _rejected(out, actor)
    return out


def _rejected(r: dict, actor: str) -> None:
    """A refused registration ends as failed; a refused promotion as rejected (both with a receipt)."""
    from . import operations
    op_id = (r.get("payload") or {}).get("op_id") or ""
    try:
        if r.get("kind") == "account.register":
            operations.transition(op_id, "failed", reason=f"owner {actor[:24]} refused", expect=("pending",))
        elif r.get("kind") == "tool.promote":
            operations.transition(op_id, "rejected", reason=f"owner {actor[:24]} refused", expect=("awaiting_approval",))
    except operations.OpError:
        pass


@router.post("/api/admin/requests/{req_id}/reject")
async def requests_reject(req_id: str, body: RejectIn, request: Request, x_admin_code: str | None = Header(None)):
    actor = require_admin(request, x_admin_code)
    return {"request": reject_request(req_id, actor, body.reason)}


# ---- contract policies (tool_contract.POLICIES), registered at import (app/ports.py) ---------------------------
# Each rule is looked up by name at call time, so a monkeypatched module attribute is the rule that runs.
def _register_policies() -> None:
    from . import ports  # noqa: PLC0415
    ports.install_owner_action_caller(globals())  # tool_registry.run_owner_action admits only this module's frames
    ports.register_policy("google_account_admin", lambda args: google_account_policy(args))
    ports.register_policy("owner_mailbox_read", lambda args: mailbox_policy(args))


_register_policies()
