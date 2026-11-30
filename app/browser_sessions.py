"""Authorized browser sessions (جلسات المتصفح المصرّح بها), app side. Design: docs/research/BROWSER_SESSIONS.md.

The owner logs in to a website himself, inside AGOS's browser worker, and then explicitly authorizes AGOS to use
that one session for its registrable domain(s). Nothing here ever sees or stores his password: the login page is
streamed to the owner panel as JPEG frames and his clicks/keystrokes are relayed to the worker (never logged).

Storage (no DB migration): a directory next to the vault (default /data/vault/browser_sessions/, mode 700).
- index.json: metadata + audit only (id, label, allowed domains, created/expires, last used, use count, status).
- <id>.bin: the captured Playwright storage_state, AES-256-GCM under a key derived from AGOS_BYOK_KEK with its own
  HKDF info ("agos-browser-sessions-v1"); the session id is the associated data, so a blob cannot be swapped.
- results/<request id>.bin: the text of an approved read, encrypted the same way, kept until the run picks it up
  (one time) or 24 hours, and deleted when the session is revoked.

Rules:
- No API returns cookies or storage_state. listing()/describe() expose metadata only.
- Use = one read-only render (GET/HEAD) of a URL whose eTLD+1 is in the session's allowed domains, filed by an agent
  as an AGOS Request and executed only when the owner approves it (approval tier). Every use or refusal is audited.
- Revoke deletes the encrypted blob and pending results first, then tells the worker to close every live context of
  that session at once; any later use is refused (no blob) even if the worker could not be reached.
- Expired sessions are refused and their blob deleted.
"""
from __future__ import annotations

import base64
import functools
import json
import os
import re
import secrets
import tempfile
import threading
import time
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field

from . import vault
from .research import browser
from .research import domains

router = APIRouter()
WORKER_TRANSPORT = None  # tests: an httpx transport standing in for the worker
KEY_INFO = b"agos-browser-sessions-v1"
DEFAULT_TTL_DAYS, MAX_TTL_DAYS = 7, 30
MAX_SESSIONS, MAX_RESULT_CHARS, RESULT_TTL_S = 20, 20_000, 86_400
LOGIN_TTL_S = 1800
ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_LOCK = threading.Lock()
LOGINS: dict[str, dict] = {}  # live owner logins in progress (memory only)


class SessionError(Exception):
    pass


ERR_AR = {
    "not_enabled": "الجلسات المصرّح بها غير مفعّلة: تحتاج AGOS_BYOK_KEK وعامل المتصفح.",
    "bad_url": "رابط غير صالح (http/https فقط).", "unsafe_address": "لا يُسمح بالعناوين الداخلية.",
    "bad_domains": "النطاقات المسموحة غير صالحة: اكتب النطاق المسجَّل مثل example.com (حتى 5 نطاقات).",
    "login_not_found": "جلسة الدخول انتهت أو غير موجودة. ابدأ من جديد.", "too_many": "بلغت الحد الأقصى للجلسات (20).",
    "nothing_captured": "لم يُلتقط أي كوكي أو تخزين للنطاقات المسموحة؛ تأكد أنك سجّلت الدخول في الموقع نفسه.",
    "not_found": "الجلسة غير موجودة.", "revoked": "أُلغيت هذه الجلسة.", "expired": "انتهت صلاحية الجلسة.",
    "domain_mismatch": "الرابط خارج نطاقات هذه الجلسة.", "worker_unavailable": "عامل المتصفح غير متاح الآن.",
    "too_many_logins": "يوجد تسجيلا دخول مفتوحان؛ أغلق أحدهما أولًا.", "no_session": "لا توجد جلسة مصرّح بها لهذا النطاق.",
}


# ------------------------------------------------------------------ storage
def base_dir() -> str:
    return os.environ.get("AGOS_BROWSER_SESSIONS_DIR") or os.path.join(os.path.dirname(vault.path()), "browser_sessions")


def _index_path() -> str:
    return os.path.join(base_dir(), "index.json")


def _blob_path(sid: str) -> str:
    return os.path.join(base_dir(), f"{sid}.bin")


def _result_path(rid: str) -> str:
    return os.path.join(base_dir(), "results", f"{rid}.bin")


def enabled() -> bool:
    return vault.configured() and browser.configured()


def _ensure_dir() -> None:
    os.makedirs(os.path.join(base_dir(), "results"), mode=0o700, exist_ok=True)


def _write(p: str, data: bytes) -> None:
    _ensure_dir()
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(p), prefix=".bs-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def _remove(p: str) -> bool:
    try:
        size = os.path.getsize(p)
        with open(p, "r+b") as f:  # best effort overwrite before unlink (journaling/SSD may keep old blocks)
            f.write(os.urandom(size))
            f.flush()
            os.fsync(f.fileno())
        os.remove(p)
        return True
    except FileNotFoundError:
        return False


def _load() -> dict:
    try:
        with open(_index_path(), encoding="utf-8") as f:
            d = json.load(f)
    except FileNotFoundError:
        d = {}
    except ValueError as e:
        raise SessionError("store_corrupt") from e
    d.setdefault("sessions", {})
    d.setdefault("audit", [])
    d.setdefault("results", {})
    return d


def _save(d: dict) -> None:
    d["audit"] = d["audit"][-1000:]
    _write(_index_path(), json.dumps(d, ensure_ascii=False).encode())


def _key() -> bytes:
    return vault.subkey(KEY_INFO)


def _seal(obj, aad: bytes) -> bytes:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    nonce = os.urandom(12)
    ct = AESGCM(_key()).encrypt(nonce, json.dumps(obj, ensure_ascii=False).encode(), aad)
    return json.dumps({"v": 1, "nonce": base64.b64encode(nonce).decode(), "ct": base64.b64encode(ct).decode()}).encode()


def _open(p: str, aad: bytes):
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    try:
        with open(p, "rb") as f:
            e = json.loads(f.read())
    except FileNotFoundError:
        return None
    try:
        return json.loads(AESGCM(_key()).decrypt(base64.b64decode(e["nonce"]), base64.b64decode(e["ct"]), aad))
    except (InvalidTag, KeyError, ValueError) as ex:
        raise SessionError("key_mismatch") from ex


def _audit(d: dict, action: str, sid: str = "", actor: str = "", **kw) -> None:
    e = {"at": int(time.time()), "action": action, "session_id": sid, "actor": (actor or "")[:20]}
    e.update({k: (str(v)[:200] if v is not None else None) for k, v in kw.items()})
    d["audit"].append(e)


def _safe_url(url: str) -> str:
    """What the audit keeps of a URL: scheme, host and path. The query can carry tokens, so it is dropped."""
    p = urlparse(url or "")
    return f"{p.scheme}://{p.hostname or ''}{p.path or ''}"[:200]


PUBLIC_FIELDS = ("id", "label", "allowed_domains", "start_host", "created", "expires", "last_used", "uses", "refused",
                 "status", "policy", "cookies", "origins", "revoked_at")


def _public(m: dict) -> dict:
    return {k: m.get(k) for k in PUBLIC_FIELDS}


def _sweep(d: dict) -> bool:
    """Expired sessions lose their blob; stale results are deleted. Returns True if anything changed."""
    now, changed = time.time(), False
    for sid, m in d["sessions"].items():
        if m["status"] == "active" and m["expires"] <= now:
            _remove(_blob_path(sid))
            m["status"] = "expired"
            _audit(d, "expired", sid, "system")
            changed = True
    for rid, r in list(d["results"].items()):
        if r["created"] + RESULT_TTL_S <= now or d["sessions"].get(r["session_id"], {}).get("status") != "active":
            _remove(_result_path(rid))
            del d["results"][rid]
            changed = True
    return changed


def listing() -> list[dict]:
    with _LOCK:
        d = _load()
        if _sweep(d):
            _save(d)
    return [_public(m) for m in sorted(d["sessions"].values(), key=lambda m: -m["created"])]


def audit(limit: int = 50) -> list[dict]:
    return list(reversed(_load()["audit"][-limit:]))


def describe(sid: str) -> dict | None:
    m = _load()["sessions"].get(sid)
    return _public(m) if m else None


def status() -> dict:
    if not enabled():
        return {"enabled": False}
    try:
        ss = _load()["sessions"].values()
        return {"enabled": True, "active": sum(1 for m in ss if m["status"] == "active" and m["expires"] > time.time())}
    except SessionError as e:
        return {"enabled": True, "error": str(e)}


def active_for(url: str) -> dict | None:
    """The newest active session whose allowed domains cover this URL (metadata only)."""
    now = time.time()
    for m in sorted(_load()["sessions"].values(), key=lambda m: -m["created"]):
        if m["status"] == "active" and m["expires"] > now and domains.url_allowed(url, m["allowed_domains"]):
            return _public(m)
    return None


# ------------------------------------------------------------------ worker calls
async def _worker(path: str, payload: dict, timeout: float = 45) -> dict:
    url, secret = os.environ.get("BROWSER_WORKER_URL", ""), os.environ.get("BROWSER_WORKER_SECRET", "")
    if not (url and secret):
        raise SessionError("worker_unavailable")
    body = json.dumps(payload, ensure_ascii=False).encode()
    ts = int(time.time())
    headers = {"content-type": "application/json", "x-agos-ts": str(ts), "x-agos-signature": browser.sign(secret, body, ts)}
    try:
        async with httpx.AsyncClient(timeout=timeout, transport=WORKER_TRANSPORT) as c:
            r = await c.post(url.rstrip("/") + path, content=body, headers=headers)
    except Exception as e:  # noqa: BLE001
        raise SessionError("worker_unavailable") from e
    if r.status_code != 200:
        raise SessionError(f"worker_http_{r.status_code}")
    return r.json()


async def _check_public(url: str) -> None:
    import asyncio

    from . import tools
    p = urlparse(url or "")
    if p.scheme not in ("http", "https") or not p.hostname or p.username or p.password:
        raise SessionError("bad_url")
    if not await asyncio.to_thread(tools._resolve_public, p.hostname):
        raise SessionError("unsafe_address")


# ------------------------------------------------------------------ owner login flow
def _reap_logins() -> None:
    now = time.time()
    for k in [k for k, v in LOGINS.items() if now - v["created"] > LOGIN_TTL_S]:
        LOGINS.pop(k, None)


async def start_login(start_url: str, label: str, allowed_domains, ttl_days: int, actor: str) -> dict:
    if not enabled():
        raise SessionError("not_enabled")
    await _check_public(start_url)
    try:
        allowed = domains.normalize_allowed(allowed_domains or [domains.url_domain(start_url) or ""])
    except ValueError as e:
        raise SessionError("bad_domains") from e
    _reap_logins()
    lid = "lg_" + secrets.token_urlsafe(12)
    d = await _worker("/login/start", {"login_id": lid, "start_url": start_url}, timeout=60)
    if not d.get("ok"):
        await _worker("/login/cancel", {"login_id": lid})
        raise SessionError(d.get("failure") or "worker_error")
    LOGINS[lid] = {"label": " ".join(str(label or "").split())[:80] or allowed[0], "allowed": allowed,
                   "ttl_days": max(1, min(MAX_TTL_DAYS, int(ttl_days or DEFAULT_TTL_DAYS))),
                   "start_host": urlparse(start_url).hostname, "created": time.time(), "actor": actor}
    with _LOCK:
        d2 = _load()
        _audit(d2, "login_started", "", actor, host=urlparse(start_url).hostname, login=lid[:11])
        _save(d2)
    return {"login_id": lid, "allowed_domains": allowed, "label": LOGINS[lid]["label"]}


def _live(lid: str) -> dict:
    _reap_logins()
    L = LOGINS.get(lid) if ID_RE.match(lid or "") else None
    if not L:
        raise SessionError("login_not_found")
    return L


async def login_frame(lid: str) -> dict:
    _live(lid)
    d = await _worker("/login/frame", {"login_id": lid}, timeout=20)
    if not d.get("ok"):
        if d.get("failure") in ("login_not_found", "unsafe_redirect"):
            LOGINS.pop(lid, None)
        raise SessionError(d.get("failure") or "frame_failed")
    return d


async def login_input(lid: str, events: list) -> dict:
    """Relays the owner's clicks/keys. The events are never logged, audited or stored, only forwarded."""
    _live(lid)
    d = await _worker("/login/input", {"login_id": lid, "events": events}, timeout=60)
    if not d.get("ok"):
        raise SessionError(d.get("failure") or "input_failed")
    return {"done": int(d.get("done") or 0), "failed": int(d.get("failed") or 0)}


async def login_cancel(lid: str, actor: str) -> dict:
    LOGINS.pop(lid, None)
    try:
        await _worker("/login/cancel", {"login_id": lid})
    except SessionError:
        pass
    with _LOCK:
        d = _load()
        _audit(d, "login_cancelled", "", actor, login=lid[:11])
        _save(d)
    return {"ok": True}


async def login_save(lid: str, actor: str) -> dict:
    """Captures the session in the worker, encrypts it here, returns metadata only (never the state)."""
    L = _live(lid)
    with _LOCK:
        if sum(1 for m in _load()["sessions"].values() if m["status"] == "active") >= MAX_SESSIONS:
            raise SessionError("too_many")
    d = await _worker("/login/save", {"login_id": lid, "allowed_domains": L["allowed"]}, timeout=30)
    LOGINS.pop(lid, None)
    if not d.get("ok"):
        raise SessionError(d.get("failure") or "capture_failed")
    state = domains.filter_storage_state(d.get("storage_state"), L["allowed"])  # filtered again, here
    del d
    if not state["cookies"] and not state["origins"]:
        raise SessionError("nothing_captured")
    sid = "bs_" + secrets.token_urlsafe(12)
    now = int(time.time())
    meta = {"id": sid, "label": L["label"], "allowed_domains": L["allowed"], "start_host": L["start_host"],
            "created": now, "expires": now + L["ttl_days"] * 86_400, "last_used": None, "uses": 0, "refused": 0,
            "status": "active", "policy": "approval", "cookies": len(state["cookies"]),
            "origins": len(state["origins"]), "revoked_at": None}
    with _LOCK:
        _write(_blob_path(sid), _seal(state, b"agos-bs:" + sid.encode()))
        del state
        dd = _load()
        dd["sessions"][sid] = meta
        _audit(dd, "authorized", sid, actor, domains=",".join(meta["allowed_domains"]), cookies=meta["cookies"])
        _save(dd)
    return _public(meta)


# ------------------------------------------------------------------ revoke
async def revoke(sid: str, actor: str) -> dict:
    """Blob and pending results are deleted first (so no new use can start), then live contexts are closed."""
    with _LOCK:
        d = _load()
        m = d["sessions"].get(sid)
        if not m:
            raise SessionError("not_found")
        blob = _remove(_blob_path(sid))
        for rid in [k for k, r in d["results"].items() if r["session_id"] == sid]:
            _remove(_result_path(rid))
            del d["results"][rid]
        was = m["status"]
        m.update(status="revoked", revoked_at=int(time.time()))
        _audit(d, "revoked", sid, actor, previous=was, blob_deleted=blob)
        _save(d)
    closed, worker_ok = 0, True
    try:
        closed = int((await _worker("/sessions/revoke", {"session_id": sid}, timeout=15)).get("closed_contexts") or 0)
    except SessionError:
        worker_ok = False  # the blob is gone already: nothing can start a new use; the worker drops it on restart
    return {"ok": True, "blob_deleted": blob, "closed_contexts": closed, "worker_notified": worker_ok}


# ------------------------------------------------------------------ use (read-only, approved)
async def use(sid: str, url: str, *, run_id: str = "", request_id: str = "", actor: str = "") -> browser.BrowserResult:
    """One read-only render with the session. Refusals are audited too."""
    def refuse(why: str) -> browser.BrowserResult:
        with _LOCK:
            d = _load()
            if sid in d["sessions"]:
                d["sessions"][sid]["refused"] = int(d["sessions"][sid].get("refused") or 0) + 1
            _audit(d, "refused", sid, actor, reason=why, url=_safe_url(url), run_id=run_id, request=request_id)
            _save(d)
        return browser.BrowserResult(False, url, failure=f"session_{why}")

    if not enabled():
        return browser.BrowserResult(False, url, failure="session_not_enabled")
    with _LOCK:
        d = _load()
        if _sweep(d):
            _save(d)
        m = d["sessions"].get(sid)
    if not m:
        return refuse("not_found")
    if m["status"] != "active":
        return refuse(m["status"])
    if m["expires"] <= time.time():
        return refuse("expired")
    if not domains.url_allowed(url, m["allowed_domains"]):
        return refuse("domain_mismatch")
    state = _open(_blob_path(sid), b"agos-bs:" + sid.encode())
    if state is None:
        return refuse("revoked")
    with _LOCK:
        d = _load()
        mm = d["sessions"][sid]
        mm["uses"] = int(mm.get("uses") or 0) + 1
        mm["last_used"] = int(time.time())
        _audit(d, "used", sid, actor, url=_safe_url(url), run_id=run_id, request=request_id)
        _save(d)
    session = {"id": sid, "allowed_domains": m["allowed_domains"], "expires": m["expires"], "storage_state": state}
    req = browser.BrowserRequest(url, action="render", wait_s=12, session_scope=sid, use_authorized_session=True,
                                 approval_id=request_id or "owner", run_id=run_id or None)
    res = await browser.BrowserClient(transport=WORKER_TRANSPORT).render(req, session=session)
    del session, state
    if res.ok and not domains.url_allowed(res.url, m["allowed_domains"]):  # the app checks the final URL as well
        res = browser.BrowserResult(False, url, failure="session_cross_domain_redirect")
    with _LOCK:
        d = _load()
        _audit(d, "result", sid, actor, ok=res.ok, failure=res.failure, request=request_id)
        _save(d)
    return res


# ------------------------------------------------------------------ AGOS Requests integration (approval tier)
def validate_request(payload: dict) -> dict:
    from .approvals import ApprovalError
    url = str(payload.get("url") or "").strip()
    sid = str(payload.get("session_id") or "")
    m = _load()["sessions"].get(sid) if ID_RE.match(sid) else None
    if not m or m["status"] != "active" or m["expires"] <= time.time():
        raise ApprovalError("no_session")
    if not domains.url_allowed(url, m["allowed_domains"]) or len(url) > 2000:
        raise ApprovalError("domain_mismatch")
    return {"session_id": sid, "label": m["label"], "url": url, "domain": domains.url_domain(url)}


async def execute_request(r: dict, actor: str) -> dict:
    """Called by admin.requests_approve: performs exactly the stored read, stores the text encrypted for the run."""
    p = r["payload"]
    res = await use(p["session_id"], p["url"], run_id=r.get("run_id") or "", request_id=r["id"], actor=actor)
    if not res.ok:
        raise HTTPException(409 if (res.failure or "").startswith("session_") else 502,
                            f"لم تُقرأ الصفحة: {res.failure}")
    text = res.text[:MAX_RESULT_CHARS]
    with _LOCK:
        d = _load()
        _write(_result_path(r["id"]), _seal({"text": text, "title": res.title, "url": res.url, "read_at": res.read_at},
                                            b"agos-bsr:" + r["id"].encode()))
        d["results"][r["id"]] = {"session_id": p["session_id"], "run_id": r.get("run_id") or "", "url": p["url"],
                                 "created": int(time.time())}
        _save(d)
    return {"title": res.title[:200], "chars": len(text), "final_host": urlparse(res.url).hostname,
            "read_at": res.read_at}


def pickup(run_id: str, url: str) -> dict | None:
    """The run that filed an approved read gets its text once; then the encrypted result is deleted."""
    if not run_id:
        return None
    with _LOCK:
        d = _load()
        rid = next((k for k, r in d["results"].items() if r["run_id"] == run_id and r["url"] == url), None)
        if not rid:
            return None
        out = _open(_result_path(rid), b"agos-bsr:" + rid.encode())
        _remove(_result_path(rid))
        del d["results"][rid]
        _audit(d, "picked_up", "", "agent", request=rid, run_id=run_id)
        _save(d)
    return out


async def read_with_session(spec) -> str:
    """Agent tool. Files an AGOS Request; the owner approves each read. A later call by the same run gets the text."""
    from . import approvals
    try:
        d = json.loads(spec) if isinstance(spec, str) and spec.strip().startswith("{") else (
            dict(spec) if isinstance(spec, dict) else {"url": str(spec or "")})
    except (ValueError, TypeError):
        return 'خطأ: المدخل يجب أن يكون {"url": "https://..."}.'
    url = str(d.get("url") or "").strip()
    if not enabled() or not approvals.enabled():
        return "خطأ: الجلسات المصرّح بها غير مفعّلة على هذا الخادم."
    run_id = approvals.RUN_ID.get()
    got = pickup(run_id, url)
    if got:
        return (f"[قُرئت بجلسة المالك المصرّح بها بعد موافقته؛ {got.get('read_at', '')}]\n"
                f"العنوان: {got.get('title', '')}\nالرابط: {got.get('url', '')}\n\n{got.get('text', '')}")
    m = active_for(url)
    if not m:
        return "خطأ: لا توجد جلسة مصرّح بها لنطاق هذا الرابط. استخدم fetch_url للصفحات العامة."
    pend = [r for r in approvals.listing("pending") if r["kind"] == "browser.session_read"
            and r.get("run_id") == run_id and r["payload"].get("url") == url]
    if pend:
        return f"الطلب {pend[0]['id']} ما زال بانتظار موافقة المالك. لا تكرر الطلب؛ تابع بما لديك."
    try:
        r = approvals.create("browser.session_read", f"قراءة {domains.url_domain(url)} بجلسة «{m['label']}»",
                             {"session_id": m["id"], "url": url}, run_id)
    except approvals.ApprovalError as e:
        return f"خطأ: {approvals.ERR_AR.get(str(e), str(e))}."
    return (f"سُجّل الطلب {r['id']} في «طلبات AGOS»: قراءة الصفحة بجلسة المالك تحتاج موافقته. لم يُقرأ شيء بعد. "
            "اذكر في إجابتك أن القراءة بانتظار الموافقة، ولا تخترع محتوى الصفحة.")


# ------------------------------------------------------------------ owner API
def _http(fn):
    @functools.wraps(fn)  # FastAPI reads the endpoint's signature through __wrapped__
    async def wrap(*a, **kw):
        try:
            return await fn(*a, **kw)
        except SessionError as e:
            code = {"not_found": 404, "login_not_found": 404, "not_enabled": 503, "worker_unavailable": 503}.get(str(e), 400)
            raise HTTPException(code, ERR_AR.get(str(e), str(e))) from e
        except vault.VaultError as e:
            raise HTTPException(503, str(e)) from e
    return wrap


def _admin(request: Request, code: str | None) -> str:
    from .admin import require_admin
    return require_admin(request, code)


class LoginIn(BaseModel):
    start_url: str = Field(min_length=8, max_length=2000)
    label: str = Field("", max_length=80)
    allowed_domains: list[str] = Field(default_factory=list, max_length=5)
    ttl_days: int = Field(DEFAULT_TTL_DAYS, ge=1, le=MAX_TTL_DAYS)


class InputIn(BaseModel):
    events: list[dict] = Field(default_factory=list, max_length=60)


@router.get("/api/admin/browser-sessions")
async def api_list(request: Request, x_admin_code: str | None = Header(None)):
    _admin(request, x_admin_code)
    if not enabled():
        return {"enabled": False, "note": ERR_AR["not_enabled"], "sessions": [], "logins": [], "audit": []}
    try:
        return {"enabled": True, "sessions": listing(), "audit": audit(40),
                "logins": [{"login_id": k, "label": v["label"], "allowed_domains": v["allowed"],
                            "created": int(v["created"])} for k, v in LOGINS.items()]}
    except (SessionError, vault.VaultError) as e:
        raise HTTPException(503, str(e)) from e


@router.post("/api/admin/browser-sessions/login")
@_http
async def api_login_start(body: LoginIn, request: Request, x_admin_code: str | None = Header(None)):
    actor = _admin(request, x_admin_code)
    return await start_login(body.start_url, body.label, body.allowed_domains, body.ttl_days, actor)


@router.get("/api/admin/browser-sessions/login/{lid}/frame")
@_http
async def api_login_frame(lid: str, request: Request, x_admin_code: str | None = Header(None)):
    _admin(request, x_admin_code)
    d = await login_frame(lid)
    return Response(base64.b64decode(d["jpeg_b64"]), media_type="image/jpeg",
                    headers={"cache-control": "no-store", "x-page-url": d.get("url", "").encode("ascii", "ignore").decode(),
                             "x-page-tabs": str(d.get("tabs", 1)), "x-page-width": str(d.get("width", 1280)),
                             "x-page-height": str(d.get("height", 800))})


@router.post("/api/admin/browser-sessions/login/{lid}/input")
@_http
async def api_login_input(lid: str, body: InputIn, request: Request, x_admin_code: str | None = Header(None)):
    _admin(request, x_admin_code)
    return await login_input(lid, body.events)


@router.post("/api/admin/browser-sessions/login/{lid}/save")
@_http
async def api_login_save(lid: str, request: Request, x_admin_code: str | None = Header(None)):
    actor = _admin(request, x_admin_code)
    return {"session": await login_save(lid, actor)}


@router.post("/api/admin/browser-sessions/login/{lid}/cancel")
@_http
async def api_login_cancel(lid: str, request: Request, x_admin_code: str | None = Header(None)):
    actor = _admin(request, x_admin_code)
    return await login_cancel(lid, actor)


@router.delete("/api/admin/browser-sessions/{sid}")
@_http
async def api_revoke(sid: str, request: Request, x_admin_code: str | None = Header(None)):
    actor = _admin(request, x_admin_code)
    if not ID_RE.match(sid):
        raise SessionError("not_found")
    return await revoke(sid, actor)
