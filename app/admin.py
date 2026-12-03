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

import base64
import hashlib
import hmac
import json
import os
import secrets as pysecrets
import time
from email.message import EmailMessage
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

from . import approvals, vault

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


# ------------------------------------------------------------------ admin gate
def _ip(request: Request) -> str:
    return request.headers.get("cf-connecting-ip") or (request.client.host if request.client else "?")


def require_admin(request: Request, code: str | None) -> str:
    from . import auth
    if auth.enabled() and auth.session_ok(request):  # the owner signed in with Telegram: the console is theirs
        return "owner:" + hashlib.sha256(_ip(request).encode()).hexdigest()[:8]
    want = os.environ.get("AGOS_ADMIN_CODE", "")
    if len(want) < 16:
        raise HTTPException(503, "إدارة AGOS غير مفعّلة على هذا الخادم (AGOS_ADMIN_CODE).")
    ip, now = _ip(request), time.time()
    fails = [t for t in _FAILS.get(ip, []) if now - t < FAIL_WINDOW]
    _FAILS[ip] = fails
    if len(fails) >= FAIL_MAX:
        raise HTTPException(429, "محاولات خاطئة كثيرة. حاول بعد 15 دقيقة.")
    if not code or not hmac.compare_digest(code.encode(), want.encode()):
        fails.append(now)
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


def _http(timeout: float = 20) -> httpx.AsyncClient:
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
    cid, sec = _client()
    async with _http() as c:
        r = await c.post(TOKEN_URL, data={"code": code, "client_id": cid, "client_secret": sec,
                                          "redirect_uri": redirect_uri(), "grant_type": "authorization_code",
                                          "code_verifier": st["verifier"]})
        if r.status_code != 200:
            return RedirectResponse("/?google=exchange_failed#settings", status_code=303)
        tok = r.json()
        refresh = tok.get("refresh_token")
        if not refresh:
            return RedirectResponse("/?google=no_refresh_token#settings", status_code=303)
        u = await c.get(USERINFO_URL, headers={"authorization": f"Bearer {tok.get('access_token', '')}"})
    email = u.json().get("email", "") if u.status_code == 200 else ""
    vault.put("GOOGLE_REFRESH_TOKEN", refresh, "oauth")
    vault.put("GOOGLE_ACCOUNT", json.dumps({"email": email, "scopes": str(tok.get("scope", "")).split(),
                                            "connected_at": int(time.time())}), "oauth")
    _TOKEN.clear()
    _TOKEN.update(access=tok.get("access_token", ""), exp=time.time() + int(tok.get("expires_in", 0)) - 60)
    return RedirectResponse("/?google=connected#settings", status_code=303)


async def access_token() -> str:
    """A fresh Google access token from the stored refresh token (cached until a minute before it expires)."""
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
    refresh = vault.read("GOOGLE_REFRESH_TOKEN", GOOGLE, "revoke at google")
    revoked = False
    if refresh:
        async with _http() as c:
            r = await c.post(REVOKE_URL, data={"token": refresh})
        revoked = r.status_code == 200
    vault.delete("GOOGLE_REFRESH_TOKEN", actor)
    vault.delete("GOOGLE_ACCOUNT", actor)
    _TOKEN.clear()
    return {"ok": True, "revoked_at_google": revoked}


# ------------------------------------------------------------------ AGOS Mail (Gmail API)
def _hdr(msg: dict, name: str) -> str:
    for h in msg.get("payload", {}).get("headers", []):
        if h.get("name", "").lower() == name.lower():
            return h.get("value", "")
    return ""


@router.get("/api/admin/mail/inbox")
async def mail_inbox(request: Request, limit: int = 10, q: str = "", x_admin_code: str | None = Header(None)):
    require_admin(request, x_admin_code)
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
    return {"messages": out}


async def gmail_send(to: str, subject: str, body: str, extra: dict | None = None) -> dict:
    """Sends one message from the connected account. Callers decide who may trigger it (owner-only routes)."""
    acct = google_account("send mail")
    if not acct.get("email"):
        raise HTTPException(409, "حساب Google غير مربوط.")
    tok = await access_token()
    m = EmailMessage()
    m["To"], m["From"], m["Subject"] = to, acct["email"], subject
    for k, v in (extra or {}).items():
        m[k] = v
    m.set_content(body)
    raw = base64.urlsafe_b64encode(m.as_bytes()).decode()
    async with _http() as c:
        r = await c.post(f"{GMAIL}/messages/send", json={"raw": raw}, headers={"authorization": f"Bearer {tok}"})
    if r.status_code != 200:
        raise HTTPException(502, f"Gmail: {r.status_code}")
    return {"id": r.json().get("id"), "to": to, "from": acct["email"]}


@router.post("/api/admin/mail/test")
async def mail_test(request: Request, x_admin_code: str | None = Header(None)):
    """Sends one message from the connected account to itself: proves sending works without mailing anyone else."""
    require_admin(request, x_admin_code)
    acct = google_account("mail test")
    if not acct.get("email"):
        raise HTTPException(409, "حساب Google غير مربوط.")
    r = await gmail_send(acct["email"], "AGOS Mail: رسالة اختبار",
                         f"رسالة اختبار من AGOS في {time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime())} UTC.\n"
                         "لا حاجة للرد.")
    return {"ok": True, "id": r["id"], "to": r["to"]}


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
    try:
        if r["kind"] == "mail.send":
            p = r["payload"]
            out = await gmail_send(p["to"], p["subject"], p["body"], {"X-AGOS-Request": r["id"]})
        elif r["kind"] == "browser.session_read":  # one read-only render with the owner's authorized session
            from . import browser_sessions
            out = await browser_sessions.execute_request(r, actor)
        elif r["kind"] == "tool.call":  # the stored arguments, once (claim() above is the once)
            from . import tool_registry
            ok, out = await tool_registry.execute_approved(r)
            if not ok:  # recorded as failed by the handler below
                raise HTTPException(502, out.get("error") or "تعذّر التنفيذ.")
        elif r["kind"] == "account.register":  # owner-assisted signup: account record + hand-off, never auto-filled
            from . import accounts
            try:
                out = await accounts.execute_registration(r, actor)
            except accounts.AccountError as e:
                raise HTTPException(409, accounts.ERR_AR.get(str(e), str(e))) from e
        elif r["kind"] == "tool.promote":  # sha256 re-checked; any change cancels the approval
            from . import toolsmith
            try:
                out = toolsmith.promote(r, actor)
            except toolsmith.ToolsmithError as e:
                raise HTTPException(409, "تغيّر محتوى الأداة بعد طلب الموافقة؛ أُلغيت الموافقة وأُعيدت مسودة."
                                    if str(e) == "hash_mismatch" else str(e)) from e
        elif r["kind"] in approvals.REVIEW_ONLY:  # the owner reviewed it: recorded, nothing is executed
            out = {"reviewed": True, "executed": False}
        elif r["kind"] == "whatsapp.send":
            from . import whatsapp
            try:
                out = await whatsapp.execute(r)
            except whatsapp.WhatsAppError as e:
                raise HTTPException(502, whatsapp.ERR_AR.get(str(e), str(e))) from e
        else:  # pragma: no cover - KINDS is closed
            raise HTTPException(400, "نوع طلب غير مدعوم.")
    except HTTPException as e:
        approvals.finish(req_id, False, {"error": str(e.detail)})
        raise
    except Exception as e:  # network errors etc.: recorded, never silently retried
        approvals.finish(req_id, False, {"error": type(e).__name__})
        raise HTTPException(502, "تعذّر التنفيذ؛ سُجّل الطلب كفاشل.") from e
    return approvals.finish(req_id, True, out)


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
