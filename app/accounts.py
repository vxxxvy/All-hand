"""AGOS Operations (عمليات AGOS): the registry of the sites and accounts AGOS works with for the owner.

One record per account (site + login). It ties together what already exists elsewhere:
- secrets: values live in the vault (app/vault.py) under generated names ACCT_<id>_<n>; the record keeps the name,
  kind, lifecycle state and history only. States: new, unverified, verified, expired, consumed, revoked, replaced,
  disabled. "Live" = new / unverified / verified; it is never shown as verified unless a real check ran.
- sessions: authorized browser sessions (app/browser_sessions.py) whose allowed domains include the account's site.
- info: notes and extracted facts, each with its source and time.
- activity: what AGOS did with the account (added, revealed, typed into a login, checked, state change ...).

Storage: one AES-256-GCM file next to the vault (accounts.bin), key derived from AGOS_BYOK_KEK with its own HKDF
info, so the registry (emails, notes) is not plain text on disk either. A secret value is never written here,
returned by a listing, or logged. Only reveal() returns one, to the signed-in owner, and it is audited.
"""
from __future__ import annotations

import base64
import json
import os
import re
import secrets as _secrets
import tempfile
import threading
import time

import httpx
from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel, Field

from . import vault

router = APIRouter()
KEY_INFO = b"agos-accounts-v1"
_LOCK = threading.Lock()
STATES = ("new", "unverified", "verified", "expired", "consumed", "revoked", "replaced", "disabled")
LIVE = ("new", "unverified", "verified")
KINDS = ("password", "api_key", "access_token", "refresh_token", "client_secret", "otp", "cookie", "other")
SITE_RE = re.compile(r"^[a-z0-9.-]{3,80}$")
ID_RE = re.compile(r"^ac_[A-Za-z0-9]{8,16}$")
MAX_ACCOUNTS, MAX_SECRETS, MAX_INFO, MAX_ACTIVITY = 300, 60, 300, 400
TRANSPORT = None  # tests: an httpx transport for the verifiers
UNSORTED = "unsorted.agos"
SITE_NAMES = {"unsorted.agos": "غير مصنّف", "google.com": "Google", "github.com": "GitHub", "microsoft.com": "Microsoft", "openrouter.ai": "OpenRouter",
              "openai.com": "OpenAI", "anthropic.com": "Anthropic", "groq.com": "Groq", "amazon.com": "AWS",
              "cloudflare.com": "Cloudflare", "telegram.org": "Telegram", "apple.com": "Apple", "slack.com": "Slack",
              "supabase.com": "Supabase", "vercel.com": "Vercel", "yahoo.com": "Yahoo", "proton.me": "Proton"}
LOGIN_URLS = {"google.com": "https://accounts.google.com/", "github.com": "https://github.com/login",
              "microsoft.com": "https://login.live.com/", "openrouter.ai": "https://openrouter.ai/",
              "openai.com": "https://platform.openai.com/login", "cloudflare.com": "https://dash.cloudflare.com/login",
              "apple.com": "https://appleid.apple.com/", "vercel.com": "https://vercel.com/login",
              "supabase.com": "https://supabase.com/dashboard/sign-in", "amazon.com": "https://console.aws.amazon.com/"}


class AccountError(Exception):
    pass


# ------------------------------------------------------------------ storage
def _path() -> str:
    return os.environ.get("AGOS_ACCOUNTS_PATH") or os.path.join(os.path.dirname(vault.path()), "accounts.bin")


def enabled() -> bool:
    return vault.configured()


def _key() -> bytes:
    return vault.subkey(KEY_INFO)


def _load() -> dict:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    try:
        with open(_path(), "rb") as f:
            raw = f.read()
    except FileNotFoundError:
        return {"version": 1, "accounts": {}}
    try:
        d = json.loads(AESGCM(_key()).decrypt(raw[:12], raw[12:], b"agos-accounts"))
    except (InvalidTag, ValueError) as e:
        raise AccountError("accounts_unreadable") from e
    d.setdefault("accounts", {})
    return d


def _save(d: dict) -> None:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    p = _path()
    os.makedirs(os.path.dirname(p), mode=0o700, exist_ok=True)
    nonce = os.urandom(12)
    blob = nonce + AESGCM(_key()).encrypt(nonce, json.dumps(d, ensure_ascii=False).encode(), b"agos-accounts")
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(p), prefix=".acct.")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(blob)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def _now() -> int:
    return int(time.time())


def _act(a: dict, action: str, detail: str = "", ok: bool = True, run: str = "", actor: str = "") -> None:
    a.setdefault("activity", []).append({"at": _now(), "action": action, "detail": detail[:300], "ok": ok,
                                         "run": run[:40], "actor": actor[:16]})
    a["activity"] = a["activity"][-MAX_ACTIVITY:]


def norm_site(site: str) -> str:
    s = (site or "").strip().lower()
    s = re.sub(r"^https?://", "", s).split("/")[0].split(":")[0]
    s = s[4:] if s.startswith("www.") else s
    if not SITE_RE.match(s) or "." not in s:
        raise AccountError("bad_site")
    return s


def _mask_id(identifier: str) -> str:
    if "@" in identifier:
        u, d = identifier.split("@", 1)
        return (u[:2] + "•••" + u[-1:] if len(u) > 3 else u[:1] + "•••") + "@" + d
    return identifier[:2] + "•••" if len(identifier) > 4 else identifier


# ------------------------------------------------------------------ public views
def _sessions_for(site: str) -> list[dict]:
    from . import browser_sessions as bs
    try:
        if not bs.enabled():
            return []
        return [s for s in bs.listing() if any(site == d or site.endswith("." + d) or d.endswith("." + site)
                                               for d in s.get("allowed_domains") or [])]
    except Exception:  # noqa: BLE001 - the registry must load even if the session store is unreadable
        return []


def _view_secret(s: dict) -> dict:
    return {k: s.get(k) for k in ("n", "kind", "label", "state", "fingerprint", "created", "updated", "last_used",
                                  "last_checked", "check_detail", "expires", "reason", "source", "history")}


def _status(a: dict, sessions: list[dict]) -> str:
    if a.get("disabled"):
        return "disabled"
    if any(s.get("status") == "active" for s in sessions):
        return "connected"
    live = [x for x in a.get("secrets", []) if x["state"] in LIVE]
    if any(x["state"] == "verified" for x in live):
        return "verified"
    return "saved" if live else "needs_secret"


def view(a: dict, full: bool = False) -> dict:
    sessions = _sessions_for(a["site"])
    secs = a.get("secrets", [])
    out = {"id": a["id"], "site": a["site"], "name": a.get("name") or SITE_NAMES.get(a["site"], a["site"]),
           "identifier": a.get("identifier", ""), "identifier_masked": _mask_id(a.get("identifier", "")),
           "login_url": a.get("login_url") or LOGIN_URLS.get(a["site"], f"https://{a['site']}/"),
           "auth": sorted({x["kind"] for x in secs} | ({"session"} if sessions else set())),
           "created": a["created"], "last_used": a.get("last_used"), "last_checked": a.get("last_checked"),
           "disabled": bool(a.get("disabled")), "status": _status(a, sessions),
           "counts": {"live": sum(1 for x in secs if x["state"] in LIVE),
                      "verified": sum(1 for x in secs if x["state"] == "verified"),
                      "spent": sum(1 for x in secs if x["state"] not in LIVE),
                      "info": len(a.get("info", [])), "sessions": len(sessions),
                      "runs": len({x["run"] for x in a.get("activity", []) if x.get("run")})}}
    if full:
        out["secrets"] = [_view_secret(x) for x in reversed(secs)]
        out["info"] = list(reversed(a.get("info", [])))
        out["activity"] = list(reversed(a.get("activity", [])))[:150]
        out["sessions"] = sessions
        out["runs"] = sorted({x["run"] for x in a.get("activity", []) if x.get("run")})
    return out


def listing() -> list[dict]:
    d = _load()
    return sorted((view(a) for a in d["accounts"].values()), key=lambda x: -(x["last_used"] or x["created"]))


def get(aid: str) -> dict:
    a = _load()["accounts"].get(aid) if ID_RE.match(aid or "") else None
    if not a:
        raise AccountError("not_found")
    return view(a, full=True)


def find(site: str = "", identifier: str = "") -> list[dict]:
    d = _load()
    out = []
    for a in d["accounts"].values():
        if site and not (a["site"] == site or a["site"].endswith("." + site) or site.endswith("." + a["site"])):
            continue
        if identifier and a.get("identifier", "").lower() != identifier.lower():
            continue
        out.append(a)
    return out


# ------------------------------------------------------------------ writes
def _account(d: dict, site: str, identifier: str, name: str = "", actor: str = "") -> dict:
    site = norm_site(site)
    identifier = (identifier or "").strip()[:120]
    for a in d["accounts"].values():
        if a["site"] == site and a.get("identifier", "").lower() == identifier.lower():
            return a
    if len(d["accounts"]) >= MAX_ACCOUNTS:
        raise AccountError("too_many")
    aid = "ac_" + _secrets.token_hex(6)
    a = {"id": aid, "site": site, "identifier": identifier, "name": (name or "").strip()[:60], "created": _now(),
         "secrets": [], "info": [], "activity": [], "seq": 0}
    d["accounts"][aid] = a
    _act(a, "created", f"أُضيف الحساب {SITE_NAMES.get(site, site)}", actor=actor)
    return a


def create(site: str, identifier: str = "", name: str = "", login_url: str = "", actor: str = "owner") -> dict:
    with _LOCK:
        d = _load()
        a = _account(d, site, identifier, name, actor)
        if login_url:
            if not re.match(r"^https://[^\s]{4,300}$", login_url):
                raise AccountError("bad_url")
            a["login_url"] = login_url
        _save(d)
        return view(a, full=True)


def add_secret(aid_or_site: str, kind: str, value: str, *, identifier: str = "", label: str = "",
               source: str = "owner", actor: str = "owner", run: str = "", expires: int | None = None) -> dict:
    """Value to the vault, metadata to the account. A live secret of the same kind and label becomes "replaced"."""
    if kind not in KINDS:
        raise AccountError("bad_kind")
    value = (value or "").strip()
    if not value or len(value) > vault.MAX_VALUE:
        raise AccountError("bad_value")
    with _LOCK:
        d = _load()
        a = d["accounts"].get(aid_or_site) if ID_RE.match(aid_or_site or "") else _account(d, aid_or_site, identifier,
                                                                                            actor=actor)
        if not a:
            raise AccountError("not_found")
        if len(a["secrets"]) >= MAX_SECRETS:
            raise AccountError("too_many_secrets")
        label = (label or "").strip()[:60]
        fp = vault.fingerprint(value)
        for old in a["secrets"]:
            if old["kind"] == kind and old.get("label", "") == label and old["state"] in LIVE:
                if old["fingerprint"] == fp:  # the same value again: nothing new to store
                    _act(old_a := a, "secret_resent", f"{label or kind}: القيمة نفسها موجودة", actor=actor)
                    _save(d)
                    return {"account": view(old_a), "secret": _view_secret(old), "duplicate": True}
                old["state"], old["reason"], old["updated"] = "replaced", "استُبدل بقيمة أحدث", _now()
                old.setdefault("history", []).append({"at": _now(), "state": "replaced"})
        a["seq"] = a.get("seq", 0) + 1
        vname = f"ACCT_{a['id'][3:].upper()}_{a['seq']}"
        vault.put(vname, value, actor or "accounts")
        s = {"n": a["seq"], "vault": vname, "kind": kind, "label": label, "state": "unverified", "fingerprint": fp,
             "created": _now(), "updated": _now(), "last_used": None, "last_checked": None, "check_detail": "",
             "expires": expires, "reason": "", "source": source[:20], "history": [{"at": _now(), "state": "unverified"}]}
        a["secrets"].append(s)
        _act(a, "secret_added", f"{label or kind} ({source})", run=run, actor=actor)
        _save(d)
        return {"account": view(a), "secret": _view_secret(s), "duplicate": False}


def _secret(a: dict, n: int) -> dict:
    for s in a["secrets"]:
        if s["n"] == n:
            return s
    raise AccountError("secret_not_found")


def set_state(aid: str, n: int, state: str, reason: str = "", actor: str = "owner") -> dict:
    if state not in STATES:
        raise AccountError("bad_state")
    with _LOCK:
        d = _load()
        a = d["accounts"].get(aid)
        if not a:
            raise AccountError("not_found")
        s = _secret(a, n)
        if s["state"] == "replaced" and state in LIVE:
            raise AccountError("replaced_is_final")
        s["state"], s["reason"], s["updated"] = state, reason[:200], _now()
        s.setdefault("history", []).append({"at": _now(), "state": state})
        _act(a, "secret_state", f"{s.get('label') or s['kind']} ← {state}", actor=actor)
        _save(d)
        return view(a, full=True)


def secret_value(aid: str, n: int, purpose: str, actor: str, run: str = "") -> str:
    """Server-side use (typing into a login, an API check, an owner reveal). Refuses spent secrets. Audited."""
    with _LOCK:
        d = _load()
        a = d["accounts"].get(aid)
        if not a:
            raise AccountError("not_found")
        if a.get("disabled"):
            raise AccountError("disabled")
        s = _secret(a, n)
        if s["state"] not in LIVE:
            raise AccountError("spent")
        if s.get("expires") and s["expires"] < _now():
            s["state"], s["reason"] = "expired", "انتهى تاريخ صلاحيته"
            _save(d)
            raise AccountError("spent")
        v = vault.get(s["vault"])
        if v is None:
            raise AccountError("vault_missing")
        s["last_used"] = a["last_used"] = _now()
        if s["kind"] == "otp":  # one use
            s["state"], s["reason"] = "consumed", "رمز لمرة واحدة استُخدم"
            s.setdefault("history", []).append({"at": _now(), "state": "consumed"})
        _act(a, purpose, s.get("label") or s["kind"], run=run, actor=actor)
        _save(d)
        return v


def add_info(aid: str, text: str, source: str = "owner", kind: str = "note", run: str = "", url: str = "",
             actor: str = "owner") -> dict:
    text = (text or "").strip()
    if not text:
        raise AccountError("bad_value")
    from . import sensitive
    if sensitive.detect(text):  # info is shown in clear: a secret here would leak
        raise AccountError("info_has_secret")
    with _LOCK:
        d = _load()
        a = d["accounts"].get(aid)
        if not a:
            raise AccountError("not_found")
        a.setdefault("info", []).append({"id": _secrets.token_hex(4), "text": text[:4000], "source": source[:20],
                                         "kind": kind[:20], "run": run[:40], "url": url[:500], "at": _now()})
        a["info"] = a["info"][-MAX_INFO:]
        _act(a, "info_added", text[:80], run=run, actor=actor)
        _save(d)
        return view(a, full=True)


def update(aid: str, *, site: str | None = None, disabled: bool | None = None, name: str | None = None, login_url: str | None = None,
           identifier: str | None = None, actor: str = "owner") -> dict:
    with _LOCK:
        d = _load()
        a = d["accounts"].get(aid)
        if not a:
            raise AccountError("not_found")
        if site is not None and site != a["site"]:
            a["site"] = norm_site(site)
            _act(a, "site_changed", a["site"], actor=actor)
        if disabled is not None:
            a["disabled"] = bool(disabled)
            _act(a, "disabled" if disabled else "enabled", actor=actor)
        if name is not None:
            a["name"] = name.strip()[:60]
        if identifier is not None:
            a["identifier"] = identifier.strip()[:120]
        if login_url is not None:
            if login_url and not re.match(r"^https://[^\s]{4,300}$", login_url):
                raise AccountError("bad_url")
            a["login_url"] = login_url
        _save(d)
        return view(a, full=True)


def log(aid: str, action: str, detail: str = "", ok: bool = True, run: str = "", actor: str = "agos") -> None:
    with _LOCK:
        d = _load()
        a = d["accounts"].get(aid)
        if a:
            a["last_used"] = _now()
            _act(a, action, detail, ok, run, actor)
            _save(d)


# ------------------------------------------------------------------ real checks (only where an official endpoint exists)
async def _probe(url: str, headers: dict) -> tuple[bool | None, str]:
    kw = {"transport": TRANSPORT} if TRANSPORT else {}
    try:
        async with httpx.AsyncClient(timeout=15, **kw) as c:
            r = await c.get(url, headers=headers)
    except httpx.HTTPError:
        return None, "تعذر الوصول إلى الخدمة؛ لم يُحسم"
    if r.status_code == 200:
        return True, "قبلته الخدمة"
    if r.status_code in (401, 403):
        return False, f"رفضته الخدمة ({r.status_code})"
    return None, f"رد غير متوقع ({r.status_code})؛ لم يُحسم"


VERIFIERS = {
    ("github.com", "api_key"): lambda v: _probe("https://api.github.com/user", {"Authorization": f"Bearer {v}",
                                                                                "User-Agent": "AGOS"}),
    ("openrouter.ai", "api_key"): lambda v: _probe("https://openrouter.ai/api/v1/key", {"Authorization": f"Bearer {v}"}),
    ("groq.com", "api_key"): lambda v: _probe("https://api.groq.com/openai/v1/models", {"Authorization": f"Bearer {v}"}),
    ("openai.com", "api_key"): lambda v: _probe("https://api.openai.com/v1/models", {"Authorization": f"Bearer {v}"}),
    ("telegram.org", "api_key"): lambda v: _probe(f"https://api.telegram.org/bot{v}/getMe", {}),
    ("google.com", "api_key"): lambda v: _probe(
        "https://generativelanguage.googleapis.com/v1beta/models?pageSize=1", {"x-goog-api-key": v}),
    ("google.com", "access_token"): lambda v: _probe("https://www.googleapis.com/oauth2/v3/tokeninfo",
                                                     {"Authorization": f"Bearer {v}"}),
}


def can_check(site: str, kind: str) -> bool:
    return (site, kind) in VERIFIERS


async def check(aid: str, n: int, actor: str = "owner") -> dict:
    a = get(aid)
    s = next((x for x in a["secrets"] if x["n"] == n), None)
    if not s:
        raise AccountError("secret_not_found")
    fn = VERIFIERS.get((a["site"], s["kind"]))
    if not fn:
        ok, detail = None, "لا توجد طريقة رسمية لفحص هذا النوع آليًا؛ يبقى «غير متحقق» حتى يُستخدم بنجاح"
    else:
        v = secret_value(aid, n, "secret_checked", actor)
        ok, detail = await fn(v)
        del v
    with _LOCK:
        d = _load()
        acc = d["accounts"][aid]
        s2 = _secret(acc, n)
        s2["last_checked"] = acc["last_checked"] = _now()
        s2["check_detail"] = detail
        if ok is True and s2["state"] in ("new", "unverified", "verified"):
            s2["state"] = "verified"
        elif ok is False and s2["state"] in LIVE:
            s2["state"], s2["reason"] = "revoked", detail
        s2.setdefault("history", []).append({"at": _now(), "state": s2["state"], "check": detail[:60]})
        _act(acc, "secret_check", f"{s2.get('label') or s2['kind']}: {detail}", ok is not False, actor=actor)
        _save(d)
        return {"ok": ok, "detail": detail, "account": view(acc, full=True)}


# ------------------------------------------------------------------ API (owner only)
ERR_AR = {"not_found": "الحساب غير موجود.", "bad_site": "اكتب نطاق الموقع مثل google.com.", "bad_kind": "نوع سر غير معروف.",
          "bad_value": "القيمة فارغة أو طويلة جدًا.", "secret_not_found": "السر غير موجود.", "bad_state": "حالة غير معروفة.",
          "replaced_is_final": "سر مستبدل لا يعود للاستخدام؛ أضف قيمة جديدة.", "spent": "هذا السر منتهٍ أو مستهلك أو ملغى.",
          "disabled": "الحساب معطّل.", "vault_missing": "القيمة غير موجودة في الخزنة.", "too_many": "بلغت الحد الأقصى للحسابات.",
          "too_many_secrets": "بلغ الحساب الحد الأقصى للأسرار.", "bad_url": "الرابط يجب أن يبدأ بـ https://",
          "info_has_secret": "النص يحوي ما يشبه كلمة مرور أو مفتاحًا؛ أضفه من «الأسرار» لا من «المعلومات».",
          "accounts_unreadable": "تعذر فتح سجل الحسابات (مفتاح الخزنة تغيّر؟)."}


def _owner(request: Request, code: str | None) -> str:
    from .admin import require_admin
    if not enabled():
        raise HTTPException(503, "الخزنة غير مفعّلة (AGOS_BYOK_KEK).")
    return require_admin(request, code)


def _call(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except AccountError as e:
        code = 404 if str(e) in ("not_found", "secret_not_found") else 400
        raise HTTPException(code, ERR_AR.get(str(e), str(e))) from e
    except vault.VaultError as e:
        raise HTTPException(503, str(e)) from e


class AccountIn(BaseModel):
    site: str = Field(min_length=3, max_length=200)
    identifier: str = Field("", max_length=120)
    name: str = Field("", max_length=60)
    login_url: str = Field("", max_length=300)


class SecretIn(BaseModel):
    kind: str = Field(max_length=20)
    value: str = Field(min_length=1, max_length=vault.MAX_VALUE)
    label: str = Field("", max_length=60)
    expires: int | None = None


class StateIn(BaseModel):
    state: str = Field(max_length=20)
    reason: str = Field("", max_length=200)


class InfoIn(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    url: str = Field("", max_length=500)


class PatchIn(BaseModel):
    site: str | None = Field(None, max_length=200)
    disabled: bool | None = None
    name: str | None = Field(None, max_length=60)
    login_url: str | None = Field(None, max_length=300)
    identifier: str | None = Field(None, max_length=120)


class FillIn(BaseModel):
    what: str = Field(max_length=20)  # "identifier" or a secret number as text
    enter: bool = False


@router.get("/api/accounts")
async def api_list(request: Request, x_admin_code: str | None = Header(None)):
    _owner(request, x_admin_code)
    return {"accounts": _call(listing), "states": STATES, "kinds": KINDS}


@router.post("/api/accounts")
async def api_create(body: AccountIn, request: Request, x_admin_code: str | None = Header(None)):
    actor = _owner(request, x_admin_code)
    return _call(create, body.site, body.identifier, body.name, body.login_url, actor)


@router.get("/api/accounts/{aid}")
async def api_get(aid: str, request: Request, x_admin_code: str | None = Header(None)):
    _owner(request, x_admin_code)
    out = _call(get, aid)
    for s in out["secrets"]:
        s["checkable"] = can_check(out["site"], s["kind"])
    return out


@router.patch("/api/accounts/{aid}")
async def api_patch(aid: str, body: PatchIn, request: Request, x_admin_code: str | None = Header(None)):
    actor = _owner(request, x_admin_code)
    return _call(update, aid, site=body.site, disabled=body.disabled, name=body.name, login_url=body.login_url,
                 identifier=body.identifier, actor=actor)


@router.post("/api/accounts/{aid}/secrets")
async def api_add_secret(aid: str, body: SecretIn, request: Request, x_admin_code: str | None = Header(None)):
    actor = _owner(request, x_admin_code)
    return _call(add_secret, aid, body.kind, body.value, label=body.label, source="web", actor=actor,
                 expires=body.expires)


@router.post("/api/accounts/{aid}/secrets/{n}/state")
async def api_state(aid: str, n: int, body: StateIn, request: Request, x_admin_code: str | None = Header(None)):
    actor = _owner(request, x_admin_code)
    return _call(set_state, aid, n, body.state, body.reason, actor)


@router.post("/api/accounts/{aid}/secrets/{n}/check")
async def api_check(aid: str, n: int, request: Request, x_admin_code: str | None = Header(None)):
    actor = _owner(request, x_admin_code)
    try:
        return await check(aid, n, actor)
    except AccountError as e:
        raise HTTPException(400, ERR_AR.get(str(e), str(e))) from e


@router.post("/api/accounts/{aid}/secrets/{n}/reveal")
async def api_reveal(aid: str, n: int, request: Request):
    """The value, to the owner signed in with Telegram only (not the CLI code), audited on the account."""
    from . import auth
    if not (auth.enabled() and auth.session_ok(request)):
        raise HTTPException(401, "إظهار القيمة متاح للمالك بعد تسجيل الدخول فقط.")
    v = _call(secret_value, aid, n, "secret_revealed", "owner")
    return {"value": v}


@router.post("/api/accounts/{aid}/info")
async def api_info(aid: str, body: InfoIn, request: Request, x_admin_code: str | None = Header(None)):
    actor = _owner(request, x_admin_code)
    return _call(add_info, aid, body.text, "owner", "note", url=body.url, actor=actor)


@router.post("/api/accounts/{aid}/login")
async def api_login(aid: str, request: Request, x_admin_code: str | None = Header(None)):
    """Opens the live browser on the account's login page (the owner watches and finishes any check himself)."""
    from . import browser_sessions as bs
    actor = _owner(request, x_admin_code)
    a = _call(get, aid)
    if a["disabled"]:
        raise HTTPException(400, ERR_AR["disabled"])
    if a["site"] == UNSORTED:
        raise HTTPException(400, "حدد موقع هذا الحساب أولًا.")
    doms = [a["site"]]
    try:
        out = await bs.start_login(a["login_url"], f"{a['name']} · {a['identifier_masked']}".strip(" ·"), doms, 30, actor)
    except bs.SessionError as e:
        raise HTTPException(400, bs.ERR_AR.get(str(e), str(e))) from e
    log(aid, "login_opened", a["login_url"], actor=actor)
    return out


@router.post("/api/accounts/{aid}/login/{lid}/fill")
async def api_fill(aid: str, lid: str, body: FillIn, request: Request, x_admin_code: str | None = Header(None)):
    """Types the account's login or a saved secret into the focused field of the live login. The value goes from
    the vault to the browser worker only; it is not returned, logged or put in an event."""
    from . import browser_sessions as bs
    actor = _owner(request, x_admin_code)
    if body.what == "identifier":
        a = _call(get, aid)
        value = a["identifier"]
        if not value:
            raise HTTPException(400, "لا يوجد بريد أو اسم مستخدم محفوظ لهذا الحساب.")
        log(aid, "login_typed", "البريد / اسم المستخدم", actor=actor)
    else:
        try:
            n = int(body.what)
        except ValueError:
            raise HTTPException(400, "حقل غير معروف.") from None
        value = _call(secret_value, aid, n, "login_typed", actor)
    events = [{"t": "text", "text": value[i:i + 500]} for i in range(0, len(value), 500)]
    if body.enter:
        events.append({"t": "key", "key": "Enter"})
    try:
        r = await bs.login_input(lid, events)
    except bs.SessionError as e:
        raise HTTPException(400, bs.ERR_AR.get(str(e), str(e))) from e
    finally:
        del value, events
    return {"typed": r["failed"] == 0}


@router.post("/api/accounts/{aid}/login/{lid}/save")
async def api_login_save(aid: str, lid: str, request: Request, x_admin_code: str | None = Header(None)):
    from . import browser_sessions as bs
    actor = _owner(request, x_admin_code)
    _call(get, aid)
    try:
        s = await bs.login_save(lid, actor)
    except bs.SessionError as e:
        log(aid, "login_saved", bs.ERR_AR.get(str(e), str(e)), ok=False, actor=actor)
        raise HTTPException(400, bs.ERR_AR.get(str(e), str(e))) from e
    log(aid, "login_saved", f"جلسة {s['id'][:10]} · {s['cookies']} كوكي", actor=actor)
    # a password that just logged in successfully is proven to work
    with _LOCK:
        d = _load()
        acc = d["accounts"][aid]
        for x in acc["secrets"]:
            if x["kind"] == "password" and x["state"] in ("new", "unverified") and x.get("last_used") and \
                    _now() - x["last_used"] < 1800:
                x["state"], x["last_checked"], x["check_detail"] = "verified", _now(), "نجح تسجيل الدخول به"
                x.setdefault("history", []).append({"at": _now(), "state": "verified"})
        _save(d)
    return {"session": s, "account": get(aid)}
