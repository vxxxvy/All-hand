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

import asyncio
import base64
import functools
import json
import logging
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

log = logging.getLogger("agos.browser_sessions")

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
    for k in vault.subkeys(KEY_INFO):  # current key, then the legacy one inside the migration window
        try:
            return json.loads(AESGCM(k).decrypt(base64.b64decode(e["nonce"]), base64.b64decode(e["ct"]), aad))
        except (InvalidTag, KeyError, ValueError):
            continue
    raise SessionError("key_mismatch")


def _audit(d: dict, action: str, sid: str = "", actor: str = "", **kw) -> None:
    e = {"at": int(time.time()), "action": action, "session_id": sid, "actor": (actor or "")[:20]}
    e.update({k: (str(v)[:200] if v is not None else None) for k, v in kw.items()})
    d["audit"].append(e)


def _safe_url(url: str) -> str:
    """What the audit keeps of a URL: scheme, host and path. The query can carry tokens, so it is dropped."""
    p = urlparse(url or "")
    return f"{p.scheme}://{p.hostname or ''}{p.path or ''}"[:200]


PUBLIC_FIELDS = ("id", "label", "allowed_domains", "start_host", "created", "expires", "last_used", "uses", "refused",
                 "status", "policy", "cookies", "origins", "revoked_at", "run_id", "handoff")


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


# F3 (#579): opening a third-party login page in the worker is an outbound contact. It runs only inside the
# browser_handoff builtin (an agent's hand-off) or approved_account_register (the owner-approved registration's
# hand-off), both admitted by the registry, or the owner_browser_login builtin (the
# owner's endpoints, through app/admin.py run_owner_effect). Anywhere else it refuses before the worker is asked.
LOGIN_TOOL = "owner_browser_login"
LOGIN_OPEN_TOOLS = ("browser_handoff", "approved_account_register", LOGIN_TOOL)


def login_policy(args: dict) -> str:
    """tool_contract.POLICIES: owner_browser_login. Sessions enabled; a URL the worker may open (http/https)."""
    if not enabled():
        return "not_enabled"
    return "" if urlparse(str(args.get("start_url") or "")).scheme in ("http", "https") else "bad_url"


async def login_effect(spec: dict) -> str:
    """The owner_browser_login builtin (app/tools.py): opens one login context for the owner."""
    from . import tool_contract  # noqa: PLC0415
    from .admin import OWNER_EFFECT_SCHEMA  # noqa: PLC0415
    if tool_contract.GATEWAY.get() != LOGIN_TOOL:
        return f"{tool_contract.ERROR_MARK}: {LOGIN_TOOL} يُشغَّل فقط عبر سجل الأدوات وعقدها. [403|gateway:not_admitted]"
    try:
        out = await start_login(spec["start_url"], spec.get("label") or "", spec.get("allowed_domains") or None,
                                int(spec.get("ttl_days") or DEFAULT_TTL_DAYS), str(spec.get("actor") or "owner"))
        facts = {"ok": True, "login": out}
    except SessionError as e:
        facts = {"ok": False, "error": str(e)[:80]}
    return json.dumps({"schema": OWNER_EFFECT_SCHEMA, "tool": LOGIN_TOOL, **facts}, ensure_ascii=False, sort_keys=True)


async def open_login(start_url: str, label: str, allowed_domains, ttl_days: int, actor: str) -> dict:
    """The owner's endpoints open a login context only through the gateway. Raises SessionError like start_login."""
    from . import admin  # noqa: PLC0415
    args = {"start_url": str(start_url)[:2048], "label": str(label or "")[:80],
            "allowed_domains": [str(x)[:253] for x in (allowed_domains or [])][:20],
            "ttl_days": max(1, min(MAX_TTL_DAYS, int(ttl_days or DEFAULT_TTL_DAYS))), "actor": (actor or "owner")[:40]}
    res = await admin.run_owner_effect(LOGIN_TOOL, args, actor, task=LOGIN_TOOL,
                                       chain="login:" + secrets.token_hex(8))
    if res.get("status") != "ok":
        code = str(res.get("code") or "")
        raise SessionError(code.split(":", 1)[1] if code.startswith("policy:") else "gateway_refused")
    if not res["receipt"].get("ok"):
        raise SessionError(str(res["receipt"].get("error") or "worker_error"))
    return res["receipt"]["login"]


async def start_login(start_url: str, label: str, allowed_domains, ttl_days: int, actor: str) -> dict:
    from . import tool_contract  # noqa: PLC0415
    if tool_contract.GATEWAY.get() not in LOGIN_OPEN_TOOLS:
        raise SessionError("not_admitted")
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
    if not L and ID_RE.match(lid or ""):
        L = _rehydrate(lid)  # a hand-off's login survives a restart of this process (its metadata is durable)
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
            "origins": len(state["origins"]), "revoked_at": None,
            # a session captured from a task's hand-off belongs to that task: revoked when the task ends
            "run_id": L.get("run_id", ""), "handoff": L.get("handoff", "")}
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
# The only builtins inside which an owner's authorized session may be used (tool_contract.GATEWAY, opened only by
# app/tool_registry.py while it runs that builtin through tool_contract.run): an approved browser.session_read
# (app/admin.py _gateway_run) and the verification read of an owner-reported registration (app/admin.py
# run_registration_verify). Any other caller is refused (audited) before the session blob is opened.
SESSION_USE_TOOLS = ("approved_session_read", "registration_verify_read")


async def use(sid: str, url: str, *, run_id: str = "", request_id: str = "", actor: str = "") -> browser.BrowserResult:
    """One read-only render with the session, only inside one of SESSION_USE_TOOLS (see above). Refusals are
    audited too."""
    from . import tool_contract  # noqa: PLC0415
    if tool_contract.GATEWAY.get() not in SESSION_USE_TOOLS:
        with _LOCK:
            d = _load()
            _audit(d, "refused", sid, actor, reason="not_through_gateway", url=_safe_url(url), run_id=run_id,
                   request=request_id)
            _save(d)
        return browser.BrowserResult(False, url, failure="session_not_through_gateway")
    return await _render_with_session(sid, url, run_id=run_id, request_id=request_id, actor=actor)


async def _render_with_session(sid: str, url: str, *, run_id: str = "", request_id: str = "",
                               actor: str = "") -> browser.BrowserResult:
    """The render itself (session policy: active, unexpired, allowed domain, final URL). Reached only from use()."""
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
    """Called by admin.requests_approve: performs exactly the stored read, stores the text encrypted for the run.
    Only inside its gateway builtin (approvals.require_gateway): called directly it refuses and reads nothing."""
    from . import approvals
    approvals.require_gateway("browser.session_read")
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
    return await open_login(body.start_url, body.label, body.allowed_domains, body.ttl_days, actor)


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
    actor = _admin(request, x_admin_code)
    return await owner_input("login", lid, body.events, actor)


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


# ------------------------------------------------------------------ owner hand-off (تسليم التحكم للمالك)
# A task's browser step that needs a human (log-in, MFA, a code, a CAPTCHA, a manual approval, a sign-up form) is
# never solved by AGOS. It becomes a hand-off: an operation (app/operations.py, kind "handoff") that opens the page
# in an isolated login context of the browser worker, and sends the owner a short-lived link. The owner opens it
# (signed in as owner AND holding the link's random token), does the step himself in that same browser context,
# and presses "done". The task then resumes in that same context: its state is captured into an authorized
# session (encrypted, task-scoped, approval-tier reads only) and the hand-off ends; the token is erased.
#
# - The link: AGOS_PUBLIC_URL (https only, else no link is issued) + "/handoff#t=<token>". The token is in the
#   fragment, which browsers never send to a server, so it is in no access log; the page sends it in a header.
#   Only its sha256 is stored. It carries no cookie, session token or credential. It expires with the hand-off
#   (HANDOFF_TTL_S); the owner can issue a new one (the old one stops working) from Settings.
# - Durable: the operation keeps url (without query), reason, allowed domains, the worker's login id, the token
#   hash, the expiry and the resume point. After a restart the login context is found again (_rehydrate); if the
#   worker lost it, the hand-off becomes session_lost, never silently "done".
# - Ending: when the task finishes or is cancelled (close_for_run), open hand-offs are cancelled, their worker
#   contexts closed, and sessions captured for the task are revoked (blob deleted).
HANDOFF_TTL_S = 900
HANDOFF_REASONS = ("login", "mfa", "otp", "captcha", "approval", "signup", "other")
HANDOFF_LIVE = ("waiting_owner", "owner_done")
HANDOFF_POLL_S = 2.0
HANDOFF_HOOKS: list = []  # callables(op) told when a hand-off ends (resumed / failed / expired / cancelled / lost)
REASON_AR = {"login": "تسجيل دخول", "mfa": "تحقق بخطوتين", "otp": "رمز تحقق", "captcha": "اختبار CAPTCHA",
             "approval": "موافقة يدوية", "signup": "إكمال تسجيل حساب", "other": "خطوة يدوية"}
ERR_AR.update({
    "no_tls": "لا يُصدر رابط تسليم إلا عبر https: اضبط AGOS_PUBLIC_URL بعنوان https.",
    "bad_reason": "سبب التسليم غير معروف.", "handoff_not_found": "رابط التسليم غير صالح.",
    "handoff_expired": "انتهت صلاحية رابط التسليم.", "handoff_closed": "هذه الخطوة انتهت ولم تعد مفتوحة.",
    "handoff_in_doubt": "توقف بدء جلسة التسليم قبل أن يُعرف إن بدأت؛ لم تُكرَّر.",
    "session_lost": "فقد عامل المتصفح جلسة التسليم (أُعيد تشغيله)؛ ابدأ الخطوة من جديد.",
})


def _ops():
    from . import operations  # noqa: PLC0415
    return operations


def public_base() -> str:
    base = (os.environ.get("AGOS_PUBLIC_URL") or "").rstrip("/")
    if not base.startswith("https://"):
        raise SessionError("no_tls")
    return base


def _tok_sha(token: str) -> str:
    import hashlib  # noqa: PLC0415
    return hashlib.sha256(("agos-handoff:" + (token or "")).encode()).hexdigest()


def handoff_link(token: str) -> str:
    return public_base() + "/handoff#t=" + token


def _notify(text: str, idem: str) -> None:
    try:
        from . import telegram  # noqa: PLC0415
        telegram.notify_event(text, idem)
    except Exception:  # noqa: BLE001  a notice never blocks the flow; the owner also sees it in Settings
        pass


def _rehydrate(lid: str) -> dict | None:
    """The login of a live hand-off, rebuilt from its durable operation (after this process restarted)."""
    ops = _ops()
    for op in ops.find("handoff", status=HANDOFF_LIVE):
        d = op["data"]
        if d.get("login_id") == lid:
            L = {"label": op["title"][:80], "allowed": d["allowed"], "ttl_days": 1, "start_host": d.get("start_host"),
                 "created": float(op["created"]), "actor": "owner", "run_id": op["run_id"], "handoff": op["id"]}
            LOGINS[lid] = L
            return L
    return None


def _issue_token(op_id: str) -> str:
    token = secrets.token_urlsafe(32)
    _ops().update_data(op_id, {"token_sha": _tok_sha(token)}, note="link issued")
    return token


async def request_handoff(url: str, reason: str, *, run_id: str = "", allowed_domains=None, label: str = "",
                          purpose: str = "", idem: str | None = None, actor: str = "agent") -> dict:
    """Open the page for the owner and tell him. Idempotent on (run, url, reason): asking again returns the same
    hand-off and starts nothing new. Returns {"op": public view, "duplicate": bool, "token": <server-side only>}."""
    import hashlib  # noqa: PLC0415
    ops = _ops()
    if not enabled():
        raise SessionError("not_enabled")
    if reason not in HANDOFF_REASONS:
        raise SessionError("bad_reason")
    public_base()  # no https, no link: refused before anything starts
    await _check_public(url)
    try:
        allowed = domains.normalize_allowed(allowed_domains or [domains.url_domain(url) or ""])
    except ValueError as e:
        raise SessionError("bad_domains") from e
    host = urlparse(url).hostname or ""
    idem = idem or f"handoff:{run_id or 'owner'}:{hashlib.sha256(url.encode()).hexdigest()[:16]}:{reason}"
    title = " ".join(str(label or "").split())[:80] or f"{REASON_AR[reason]}: {host}"
    op = ops.create("handoff", title, {"url": _safe_url(url), "reason": reason, "allowed": allowed, "start_host": host,
                                       "purpose": " ".join(str(purpose or "").split())[:200],
                                       "expires": int(time.time()) + HANDOFF_TTL_S},
                    owner="owner", run_id=run_id, status="waiting_owner", idem=idem)
    if op.get("duplicate"):
        return {"op": ops.public(op), "duplicate": True, "token": None}

    async def start():
        try:
            lid = (await start_login(url, title, allowed, 1, actor))["login_id"]
        except SessionError as e:
            raise ops.OpStepFailed(str(e)) from e
        LOGINS[lid].update(run_id=run_id, handoff=op["id"])
        return {"login_id": lid}
    try:
        got = await ops.step(op["id"], "start_login", start)
    except (ops.OpStepFailed, ops.OpError) as e:
        why = "handoff_in_doubt" if str(e) == "in_doubt" else str(e)
        ops.transition(op["id"], "failed", reason=why)
        _ended(op["id"])
        raise SessionError(why) from e
    ops.update_data(op["id"], {"login_id": got["result"]["login_id"]}, note="browser context opened",
                    resume_point="await_owner")
    token = _issue_token(op["id"])
    _notify(f"مطلوب تدخلك ({REASON_AR[reason]}) في {host}: افتح الرابط وأكمل الخطوة بنفسك ثم اضغط «تم». "
            f"الرابط صالح {HANDOFF_TTL_S // 60} دقيقة ولا يعمل إلا بعد دخولك كمالك.\n{handoff_link(token)}",
            idem=f"handoff:{op['id']}:ready")
    return {"op": ops.public(ops.get(op["id"])), "duplicate": False, "token": token}


def reissue_link(op_id: str, actor: str) -> str:
    """A new link for a live hand-off (the owner lost the message): the previous token stops working."""
    ops = _ops()
    op = ops.get(op_id)
    if not op or op["kind"] != "handoff":
        raise SessionError("handoff_not_found")
    if op["status"] != "waiting_owner":
        raise SessionError("handoff_closed")
    if op["data"].get("expires", 0) <= time.time():
        expire_handoff(op_id)
        raise SessionError("handoff_expired")
    token = _issue_token(op_id)
    ops.receipt(op_id, "handoff.link_reissued", True, facts={"by": actor[:24]})
    return handoff_link(token)


def by_token(token: str, statuses=HANDOFF_LIVE) -> dict:
    """The live hand-off this token opens, or SessionError. Constant-time comparison of the hashes."""
    import hmac  # noqa: PLC0415
    ops = _ops()
    if not token or len(token) > 200:
        raise SessionError("handoff_not_found")
    want = _tok_sha(token)
    for op in ops.find("handoff"):
        th = op["data"].get("token_sha") or ""
        if th and hmac.compare_digest(th, want):
            if op["status"] in HANDOFF_LIVE and op["data"].get("expires", 0) <= time.time():
                expire_handoff(op["id"])
                raise SessionError("handoff_expired")
            if op["status"] not in statuses:
                raise SessionError("handoff_closed")
            return op
    raise SessionError("handoff_not_found")


def _ended(op_id: str) -> None:
    from . import accounts  # noqa: PLC0415  registrations waiting on this hand-off
    op = _ops().get(op_id)
    for hook in [accounts.on_handoff_end, *HANDOFF_HOOKS]:
        try:
            hook(op)
        except Exception as e:  # noqa: BLE001  a listener (registration) never breaks the hand-off itself
            log.warning("handoff hook %s failed for %s: %s", getattr(hook, "__name__", hook), op_id,
                        type(e).__name__)


async def owner_done(token: str, actor: str) -> dict:
    """The owner says the step is done: recorded durably first, then the task resumes in the same context."""
    ops = _ops()
    op = by_token(token, ("waiting_owner", "owner_done"))
    if op["status"] == "waiting_owner":
        ops.transition(op["id"], "owner_done", reason=f"owner {actor[:24]} confirmed", resume_point="capture",
                       expect="waiting_owner")
    return await resume_handoff(op["id"], actor)


async def resume_handoff(op_id: str, actor: str = "owner") -> dict:
    """owner_done -> resumed: the login context becomes an authorized, task-scoped session (at most once, even
    across a restart), verified by an independent check of the stored session before it is claimed."""
    ops = _ops()
    op = ops.get(op_id)
    if not op or op["kind"] != "handoff":
        raise SessionError("handoff_not_found")
    if op["status"] in ("resumed", "closed", "expired", "cancelled", "failed", "session_lost"):
        return ops.public(op)  # idempotent: already resumed (or ended); nothing runs again
    if op["status"] != "owner_done":
        raise SessionError("handoff_closed")
    lid = op["data"].get("login_id", "")

    async def capture():
        try:
            s = await login_save(lid, actor)
        except SessionError as e:
            raise ops.OpStepFailed(str(e)) from e
        return {"session_id": s["id"], "cookies": s["cookies"]}
    try:
        got = (await ops.step(op_id, "capture", capture, retry_failed=False))["result"]
    except ops.OpStepFailed as e:
        lost = str(e) in ("login_not_found",)
        op = ops.transition(op_id, "session_lost" if lost else "failed", reason=str(e), data={"token_sha": None})
        _ended(op_id)
        return ops.public(op)
    except ops.OpError as e:  # in_doubt (an earlier capture stopped mid-way) or failed before: not repeated
        op = ops.transition(op_id, "failed", reason=f"capture_{e}", data={"token_sha": None})
        _ended(op_id)
        return ops.public(op)
    m = describe(got["session_id"]) or {}
    ok = (m.get("status") == "active" and int(m.get("cookies") or 0) + int(m.get("origins") or 0) > 0
          and os.path.exists(_blob_path(got["session_id"])) and m.get("handoff") == op_id
          and domains.url_allowed("https://" + (op["data"].get("start_host") or "") + "/", m.get("allowed_domains") or []))
    if not ok:
        op = ops.transition(op_id, "failed", reason="captured session failed verification", data={"token_sha": None})
        _ended(op_id)
        return ops.public(op)
    op = ops.transition(op_id, "resumed", reason="owner step done; same context captured",
                        data={"token_sha": None, "session_id": got["session_id"]}, resume_point="resumed",
                        evidence={"check": "session_captured", "ok": True, "session_id": got["session_id"],
                                  "cookies": int(m.get("cookies") or 0), "domains": m.get("allowed_domains")})
    _ended(op_id)
    return ops.public(op)


async def cancel_handoff(op_id: str, actor: str, why: str = "cancelled") -> dict:
    ops = _ops()
    op = ops.get(op_id)
    if not op or op["kind"] != "handoff":
        raise SessionError("handoff_not_found")
    if op["status"] in HANDOFF_LIVE:
        op = ops.transition(op_id, "cancelled", reason=why[:120], data={"token_sha": None})
        lid = op["data"].get("login_id")
        if lid:
            await login_cancel(lid, actor)
        _ended(op_id)
    return ops.public(op)


def expire_handoff(op_id: str) -> dict:
    ops = _ops()
    try:
        op = ops.transition(op_id, "expired", reason="link expired", data={"token_sha": None}, expect=HANDOFF_LIVE)
    except ops.OpError:
        return ops.public(ops.get(op_id))
    lid = op["data"].get("login_id")
    LOGINS.pop(lid or "", None)
    _notify(f"انتهت مهلة خطوة التسليم «{op['title'][:80]}» دون إكمالها؛ توقفت هذه الخطوة.", idem=f"handoff:{op_id}:expired")
    _ended(op_id)
    return ops.public(op)


async def sweep_handoffs() -> int:
    """Expire hand-offs past their time (closing their worker contexts) and resume ones the owner finished just
    before a restart. Returns how many changed."""
    ops = _ops()
    n = 0
    for op in ops.find("handoff", status=HANDOFF_LIVE):
        if op["status"] == "owner_done":
            await resume_handoff(op["id"])
            n += 1
        elif op["data"].get("expires", 0) <= time.time():
            expire_handoff(op["id"])
            lid = op["data"].get("login_id")
            if lid:
                try:
                    await _worker("/login/cancel", {"login_id": lid})
                except SessionError:
                    pass
            n += 1
    return n


async def close_for_run(run_id: str, actor: str = "system") -> dict:
    """The task ended (done, failed or cancelled): its open hand-offs end and its captured sessions are revoked."""
    ops = _ops()
    out = {"handoffs": 0, "sessions": 0}
    if not run_id:
        return out
    for op in ops.find("handoff", run_id=run_id):
        if op["status"] in HANDOFF_LIVE:
            await cancel_handoff(op["id"], actor, "task ended")
            out["handoffs"] += 1
        op = ops.get(op["id"])
        if op["status"] in ("resumed", "expired", "cancelled", "failed", "session_lost"):
            ops.transition(op["id"], "closed", reason="task ended")
    for m in list(_load()["sessions"].values()):
        if m.get("run_id") == run_id and m.get("handoff") and m["status"] == "active":
            await revoke(m["id"], actor)
            out["sessions"] += 1
    return out


async def wait_handoff(op_id: str, timeout_s: float) -> dict:
    ops = _ops()
    end = time.monotonic() + max(0.0, timeout_s)
    while True:
        op = ops.get(op_id)
        if op["status"] == "owner_done":
            return await resume_handoff(op_id)
        if op["status"] != "waiting_owner":
            return ops.public(op)
        if op["data"].get("expires", 0) <= time.time():
            return expire_handoff(op_id)
        if time.monotonic() >= end:
            return ops.public(op)
        await asyncio.sleep(HANDOFF_POLL_S)


def handoff_wait_s() -> float:
    try:
        return float(os.environ.get("AGOS_HANDOFF_WAIT_S", str(HANDOFF_TTL_S)))
    except ValueError:
        return float(HANDOFF_TTL_S)


async def browser_handoff(spec) -> str:
    """Agent tool: hand one browser step to the owner and wait for it (see above). The agent never receives the
    link, a cookie or any value the owner typed; only what happened and the id of the captured session."""
    from . import approvals  # noqa: PLC0415
    try:
        d = json.loads(spec) if isinstance(spec, str) and spec.strip().startswith("{") else (
            dict(spec) if isinstance(spec, dict) else {"url": str(spec or "")})
    except (ValueError, TypeError):
        return 'خطأ: المدخل يجب أن يكون {"url": "https://...", "reason": "login"}.'
    url, reason = str(d.get("url") or "").strip(), str(d.get("reason") or "login")
    try:
        r = await request_handoff(url, reason, run_id=approvals.RUN_ID.get(), purpose=str(d.get("purpose") or ""))
        op = r["op"]
        if op["status"] in HANDOFF_LIVE:
            op = await wait_handoff(op["id"], handoff_wait_s())
    except SessionError as e:
        return f"خطأ: لم تُسلَّم الخطوة للمالك: {ERR_AR.get(str(e), str(e))} لم يُنفَّذ شيء؛ أكمل دونها واذكر ذلك."
    st = op["status"]
    if st in ("resumed", "closed") and op["data"].get("session_id"):
        return (f"أكمل المالك الخطوة بنفسه (العملية {op['id']}). صار للمهمة جلسة مصرّح بها {op['data']['session_id']} "
                f"لنطاقات {', '.join(op['data'].get('allowed') or [])}، تُلغى عند انتهاء المهمة. لقراءة صفحة بها استخدم "
                "read_with_session (كل قراءة بموافقة المالك). لا تقل إنك سجّلت الدخول بنفسك.")
    if st == "waiting_owner":
        return (f"خطأ: لم يُكمل المالك الخطوة بعد (العملية {op['id']} ما زالت مفتوحة حتى تنتهي مهلتها). لم يُنفَّذ "
                "شيء بعد. إن استُؤنفت المهمة لاحقًا فاستدعِ الأداة بالمدخل نفسه لتعرف النتيجة؛ لا تفتح طلبًا آخر.")
    return f"خطأ: انتهت خطوة التسليم دون إكمال ({st}). لم يُنفَّذ شيء؛ أكمل دونها واذكر ذلك."


# ------------------------------------------------------------------ hand-off API (owner signed in + link token)
class HandoffInputIn(BaseModel):
    events: list[dict] = Field(default_factory=list, max_length=60)


class HandoffFillIn(BaseModel):
    challenge_id: str = Field(min_length=6, max_length=40)
    enter: bool = False


def _handoff_auth(request: Request, code: str | None, token: str | None) -> tuple[str, dict]:
    actor = _admin(request, code)  # the link alone is not enough: the owner must be signed in
    try:
        return actor, by_token(token or "")
    except SessionError as e:
        with _LOCK:
            d = _load()
            _audit(d, "handoff_refused", "", actor, reason=str(e))
            _save(d)
        raise


@router.post("/api/handoff/open")
@_http
async def api_handoff_open(request: Request, x_admin_code: str | None = Header(None),
                           x_handoff_token: str | None = Header(None)):
    actor, op = _handoff_auth(request, x_admin_code, x_handoff_token)
    _ops().receipt(op["id"], "handoff.opened", True, facts={"by": actor[:24]})
    p = _ops().public(op)
    return {"handoff": {k: p[k] for k in ("id", "title", "status", "created")}, "reason": op["data"]["reason"],
            "reason_ar": REASON_AR[op["data"]["reason"]], "host": op["data"].get("start_host"),
            "expires": op["data"].get("expires"), "login_id": op["data"].get("login_id")}


@router.get("/api/handoff/frame")
@_http
async def api_handoff_frame(request: Request, x_admin_code: str | None = Header(None),
                            x_handoff_token: str | None = Header(None)):
    _, op = _handoff_auth(request, x_admin_code, x_handoff_token)
    d = await login_frame(op["data"]["login_id"])
    return Response(base64.b64decode(d["jpeg_b64"]), media_type="image/jpeg", headers={"cache-control": "no-store"})


@router.post("/api/handoff/input")
@_http
async def api_handoff_input(body: HandoffInputIn, request: Request, x_admin_code: str | None = Header(None),
                            x_handoff_token: str | None = Header(None)):
    actor, op = _handoff_auth(request, x_admin_code, x_handoff_token)
    return await owner_input("handoff", op["data"]["login_id"], body.events, actor, op_id=op["id"])


@router.post("/api/handoff/fill-otp")
@_http
async def api_handoff_fill_otp(body: HandoffFillIn, request: Request, x_admin_code: str | None = Header(None),
                               x_handoff_token: str | None = Header(None)):
    """The owner asks AGOS to type the code of a challenge bound to this hand-off. The code goes from its sealed
    copy to the worker only, once, inside the owner_browser_fill builtin; it is not returned, logged or receipted."""
    actor, op = _handoff_auth(request, x_admin_code, x_handoff_token)
    r = await owner_fill({"source": "handoff_otp", "login_id": op["data"]["login_id"], "op_id": op["id"],
                          "challenge_id": body.challenge_id, "enter": bool(body.enter)}, actor)
    return {"typed": r["ok"]}


class HandoffOtpIn(BaseModel):
    senders: list[str] = Field(min_length=1, max_length=5)
    source: str = Field("gmail", pattern=r"^(gmail|imap)$")


@router.post("/api/handoff/otp")
@_http
async def api_handoff_otp(body: HandoffOtpIn, request: Request, x_admin_code: str | None = Header(None),
                          x_handoff_token: str | None = Header(None)):
    """Look for a verification code for THIS hand-off only, from the sender domains the owner names, in mail that
    arrived after he asked. Returns the challenge and its status, never the code (see /api/handoff/fill-otp)."""
    from . import mail_otp  # noqa: PLC0415
    actor, op = _handoff_auth(request, x_admin_code, x_handoff_token)
    try:
        ch = mail_otp.create_challenge(op["id"], body.senders, source=body.source, actor=actor)
        got = await mail_otp.check(ch["id"])
    except mail_otp.OtpError as e:
        raise HTTPException(409, str(e)) from e
    return {"challenge_id": got["id"], "status": got["status"], "expires": got["data"].get("expires")}


@router.post("/api/handoff/fill-password")
@_http
async def api_handoff_fill_password(request: Request, x_admin_code: str | None = Header(None),
                                    x_handoff_token: str | None = Header(None)):
    """Signup hand-offs: type the password AGOS generated for this registration (vault only) into the field the
    owner focused, inside the owner_browser_fill builtin. The value is never returned to the page, the agent or a log."""
    actor, op = _handoff_auth(request, x_admin_code, x_handoff_token)
    r = await owner_fill({"source": "registration_password", "login_id": op["data"]["login_id"], "op_id": op["id"],
                          "enter": False}, actor)
    return {"typed": r["ok"]}


@router.post("/api/handoff/done")
@_http
async def api_handoff_done(request: Request, x_admin_code: str | None = Header(None),
                           x_handoff_token: str | None = Header(None)):
    actor = _admin(request, x_admin_code)
    return {"handoff": await owner_done(x_handoff_token or "", actor)}


@router.post("/api/handoff/cancel")
@_http
async def api_handoff_cancel(request: Request, x_admin_code: str | None = Header(None),
                             x_handoff_token: str | None = Header(None)):
    actor, op = _handoff_auth(request, x_admin_code, x_handoff_token)
    return {"handoff": await cancel_handoff(op["id"], actor, "owner cancelled")}


@router.get("/api/admin/handoffs")
async def api_handoffs(request: Request, x_admin_code: str | None = Header(None)):
    _admin(request, x_admin_code)
    return {"handoffs": [_ops().public(o) for o in _ops().find("handoff")][:100]}


@router.post("/api/admin/handoffs/{op_id}/link")
@_http
async def api_handoff_relink(op_id: str, request: Request, x_admin_code: str | None = Header(None)):
    actor = _admin(request, x_admin_code)
    return {"link": reissue_link(op_id, actor)}


_HANDOFF_PAGE = """<!doctype html><html lang="ar" dir="rtl"><meta charset="utf-8"><meta name="referrer" content="no-referrer">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>AGOS — خطوة يدوية</title>
<body style="font-family:system-ui;margin:16px"><h3 id="h">خطوة تحتاجك</h3><p id="m">جارٍ التحقق...</p>
<img id="f" style="max-width:100%;border:1px solid #ccc;cursor:crosshair" alt="">
<p><input id="t" placeholder="اكتب هنا ثم أرسل" style="width:60%"> <button id="s">أرسل</button>
<p><input id="od" placeholder="نطاق مرسل الرمز، مثل example.com" style="width:40%"> <button id="og">اجلب الرمز من البريد واكتبه</button></p>
<button id="pw" hidden>اكتب كلمة المرور المولّدة</button> <button id="d">تم، أكملتُ الخطوة</button> <button id="c">إلغاء</button></p>
<script>
const tok=new URLSearchParams(location.hash.slice(1)).get('t')||'';history.replaceState(null,'',location.pathname);
const H={'x-handoff-token':tok,'content-type':'application/json'};let W=1280,Hh=800,on=true;
async function j(p,b){const r=await fetch(p,{method:'POST',headers:H,credentials:'same-origin',body:JSON.stringify(b||{})});
 if(!r.ok){document.getElementById('m').textContent=(await r.json().catch(()=>({}))).detail||('خطأ '+r.status);on=false;throw 0}return r.json()}
async function frame(){if(!on)return;const r=await fetch('/api/handoff/frame',{headers:H,credentials:'same-origin'});
 if(r.ok){document.getElementById('f').src=URL.createObjectURL(await r.blob())}setTimeout(frame,1200)}
j('/api/handoff/open').then(o=>{document.getElementById('h').textContent=o.reason_ar+' — '+o.host;
 document.getElementById('m').textContent='أكمل الخطوة بنفسك في الصورة أدناه ثم اضغط «تم».';
 if(o.reason==='signup')document.getElementById('pw').hidden=false;frame()});
document.getElementById('pw').onclick=()=>j('/api/handoff/fill-password');
document.getElementById('og').onclick=()=>j('/api/handoff/otp',{senders:[document.getElementById('od').value.trim()]}).then(o=>{
 if(o.status==='received')return j('/api/handoff/fill-otp',{challenge_id:o.challenge_id}).then(()=>{document.getElementById('m').textContent='كُتب الرمز.'});
 document.getElementById('m').textContent='لم يصل الرمز بعد؛ أعد المحاولة بعد قليل.'});
document.getElementById('f').onclick=e=>{const b=e.target.getBoundingClientRect();
 j('/api/handoff/input',{events:[{t:'click',x:Math.round((e.clientX-b.left)*W/b.width),y:Math.round((e.clientY-b.top)*Hh/b.height)}]})};
document.getElementById('s').onclick=()=>{const v=document.getElementById('t');j('/api/handoff/input',{events:[{t:'text',text:v.value}]});v.value=''};
document.getElementById('d').onclick=()=>j('/api/handoff/done').then(o=>{on=false;document.getElementById('m').textContent='الحالة: '+o.handoff.status});
document.getElementById('c').onclick=()=>j('/api/handoff/cancel').then(()=>{on=false;document.getElementById('m').textContent='أُلغيت.'});
</script></body></html>"""


@router.get("/handoff")
async def handoff_page():
    from fastapi.responses import HTMLResponse  # noqa: PLC0415
    return HTMLResponse(_HANDOFF_PAGE, headers={
        "cache-control": "no-store", "referrer-policy": "no-referrer", "x-frame-options": "DENY",
        "content-security-policy": "default-src 'self'; img-src 'self' blob:; script-src 'unsafe-inline'; "
                                   "style-src 'unsafe-inline'; frame-ancestors 'none'"})


# ------------------------------------------------------------------ the owner's input, through the gateway (F3)
# Every value typed into a live login / hand-off context is a side effect on a third-party page. It runs only as a
# registered owner-action builtin (owner_browser_input: the owner's own clicks and keys; owner_browser_fill: a saved
# value AGOS types for him), through app/admin.py run_owner_effect: the registry (tier; forbidden = nothing typed),
# tool_contract.run (schema, the policy below, limit, usage line, timeout), the builtin, a receipt that never holds a
# value (REDACTED), the receipt's verification by the gateway, and an audit line.
# The values never enter the contract: the owner's events wait in memory under a one-time nonce (stage_input, at most
# STAGE_TTL_S, taken by the builtin and dropped by the endpoint whatever happened); a filled value is read from the
# vault / the sealed code inside the builtin and deleted after the worker has it. Only the event COUNT is an input.
REDACTED = "[redacted]"
STAGE_TTL_S = 60
_STAGED: dict[str, dict] = {}
_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{0,60}$")
INPUT_TOOL, FILL_TOOL = "owner_browser_input", "owner_browser_fill"


def _code(e) -> str:
    c = str(e)
    return c if _CODE_RE.match(c) else "input_failed"


def stage_input(lid: str, events: list) -> str:
    now = time.time()
    for k in [k for k, v in _STAGED.items() if v["exp"] < now]:
        _STAGED.pop(k, None)
    nonce = secrets.token_hex(16)
    _STAGED[nonce] = {"login_id": lid, "events": list(events or []), "exp": now + STAGE_TTL_S}
    return nonce


def discard_input(nonce: str) -> None:
    _STAGED.pop(nonce, None)


def _handoff_policy(op_id, lid) -> str:
    op = _ops().get(op_id) if isinstance(op_id, str) and op_id else None
    if not op or op.get("kind") != "handoff":
        return "handoff_not_found"
    if op["status"] not in HANDOFF_LIVE:
        return "handoff_closed"
    if float(op["data"].get("expires") or 0) <= time.time():
        return "handoff_expired"
    if op["data"].get("login_id") != lid:
        return "login_mismatch"
    return ""


def _login_policy(lid) -> tuple[str, dict | None]:
    try:
        L = _live(lid)
    except SessionError:
        return "login_not_found", None
    if L.get("handoff"):  # a hand-off's context takes input only through its own link (token) route
        return "login_is_handoff", None
    return "", L


def input_policy(args: dict) -> str:
    """tool_contract.POLICIES: owner_browser_input. The staged events are this call's (same login, same count); the
    target context is live and is the one named (a plain login, or the hand-off's own login)."""
    st = _STAGED.get(str(args.get("stage") or ""))
    lid = args.get("login_id")
    if not st or st["exp"] < time.time():
        return "stage_missing"
    if st["login_id"] != lid or len(st["events"]) != args.get("events"):
        return "stage_mismatch"
    if not all(isinstance(e, dict) for e in st["events"]):
        return "bad_events"
    if args.get("target") == "handoff":
        return _handoff_policy(args.get("op_id"), lid)
    return _login_policy(lid)[0]


def fill_policy(args: dict) -> str:
    """tool_contract.POLICIES: owner_browser_fill. A saved value goes only into the context it belongs to: an
    account's value into a plain login of that account's own site; a signup password / a mail code only into the
    live hand-off of its registration / challenge."""
    from . import accounts  # noqa: PLC0415
    src, lid = args.get("source"), args.get("login_id")
    if src in ("account_identifier", "account_secret"):
        if src == "account_secret" and not isinstance(args.get("secret_n"), int):
            return "secret_required"
        try:
            a = accounts.get(str(args.get("account_id") or ""))
        except accounts.AccountError:
            return "account_not_found"
        why, L = _login_policy(lid)
        if why:
            return why
        site = (a.get("site") or "").lower()
        if not site or (site not in L["allowed"] and (domains.registrable(site) or "") not in L["allowed"]):
            return "login_site_mismatch"
        return ""
    why = _handoff_policy(args.get("op_id"), lid)
    if why:
        return why
    if src == "registration_password":
        ops = _ops()
        if not next(iter(ops.find("registration", status=("awaiting_owner",), handoff_op=args["op_id"])), None):
            return "registration_not_found"
        return ""
    if src == "handoff_otp":
        ch = _ops().get(str(args.get("challenge_id") or ""))
        if not ch or ch.get("kind") != "otp" or ch["data"].get("parent") != args["op_id"]:
            return "handoff_not_found"
        return ""
    return "bad_source"


def _receipt(tool: str, ok: bool, **facts) -> str:
    from .admin import OWNER_EFFECT_SCHEMA  # noqa: PLC0415
    return json.dumps({"schema": OWNER_EFFECT_SCHEMA, "tool": tool, "ok": ok, "value": REDACTED, **facts},
                      ensure_ascii=False, sort_keys=True)


def _fail(http: int, ns: str, code: str, msg: str = "") -> str:
    from . import tool_contract  # noqa: PLC0415
    return f"{tool_contract.ERROR_MARK}: {msg or 'لم يُكتب شيء.'} [{http}|{ns}:{code}]"


async def input_effect(spec: dict) -> str:
    """The owner_browser_input builtin (app/tools.py), reached only through the registry and the contract: relays
    the staged events of this call to the live context. Returns the receipt (no value) or an error text."""
    from . import tool_contract  # noqa: PLC0415
    if tool_contract.GATEWAY.get() != INPUT_TOOL:
        return _fail(403, "gateway", "not_admitted", "إدخال المالك يُشغَّل فقط عبر سجل الأدوات وعقدها. لم يُكتب شيء.")
    lid = str(spec.get("login_id") or "")
    st = _STAGED.pop(str(spec.get("stage") or ""), None)
    if not st or st["login_id"] != lid or st["exp"] < time.time():
        return _fail(409, "session", "stage_missing")
    events = st.pop("events")
    try:
        r = await login_input(lid, events)
    except SessionError as e:
        return _fail(400, "session", _code(e))
    finally:
        del events
    return _receipt(INPUT_TOOL, r["failed"] == 0, target=spec.get("target"), login=lid[:11],
                    op_id=spec.get("op_id") or "", events=int(spec.get("events") or 0), done=r["done"],
                    failed=r["failed"])


async def fill_effect(spec: dict) -> str:
    """The owner_browser_fill builtin (app/tools.py), reached only through the registry and the contract: reads the
    saved value here, types it, forgets it. Returns the receipt (no value) or an error text (no value)."""
    from . import accounts, mail_otp, tool_contract  # noqa: PLC0415
    if tool_contract.GATEWAY.get() != FILL_TOOL:
        return _fail(403, "gateway", "not_admitted", "الكتابة تُشغَّل فقط عبر سجل الأدوات وعقدها. لم يُكتب شيء.")
    src, lid, actor = spec.get("source"), str(spec.get("login_id") or ""), str(spec.get("actor") or "owner")
    aid, op_id = str(spec.get("account_id") or ""), str(spec.get("op_id") or "")
    value = ""
    try:
        if src == "account_identifier":
            value = accounts.get(aid)["identifier"] or ""
            if not value:
                return _fail(400, "account", "no_identifier", "لا يوجد بريد أو اسم مستخدم محفوظ لهذا الحساب.")
            accounts.log(aid, "login_typed", "البريد / اسم المستخدم", actor=actor)
        elif src == "account_secret":
            value = accounts.secret_value(aid, int(spec.get("secret_n")), "login_typed", actor)
        elif src == "registration_password":
            value = accounts.registration_password(op_id, actor)
        elif src == "handoff_otp":
            value = mail_otp.consume(str(spec.get("challenge_id") or ""), "server:browser_handoff")
        else:
            return _fail(400, "gateway", "bad_source")
    except accounts.AccountError as e:
        c = _code(e)
        http = 409 if src == "registration_password" else (404 if c in ("not_found", "secret_not_found") else 400)
        return _fail(http, "account", c)
    except mail_otp.OtpError as e:
        return _fail(409, "otp", _code(e))
    except vault.VaultError as e:
        return _fail(503, "vault", _code(e))
    events = [{"t": "text", "text": value[i:i + 500]} for i in range(0, len(value), 500)]
    if spec.get("enter"):
        events.append({"t": "key", "key": "Enter"})
    try:
        r = await login_input(lid, events)
    except SessionError as e:
        r = None
        err = _code(e)
    finally:
        del value, events
    if r is None:
        return _fail(400, "session", err)
    ok = r["failed"] == 0
    if src == "handoff_otp":
        _ops().receipt(op_id, "handoff.otp_typed", ok, facts={"challenge": spec.get("challenge_id"), "by": actor[:24]})
    elif src == "registration_password":
        _ops().receipt(op_id, "handoff.password_typed", ok, facts={"by": actor[:24]})
    return _receipt(FILL_TOOL, ok, source=src, login=lid[:11], op_id=op_id, account_id=aid, done=r["done"],
                    failed=r["failed"])


def _effect_result(res: dict) -> dict:
    """The verified receipt, or the refusal as the endpoints answered before (SessionError codes keep their status)."""
    if res.get("status") == "ok":
        return res["receipt"]
    ns, _, code = (res.get("code") or "gateway:error").partition(":")
    if ns in ("session", "policy") and code in ERR_AR or code in ("login_not_found", "handoff_not_found",
                                                                   "handoff_closed", "handoff_expired"):
        raise SessionError(code)
    if ns == "otp":
        raise HTTPException(409, code)
    if ns == "account":
        from . import accounts  # noqa: PLC0415
        raise HTTPException(int(res.get("http") or 400), accounts.ERR_AR.get(code, code))
    raise HTTPException(int(res.get("http") or 502), (res.get("error") or code)[:300])


async def owner_input(target: str, lid: str, events: list, actor: str, op_id: str | None = None) -> dict:
    from . import admin  # noqa: PLC0415
    nonce = stage_input(lid, events)
    args = {"target": target, "login_id": lid, "stage": nonce, "events": len(events or []), "actor": actor[:40]}
    if op_id:
        args["op_id"] = op_id
    try:
        res = await admin.run_owner_effect(INPUT_TOOL, args, actor, task=INPUT_TOOL, chain=op_id or lid)
    finally:
        discard_input(nonce)
    r = _effect_result(res)
    return {"done": int(r.get("done") or 0), "failed": int(r.get("failed") or 0)}


async def owner_fill(args: dict, actor: str) -> dict:
    from . import admin  # noqa: PLC0415
    args = {k: v for k, v in {**args, "actor": actor[:40]}.items() if v is not None}
    res = await admin.run_owner_effect(FILL_TOOL, args, actor, task=FILL_TOOL,
                                       chain=args.get("op_id") or args.get("login_id") or "")
    return _effect_result(res)


# ---- contract policies (tool_contract.POLICIES), registered at import (app/ports.py) ---------------------------
# Each rule is looked up by name at call time, so a monkeypatched module attribute is the rule that runs.
def _register_policies() -> None:
    from . import ports  # noqa: PLC0415
    ports.register_policy("owner_browser_input", lambda args: input_policy(args))
    ports.register_policy("owner_browser_fill", lambda args: fill_policy(args))
    ports.register_policy("owner_browser_login", lambda args: login_policy(args))


_register_policies()


# ---- approval kind (approvals.KINDS), registered at import (app/ports.py) -------------------------------------
# approvals.create / recovery never import this module; each hook is looked up by name at call time, so a
# monkeypatched module attribute is the one that runs.
def _register_approval_kind() -> None:
    from . import ports  # noqa: PLC0415
    ports.register_approval_kind("browser.session_read", validate=lambda payload: validate_request(payload))

_register_approval_kind()
