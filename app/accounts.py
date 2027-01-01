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

import hashlib
import json
import os
import re
import secrets as _secrets
import tempfile
import threading
import time
from dataclasses import dataclass
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel, Field

from . import vault

router = APIRouter()
KEY_INFO = b"agos-accounts-v1"
_LOCK = threading.Lock()
STATES = ("new", "unverified", "verified", "expired", "consumed", "revoked", "replaced", "disabled")
LIVE = ("new", "unverified", "verified")
PRUNABLE = ("replaced", "consumed")  # final: never usable again (a replaced one cannot be revived, an OTP is one use)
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
    d = None
    for k in vault.subkeys(KEY_INFO):  # current key, then the legacy one inside the migration window
        try:
            d = json.loads(AESGCM(k).decrypt(raw[:12], raw[12:], b"agos-accounts"))
            break
        except (InvalidTag, ValueError):
            continue
    if d is None:
        raise AccountError("accounts_unreadable")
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
        if len(a["secrets"]) >= MAX_SECRETS:  # D-0062: spent entries (never usable again) make room, oldest first
            spent = [x for x in a["secrets"] if x["state"] in PRUNABLE]
            if not spent:
                raise AccountError("too_many_secrets")
            gone = spent[: len(a["secrets"]) - MAX_SECRETS + 1]
            for x in gone:
                vault.revoke(x["vault"], actor or "accounts", "spent secret pruned")  # its value is not kept either
            ids = {id(x) for x in gone}
            a["secrets"] = [x for x in a["secrets"] if id(x) not in ids]
            _act(a, "secrets_pruned", f"{len(gone)} spent: " + ", ".join(f"#{x['n']} {x['state']}" for x in gone),
                 actor=actor)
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
        v = vault.read(s["vault"], "server:accounts", purpose[:60] or "account secret")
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
PROBE_TOOL = "credential_probe_read"


def probe_policy(args: dict) -> str:
    """tool_contract.POLICIES: credential_probe_read. The account and the secret exist, and an official check exists
    for that (site, kind): the destination is VERIFIERS' fixed URL, never the caller's."""
    a = _load()["accounts"].get(args.get("account_id") or "") if ID_RE.match(args.get("account_id") or "") else None
    s = next((x for x in (a or {}).get("secrets", []) if x.get("n") == args.get("n")), None)
    if not a or not s:
        return "secret_not_found"
    return "" if (a.get("site"), s.get("kind")) in VERIFIERS else "no_official_check"


async def probe_effect(spec: dict) -> str:
    """The credential_probe_read builtin (app/tools.py): reads the secret itself, probes, returns a receipt without it."""
    from . import tool_contract  # noqa: PLC0415
    from .admin import OWNER_EFFECT_SCHEMA  # noqa: PLC0415
    if tool_contract.GATEWAY.get() != PROBE_TOOL:
        return (f"{tool_contract.ERROR_MARK}: {PROBE_TOOL} يُشغَّل فقط عبر سجل الأدوات وعقدها؛ لم يُرسل شيء. "
                "[403|gateway:not_admitted]")
    aid, n, actor = str(spec.get("account_id")), spec.get("n"), str(spec.get("actor") or "owner")[:40]
    a = get(aid)
    s = next((x for x in a["secrets"] if x["n"] == n), None)
    fn = VERIFIERS.get((a["site"], (s or {}).get("kind")))
    if not s or not fn:
        verdict, detail = None, "no_official_check"
    else:
        v = secret_value(aid, n, "secret_checked", actor)
        try:
            verdict, detail = await fn(v)
        finally:
            del v
    return json.dumps({"schema": OWNER_EFFECT_SCHEMA, "tool": PROBE_TOOL, "ok": True, "verdict": verdict,
                       "detail": detail}, ensure_ascii=False, sort_keys=True)


async def _probe(url: str, headers: dict) -> tuple[bool | None, str]:
    from . import tool_contract  # noqa: PLC0415
    if tool_contract.GATEWAY.get() != PROBE_TOOL:
        raise PermissionError("credential probe outside its gateway builtin")  # before any connection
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
    else:  # F3 (#579 review H2): the probe runs only as the credential_probe_read builtin, through the gateway
        from . import admin  # noqa: PLC0415
        res = await admin.run_owner_effect(PROBE_TOOL, {"account_id": aid, "n": int(n), "actor": actor[:40]}, actor,
                                           task=PROBE_TOOL, chain=f"probe:{aid}:{n}:{_secrets.token_hex(4)}")
        rec = res.get("receipt") if res.get("status") == "ok" else None
        if rec and rec.get("ok"):
            ok, detail = rec.get("verdict"), str(rec.get("detail") or "")[:200]
        else:
            ok, detail = None, "رفضت البوابة الفحص أو تعذّر؛ لم يُحسم"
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
        out = await bs.open_login(a["login_url"], f"{a['name']} · {a['identifier_masked']}".strip(" ·"), doms, 30, actor)
    except bs.SessionError as e:
        raise HTTPException(400, bs.ERR_AR.get(str(e), str(e))) from e
    log(aid, "login_opened", a["login_url"], actor=actor)
    return out


@router.post("/api/accounts/{aid}/login/{lid}/fill")
async def api_fill(aid: str, lid: str, body: FillIn, request: Request, x_admin_code: str | None = Header(None)):
    """Types the account's login or a saved secret into the focused field of the live login of this account's site.
    Runs only as the owner_browser_fill builtin (registry, contract, policy, receipt; browser_sessions.fill_effect):
    the value goes from the vault to the browser worker only; it is not returned, logged, receipted or put in an event."""
    from . import browser_sessions as bs
    actor = _owner(request, x_admin_code)
    _call(get, aid)
    if body.what == "identifier":
        args = {"source": "account_identifier"}
    else:
        try:
            args = {"source": "account_secret", "secret_n": int(body.what)}
        except ValueError:
            raise HTTPException(400, "حقل غير معروف.") from None
    try:
        r = await bs.owner_fill({**args, "login_id": lid, "account_id": aid, "enter": bool(body.enter)}, actor)
    except bs.SessionError as e:
        raise HTTPException(400, bs.ERR_AR.get(str(e), str(e))) from e
    return {"typed": r["ok"]}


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


# ------------------------------------------------------------------ service registration (owner-assisted)
# A new account at a service, only where the owner has recorded that the service allows it, for an identity he
# owns, and only after he approves that specific signup (AGOS Request "account.register"). Lifecycle in
# app/operations.py (kind "registration"):
#   pending --owner approves--> awaiting_owner (browser hand-off open: the owner completes the form, the terms, any
#   CAPTCHA/OTP/MFA himself) --he presses done, a session is captured--> owner_reported --a service-specific
#   verifier in ACCOUNT_VERIFIERS (code, reviewed; never owner-supplied text) reads the service's documented
#   "current authenticated user" API with that session and gets back the same identity--> active.
#   Otherwise: failed | revoked | in_doubt.
# Neither the owner's "done", nor cookies, nor a page that shows some text is evidence that the account exists. A
# service with no verifier stays owner_reported for good: AGOS does not claim the account was created.
# AGOS never fills a signup form by itself, never solves a human check, never accepts terms for the owner, never uses
# an identity or phone number the owner did not list, and never creates accounts in bulk (limits below).
SIGNUP_MAX_PER_DAY = 3  # per service, hard cap (the policy may set fewer)
SIGNUP_MAX_PER_DAY_ALL = 5
OPEN_REG = ("pending", "awaiting_owner", "in_doubt", "owner_reported")
VERIFY_MAX_ATTEMPTS = 3


@dataclass(frozen=True)
class AccountVerifier:
    """How AGOS proves an account exists at one service: the service's documented endpoint that returns the
    authenticated user for the session (the documentation link is kept with it). The answer must be a JSON object
    from exactly that URL (no redirect), and one of `identity_fields` must equal the identity used for the signup.
    `require` lists further exact field values (e.g. state == "active"). Only code adds verifiers."""
    endpoint: str
    identity_fields: tuple[str, ...]
    require: tuple[tuple[str, object], ...] = ()
    id_field: str = "id"
    docs: str = ""


ACCOUNT_VERIFIERS: dict[str, AccountVerifier] = {
    # https://docs.gitlab.com/api/rest/authentication/ ("Session cookie": the API uses the _gitlab_session cookie
    # set by signing in) and https://docs.gitlab.com/api/users/ (GET /user: the current user, with username,
    # email, state). Not exercised against gitlab.com from this repository's tests.
    "gitlab.com": AccountVerifier("https://gitlab.com/api/v4/user", ("email", "username"), (("state", "active"),),
                                  docs="https://docs.gitlab.com/api/users/"),
}
ERR_AR.update({
    "signup_not_allowed": "لا يوجد في سياسة التسجيل ما يسمح بإنشاء حساب آلي في هذه الخدمة؛ أضفها المالك أولًا.",
    "terms_not_reviewed": "لم يسجّل المالك أنه راجع شروط الخدمة وأنها تسمح بالتسجيل الآلي.",
    "identity_not_allowed": "هذا البريد/المعرّف ليس من الهويات التي أذن بها المالك لهذه الخدمة.",
    "signup_limit": "بلغ حد التسجيلات اليومي؛ لا تُنشأ حسابات بالجملة.",
    "registration_open": "يوجد طلب تسجيل مفتوح لهذه الخدمة وهذا المعرّف.",
    "bad_registration": "طلب تسجيل غير صالح.", "bad_policy": "سياسة تسجيل غير صالحة.",
    "registration_not_found": "عملية التسجيل غير موجودة.",
    "no_trusted_verifier": "لا يوجد لهذه الخدمة متحقق موثوق (واجهة رسمية تعيد هوية الحساب)؛ يبقى التسجيل «أبلغ المالك بإكماله» ولن أدّعي إنشاء الحساب.",
    "not_reported": "لم يُبلغ المالك بعد عن إكمال التسجيل.",
    "registration_in_doubt": "توقفت خطوة من التسجيل سابقًا قبل أن يُعرف أثرها؛ لم تُكرَّر. راجعها يدويًا.",
    "registration_closed": "عملية التسجيل هذه فاشلة أو ملغاة؛ لم يُنفَّذ شيء.",
})


def policy_path() -> str:
    return os.path.join(os.path.dirname(vault.path()), "signup_policy.json")


def signup_policy() -> dict:
    """{"services": {site: {"automation_allowed", "terms_url", "terms_reviewed_by", "terms_reviewed_at",
    "signup_url", "identities": [...], "max_per_day"}}}. Missing file or entry = deny."""
    try:
        with open(policy_path(), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d.get("services"), dict) else {"services": {}}
    except (OSError, ValueError):
        return {"services": {}}


def set_signup_policy(site: str, entry: dict | None, actor: str) -> dict:
    """The owner records (or removes, entry=None) what a service allows. Setting automation_allowed records that
    he reviewed the terms himself, when and where."""
    site = norm_site(site)
    d = signup_policy()
    if entry is None:
        d["services"].pop(site, None)
    else:
        ids = [str(i).strip()[:120] for i in (entry.get("identities") or []) if str(i).strip()][:10]
        url, terms = str(entry.get("signup_url") or ""), str(entry.get("terms_url") or "")
        if not re.match(r"^https://[^\s]{4,300}$", url) or not re.match(r"^https://[^\s]{4,300}$", terms) or not ids:
            raise AccountError("bad_policy")
        d["services"][site] = {"automation_allowed": entry.get("automation_allowed") is True, "terms_url": terms,
                               "signup_url": url, "identities": ids,
                               "max_per_day": max(1, min(SIGNUP_MAX_PER_DAY, int(entry.get("max_per_day") or 1))),
                               "terms_reviewed_by": actor[:40], "terms_reviewed_at": _now()}
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(policy_path()) or ".", prefix=".signup.")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(tmp, policy_path())
    out = d["services"].get(site)
    return {**out, "trusted_verifier": site in ACCOUNT_VERIFIERS} if out else {}


def signup_check(site: str, identifier: str) -> dict:
    """The policy entry if this signup may be asked for, else AccountError(<why>). Deterministic, no model."""
    from . import operations  # noqa: PLC0415
    site = norm_site(site)
    p = signup_policy()["services"].get(site)
    if not p or not p.get("automation_allowed"):
        raise AccountError("signup_not_allowed")
    if not (p.get("terms_reviewed_by") and p.get("terms_url")):
        raise AccountError("terms_not_reviewed")
    if (identifier or "").strip().lower() not in {i.lower() for i in p.get("identities") or []}:
        raise AccountError("identity_not_allowed")
    day = time.time() - 86_400
    # every signup asked for in the last 24 h counts, except ones that failed before the owner approved them
    regs = [o for o in operations.find("registration")
            if o["created"] >= day and (o["status"] != "failed" or o["data"].get("approved"))]
    if sum(1 for o in regs if o["data"].get("site") == site) >= min(SIGNUP_MAX_PER_DAY, int(p.get("max_per_day") or 1)) \
            or len(regs) >= SIGNUP_MAX_PER_DAY_ALL:
        raise AccountError("signup_limit")
    return p


def _reg(op_id: str) -> dict:
    from . import operations  # noqa: PLC0415
    op = operations.get(op_id)
    if not op or op["kind"] != "registration":
        raise AccountError("registration_not_found")
    return op


def request_registration(site: str, identifier: str, purpose: str = "", run_id: str = "",
                         actor: str = "agent") -> dict:
    """File the owner's decision for one signup. Returns {"op", "request", "duplicate"}; raises AccountError."""
    from . import approvals, operations  # noqa: PLC0415
    site, identifier = norm_site(site), (identifier or "").strip()[:120]
    for o in operations.find("registration", status=OPEN_REG, site=site):
        if o["data"].get("identifier", "").lower() == identifier.lower():
            req = approvals.get(o["data"].get("request_id") or "")
            return {"op": operations.public(o), "request": req, "duplicate": True}
    p = signup_check(site, identifier)
    op = operations.create("registration", f"تسجيل حساب في {SITE_NAMES.get(site, site)}",
                           {"site": site, "identifier": identifier, "identifier_masked": _mask_id(identifier),
                            "signup_url": p["signup_url"], "terms_url": p["terms_url"],
                            "verifier": site if site in ACCOUNT_VERIFIERS else "", "verify_attempts": 0,
                            "purpose": " ".join(str(purpose).split())[:300]},
                           owner="owner", run_id=run_id, status="pending")
    try:
        req = approvals.create("account.register", f"تسجيل حساب في {site} بالمعرّف {_mask_id(identifier)}",
                               {"op_id": op["id"]}, run_id)
    except approvals.ApprovalError:
        operations.transition(op["id"], "failed", reason="request could not be filed")
        raise
    operations.update_data(op["id"], {"request_id": req["id"]}, note="owner decision filed")
    operations.receipt(op["id"], "registration.requested", True, input={"site": site},
                       facts={"identifier": _mask_id(identifier), "request": req["id"], "by": actor[:24]})
    return {"op": operations.public(operations.get(op["id"])), "request": req, "duplicate": False}


def validate_registration(payload: dict) -> dict:
    from .approvals import ApprovalError  # noqa: PLC0415
    try:
        op = _reg(str(payload.get("op_id") or ""))
    except AccountError as e:
        raise ApprovalError("bad_registration") from e
    d = op["data"]
    return {"op_id": op["id"], "site": d["site"], "identifier": d["identifier_masked"], "signup_url": d["signup_url"],
            "terms_url": d["terms_url"], "purpose": d.get("purpose", "")}


def _gen_password() -> str:
    return _secrets.token_urlsafe(18) + "aA7!"


class RegistrationInDoubt(AccountError):
    """A step of the approved signup may have taken effect and nothing proves the outcome: the registration
    operation is in_doubt and so is the approval request (app/admin.py). Never repeated; the owner decides."""


# registration statuses -> the outcome of the approval request that executes it
_REG_DONE = ("awaiting_owner", "owner_reported", "active")  # the hand-off was opened: the request's work is done
_REG_FAILED = ("failed", "revoked")


def registration_outcome(op_id: str) -> tuple[str, dict]:
    """What an approved account.register request did, from the registration operation (sealed, app/operations.py)
    and its steps: ("done" | "failed" | "in_doubt" | "not_started", evidence). Read-only.
    - done: the hand-off is open (awaiting_owner or later); failed: the operation failed or was revoked;
    - in_doubt: the operation is in_doubt, or still pending with a step started/unknown (a stopped process);
    - not_started: still pending and no step was ever started: nothing was created."""
    from . import operations  # noqa: PLC0415
    try:
        op = operations.get(op_id)
        steps = operations.steps(op_id) if op else []
    except Exception as e:  # noqa: BLE001 - unreadable or tampered: whether it acted is not known
        return "in_doubt", {"why": f"registration unreadable: {type(e).__name__}"}
    if not op or op.get("kind") != "registration":
        return "in_doubt", {"why": "registration operation missing"}
    ev = {"op_id": op_id, "op_status": op["status"], "steps": {x["step"]: x["status"] for x in steps}}
    if op["status"] in _REG_DONE:
        return "done", ev
    if op["status"] in _REG_FAILED:
        return "failed", ev
    if op["status"] == "pending":
        open_steps = [x for x in steps if x["status"] in ("started", "unknown")]
        if open_steps:
            return "in_doubt", ev
        if any(x["status"] == "done" for x in steps):  # a step acted, the rest never ran: not provably nothing
            return "in_doubt", ev
        return "not_started", ev
    return "in_doubt", ev


def mark_registration_in_doubt(op_id: str, why: str) -> dict | None:
    """pending/awaiting_owner -> in_doubt (best effort, never raises): the operation tells the same story as the
    approval request. Returns the operation, or None if it could not be moved."""
    from . import operations  # noqa: PLC0415
    try:
        return operations.transition(op_id, "in_doubt", reason=why[:200], expect=("pending", "awaiting_owner", "in_doubt"))
    except Exception:  # noqa: BLE001 - another outcome was recorded meanwhile, or the store is unavailable
        return None


async def execute_registration(req: dict, actor: str) -> dict:
    """The owner approved one signup (claimed once by app/admin.py). Policy re-checked; the account record and a
    generated password (vault only) are created; the signup page opens as a hand-off for the owner. Each step is
    at most once (operations.step), so a restart in the middle does not create a second account or link.
    Outcomes (the approval request and the operation always agree):
    - returns: the hand-off is open (done);
    - AccountError: evidence that nothing (more) was done: the policy changed, the operation is failed/revoked, the
      hand-off was refused (its account record and password are revoked) → the request is failed;
    - RegistrationInDoubt: a step started before and its effect is unknown, or a step stopped with an unexpected
      error → the operation and the request are in_doubt, nothing is repeated.
    Only inside its gateway builtin (approvals.require_gateway): called directly it refuses and does nothing."""
    from . import approvals, browser_sessions as bs, operations  # noqa: PLC0415
    approvals.require_gateway("account.register")
    op = _reg((req.get("payload") or {}).get("op_id", ""))
    if op["status"] != "pending":  # executed before (a restored requests file, a second request): report its state
        outcome, ev = registration_outcome(op["id"])
        if outcome == "done":
            return {"op": operations.public(op), "already": True}
        if outcome == "failed":
            raise AccountError("registration_closed")
        raise RegistrationInDoubt("registration_in_doubt")
    d = op["data"]
    p = signup_policy()["services"].get(d["site"])
    if not p or not p.get("automation_allowed") or d["identifier"].lower() not in {
            i.lower() for i in p.get("identities") or []}:
        operations.transition(op["id"], "failed", reason="policy changed before approval ran")
        raise AccountError("signup_not_allowed")
    operations.update_data(op["id"], {"approved": True, "approved_by": actor[:40]}, note="owner approved")

    async def record():
        a = create(d["site"], d["identifier"], login_url=d["signup_url"], actor=actor)
        s = add_secret(a["id"], "password", _gen_password(), label="signup", source="generated", actor="agos",
                       run=op["run_id"])
        return {"account_id": a["id"], "secret_n": s["secret"]["n"]}

    async def handoff():
        try:
            r = await bs.request_handoff(d["signup_url"], "signup", run_id=op["run_id"], allowed_domains=[d["site"]],
                                         label=f"إكمال التسجيل في {d['site']}", purpose="signup",
                                         idem=f"reg:{op['id']}:handoff", actor=actor)
        except bs.SessionError as e:
            raise operations.OpStepFailed(str(e)) from e
        return {"handoff_op": r["op"]["id"]}
    try:
        acc = (await operations.step(op["id"], "record_account", record))["result"]
        operations.update_data(op["id"], acc, note="account record and generated password (vault)")
        h = (await operations.step(op["id"], "open_handoff", handoff, retry_failed=False))["result"]
        operations.transition(op["id"], "awaiting_owner", reason="hand-off open: the owner completes the signup",
                              data=h, resume_point="await_owner_signup", expect="pending")
    except operations.OpStepFailed as e:  # the hand-off said nothing was opened
        _fail(op["id"], f"handoff: {e}")
        raise AccountError(str(e)) from e
    except operations.OpError as e:  # a step stopped mid-way before (or was tampered with): not repeated
        mark_registration_in_doubt(op["id"], f"step {e}")
        raise RegistrationInDoubt("registration_in_doubt") from e
    except BaseException as e:  # an unexpected error or a cancellation (timeout) inside a step: effect unknown
        mark_registration_in_doubt(op["id"], f"step stopped: {type(e).__name__}")
        if isinstance(e, Exception):
            raise RegistrationInDoubt("registration_in_doubt") from e
        raise
    return {"op": operations.public(operations.get(op["id"])), "handoff": h["handoff_op"]}


def _revoke_secrets(op: dict, why: str) -> None:
    """The generated signup password: marked revoked in the registry and its vault value deleted (tombstone)."""
    aid = op["data"].get("account_id")
    if not aid:
        return
    with _LOCK:
        a = _load()["accounts"].get(aid)
    for s in (a or {}).get("secrets") or []:
        if s.get("label") == "signup" and s.get("source") == "generated":
            if s.get("state") in LIVE:
                set_state(aid, s["n"], "revoked", why, actor="agos")
            vault.revoke(s["vault"], "agos", why)


def _fail(op_id: str, why: str) -> dict:
    from . import operations, telegram  # noqa: PLC0415
    op = operations.transition(op_id, "failed", reason=why[:200])
    _revoke_secrets(op, "registration failed")
    telegram.notify_event(f"لم يكتمل تسجيل الحساب في {op['data'].get('site')} ({why[:80]}). لم يُنشأ شيء آخر.",
                          idem=f"reg:{op_id}:failed")
    return op


def on_handoff_end(h: dict) -> None:
    """browser_sessions.HANDOFF_HOOKS: the owner's signup step ended. A resumed hand-off with a session for the
    service only moves the registration to owner_reported: the account is not claimed until verify_registration()
    finds it at the service."""
    from . import browser_sessions as bs, operations, telegram  # noqa: PLC0415
    from .research import domains  # noqa: PLC0415
    if not h or h.get("kind") != "handoff":
        return
    for op in operations.find("registration", status=("awaiting_owner", "in_doubt"), handoff_op=h["id"]):
        sid = h["data"].get("session_id") or ""
        m = bs.describe(sid) if sid else None
        site = op["data"]["site"]
        ok = (h["status"] == "resumed" and m is not None and m.get("status") == "active"
              and domains.url_allowed(f"https://{site}/", m.get("allowed_domains") or []))
        if not ok:
            _fail(op["id"], f"hand-off ended as {h['status']}")
            continue
        operations.transition(op["id"], "owner_reported", reason="the owner reported the signup done; not verified",
                              data={"session_id": sid}, resume_point="verify")
        telegram.notify_event(f"سجّلتُ أنك أنهيت خطوة التسجيل في {site}. سأتحقق من وجود الحساب لدى الخدمة قبل اعتباره "
                              "نشطًا.", idem=f"reg:{op['id']}:reported")


def _same_url(a: str, b: str) -> bool:
    x, y = urlparse(a), urlparse(b)
    return (x.scheme, (x.hostname or "").lower(), x.port, x.path.rstrip("/")) == \
        (y.scheme, (y.hostname or "").lower(), y.port, y.path.rstrip("/"))


def _check_identity(op: dict, v: AccountVerifier, res) -> tuple[bool, str, dict]:
    """Deterministic: the service's own "current user" API, read with the registration's session, answered with a
    JSON object for this exact URL whose identity field equals the identity used for the signup. Free text on a
    page is never enough. Returns (ok, why, evidence facts: field names and hashes, never the answer itself)."""
    d = op["data"]
    raw = (getattr(res, "text", "") or "").strip()
    final = getattr(res, "url", "") or ""
    facts = {"verifier": d.get("verifier"), "endpoint": v.endpoint, "final_url": final.split("?")[0][:200],
             "read_at": getattr(res, "read_at", ""), "method": getattr(res, "method", ""),
             "body_sha256": hashlib.sha256(raw.encode()).hexdigest()[:16]}
    if not res.ok:
        return False, f"read_failed:{res.failure}", facts
    if res.needs_human:
        return False, f"needs_human:{res.needs_human}", facts
    if not _same_url(final, v.endpoint):
        return False, "redirected_off_endpoint", facts  # e.g. to a login page: the session is not signed in
    try:
        body = json.loads(raw)
    except ValueError:
        return False, "not_json", facts
    if not isinstance(body, dict):
        return False, "not_an_object", facts
    if body.get(v.id_field) in (None, "", 0, False):
        return False, "no_account_id", facts  # e.g. {"message": "401 Unauthorized"}
    for k, want in v.require:
        if body.get(k) != want:
            return False, f"field_{k}_mismatch", facts
    ident = d["identifier"].strip().casefold()
    hit = next((f for f in v.identity_fields if isinstance(body.get(f), str) and body[f].strip().casefold() == ident),
               None)
    if not hit:
        return False, "identity_mismatch", facts
    facts.update(matched_field=hit, account_id_sha256=hashlib.sha256(str(body[v.id_field]).encode()).hexdigest()[:16])
    return True, "", facts


async def verify_registration(op_id: str, actor: str = "agos") -> dict:
    """The only way to active: the service's verifier (ACCOUNT_VERIFIERS, code only) reads its identity endpoint
    with the registration's own captured session (one audited read-only render through the registry gateway:
    admin.run_registration_verify → builtin registration_verify_read → app/browser_sessions.use) and
    _check_identity must pass. No verifier for the service: it stays owner_reported (no claim), nothing is counted.
    A failed check leaves it owner_reported; after VERIFY_MAX_ATTEMPTS it fails and the secret is revoked."""
    from . import operations, telegram  # noqa: PLC0415
    op = _reg(op_id)
    if op["status"] == "active":
        return operations.public(op)
    if op["status"] != "owner_reported":
        raise AccountError("not_reported")
    d = op["data"]
    v = ACCOUNT_VERIFIERS.get(d.get("verifier") or "")
    if v is None or d.get("verifier") != d.get("site"):
        if d.get("verify_last") != "no_trusted_verifier":
            operations.update_data(op_id, {"verify_last": "no_trusted_verifier"}, note="no trusted verifier")
            operations.receipt(op_id, "registration.verify", False, input={"site": d.get("site")},
                               facts={"reason": "no_trusted_verifier"})
            telegram.notify_event(f"أبلغتَ بإكمال التسجيل في {d['site']}، لكن لا توجد لهذه الخدمة واجهة تحقق موثوقة "
                                  "في AGOS، فلن أعتبر الحساب منشأً.", idem=f"reg:{op_id}:no_verifier")
        return operations.public(operations.get(op_id))
    # The read itself is a side effect on the owner's authorized session: it runs only as the registered builtin
    # registration_verify_read (app/admin.py run_registration_verify → tool_registry.run_owner_action →
    # tool_contract.run: classification read, owner policy/tier, schema, per-run limit, usage line), never directly.
    from . import admin  # noqa: PLC0415
    g = await admin.run_registration_verify(op_id, actor)
    if g["status"] == "ok":
        rec = g["receipt"]
        ok, why, facts = bool(rec.get("ok")), str(rec.get("why") or ""), dict(rec.get("facts") or {})
    elif g["status"] in ("refused", "invalid_input", "limit"):  # the contract never ran the read: no attempt used
        operations.receipt(op_id, "registration.verify", False, input={"endpoint": v.endpoint},
                           facts={"reason": f"gateway_{g['status']}", "gateway_status": g["status"], "executed": False})
        operations.update_data(op_id, {"verify_last": f"gateway_{g['status']}"}, note="verification not run")
        return operations.public(operations.get(op_id))
    else:  # error / timeout of a read-only render: nothing outside AGOS changed, the attempt counts as failed
        ok, why, facts = False, f"gateway_{g['status']}", {"verifier": d.get("verifier"), "endpoint": v.endpoint,
                                                             "gateway_status": g["status"]}
    n = int(d.get("verify_attempts") or 0) + 1
    operations.receipt(op_id, "registration.verify", ok, input={"endpoint": v.endpoint, "attempt": n},
                       facts={**facts, **({"reason": why} if why else {})})
    if not ok:
        operations.update_data(op_id, {"verify_attempts": n, "verify_last": why}, note="verification failed")
        if n >= VERIFY_MAX_ATTEMPTS:
            return operations.public(_fail(op_id, f"account not confirmed by the service ({why})"))
        telegram.notify_event(f"لم تؤكد {d['site']} وجود الحساب بعد ({why}). أكمل التسجيل ثم أعد التحقق من الإعدادات.",
                              idem=f"reg:{op_id}:verify:{n}")
        return operations.public(operations.get(op_id))
    try:
        op = operations.transition(op_id, "active", reason="the service's identity API returned this account",
                                   data={"verify_attempts": n, "verify_last": ""}, expect="owner_reported",
                                   evidence={"check": "service_identity_api", "ok": True,
                                             "session_id": d["session_id"], **facts})
    except operations.OpError:  # another verifier got there first: its receipt stands
        return operations.public(operations.get(op_id))
    aid = d.get("account_id")
    if aid:
        log(aid, "registered", "أكدت واجهة الخدمة الرسمية هوية الحساب", actor="agos", run=op["run_id"])
    telegram.notify_event(f"اكتمل تسجيل الحساب في {d['site']} ({d['identifier_masked']}): أكدت واجهة الخدمة الرسمية "
                          "هوية الحساب.", idem=f"reg:{op_id}:active")
    return operations.public(op)


VERIFY_TOOL = "registration_verify_read"


async def registration_verify_effect(spec: dict) -> str:
    """The registration_verify_read builtin (app/tools.py): reached only from app/admin.py run_registration_verify,
    through tool_registry.run_owner_action and tool_contract.run. Called any other way (no registry admission) it
    refuses and reads nothing. One audited read-only render of the verifier endpoint with the registration's own
    captured session (browser_sessions.use, which itself refuses outside its gateway builtins), then _check_identity.
    Returns the receipt (JSON: op_id, ok, why, facts; the page body never leaves this function) or an error text
    (evidence that nothing was read)."""
    from . import browser_sessions as bs, tool_contract  # noqa: PLC0415
    if tool_contract.GATEWAY.get() != VERIFY_TOOL:
        return f"{tool_contract.ERROR_MARK}: التحقق من التسجيل يُشغَّل فقط عبر سجل الأدوات وعقدها. لم يُقرأ شيء."
    op_id, actor = str(spec.get("op_id") or ""), str(spec.get("actor") or "agos")
    try:
        op = _reg(op_id)
    except AccountError:
        return f"{tool_contract.ERROR_MARK}: لا يوجد تسجيل بهذا المعرف. لم يُقرأ شيء."
    d = op["data"]
    v = ACCOUNT_VERIFIERS.get(d.get("verifier") or "")
    if op["status"] != "owner_reported" or v is None or d.get("verifier") != d.get("site"):
        return f"{tool_contract.ERROR_MARK}: التسجيل ليس بانتظار التحقق بواجهة موثوقة. لم يُقرأ شيء."
    res = await bs.use(d.get("session_id") or "", v.endpoint, run_id=op["run_id"], actor=f"{actor[:20]}:verify")
    ok, why, facts = _check_identity(op, v, res)
    return json.dumps({"schema": "agos-registration-verify-v1", "op_id": op_id, "ok": ok, "why": why, "facts": facts},
                      ensure_ascii=False, sort_keys=True, default=str)


async def verify_pending() -> int:
    """sweep_all: verify every owner_reported registration once per sweep."""
    from . import operations  # noqa: PLC0415
    n = 0
    for op in operations.find("registration", status="owner_reported"):
        try:
            await verify_registration(op["id"])
            n += 1
        except AccountError:
            pass
    return n


async def revoke_registration(op_id: str, actor: str) -> dict:
    """Ends what AGOS holds for this registration: its generated secret and its browser session. The account at
    the service itself is not deleted (the owner does that there)."""
    from . import browser_sessions as bs, operations  # noqa: PLC0415
    op = _reg(op_id)
    if op["status"] == "revoked":
        return operations.public(op)
    h = op["data"].get("handoff_op")
    if h:
        try:
            await bs.cancel_handoff(h, actor, "registration revoked")
        except bs.SessionError:
            pass
    sid = op["data"].get("session_id")
    if sid and (bs.describe(sid) or {}).get("status") == "active":
        await bs.revoke(sid, actor)
    op = operations.get(op_id)
    if op["status"] != "revoked":
        op = operations.transition(op_id, "revoked", reason=f"revoked by {actor[:24]}")
    _revoke_secrets(op, "registration revoked")
    return operations.public(op)


def registration_password(handoff_op_id: str, actor: str) -> str:
    """For the hand-off page's «type the generated password» button: server-side only, audited."""
    from . import operations  # noqa: PLC0415
    op = next(iter(operations.find("registration", status=("awaiting_owner",), handoff_op=handoff_op_id)), None)
    if not op or not op["data"].get("account_id"):
        raise AccountError("registration_not_found")
    return secret_value(op["data"]["account_id"], int(op["data"]["secret_n"]), "signup_password_typed", actor,
                        run=op["run_id"])


async def account_register(spec) -> str:
    """Agent tool: ask the owner to approve one signup. Nothing is created before he approves."""
    from . import approvals  # noqa: PLC0415
    try:
        d = json.loads(spec) if isinstance(spec, str) else dict(spec or {})
    except (ValueError, TypeError):
        return 'خطأ: المدخل يجب أن يكون {"service": "example.com", "identifier": "owner@example.com"}.'
    try:
        r = request_registration(str(d.get("service") or ""), str(d.get("identifier") or ""),
                                 str(d.get("purpose") or ""), approvals.RUN_ID.get())
    except AccountError as e:
        return f"خطأ: رُفض طلب التسجيل: {ERR_AR.get(str(e), str(e))} لم يُنشأ شيء."
    except approvals.ApprovalError as e:
        return f"خطأ: {approvals.ERR_AR.get(str(e), str(e))}. لم يُنشأ شيء."
    rid = (r.get("request") or {}).get("id", "")
    return (f"سُجّل الطلب {rid} في «طلبات AGOS»: تسجيل حساب في {r['op']['data']['site']} يحتاج موافقة المالك، "
            "ثم يكمل المالك نموذج التسجيل والشروط وأي تحقق بنفسه في جلسة تسليم. لم يُنشأ أي حساب بعد؛ لا تقل إنه أُنشئ."
            + ("" if r["op"]["data"].get("verifier") else
               " لا توجد لهذه الخدمة واجهة تحقق موثوقة: حتى بعد إكمال المالك لن يُعدّ الحساب منشأً."))


class PolicyIn(BaseModel):
    automation_allowed: bool = False
    terms_url: str = Field(min_length=8, max_length=300)
    signup_url: str = Field(min_length=8, max_length=300)
    identities: list[str] = Field(default_factory=list, max_length=10)
    max_per_day: int = Field(1, ge=1, le=SIGNUP_MAX_PER_DAY)


@router.get("/api/accounts-signup/policy")
async def api_policy(request: Request, x_admin_code: str | None = Header(None)):
    _owner(request, x_admin_code)
    return signup_policy()


@router.put("/api/accounts-signup/policy/{site}")
async def api_policy_set(site: str, body: PolicyIn, request: Request, x_admin_code: str | None = Header(None)):
    actor = _owner(request, x_admin_code)
    return {"site": norm_site(site), "policy": _call(set_signup_policy, site, body.model_dump(), actor)}


@router.delete("/api/accounts-signup/policy/{site}")
async def api_policy_del(site: str, request: Request, x_admin_code: str | None = Header(None)):
    actor = _owner(request, x_admin_code)
    _call(set_signup_policy, site, None, actor)
    return {"ok": True}


@router.get("/api/accounts-signup/registrations")
async def api_registrations(request: Request, x_admin_code: str | None = Header(None)):
    from . import operations  # noqa: PLC0415
    _owner(request, x_admin_code)
    return {"registrations": [operations.public(o) for o in operations.find("registration")]}


@router.post("/api/accounts-signup/registrations/{op_id}/revoke")
async def api_registration_revoke(op_id: str, request: Request, x_admin_code: str | None = Header(None)):
    actor = _owner(request, x_admin_code)
    try:
        return {"registration": await revoke_registration(op_id, actor)}
    except AccountError as e:
        raise HTTPException(404, ERR_AR.get(str(e), str(e))) from e


@router.post("/api/accounts-signup/registrations/{op_id}/verify")
async def api_registration_verify(op_id: str, request: Request, x_admin_code: str | None = Header(None)):
    """Re-run the verification (after the owner finished the signup). It can never mark active by itself."""
    actor = _owner(request, x_admin_code)
    try:
        return {"registration": await verify_registration(op_id, actor)}
    except AccountError as e:
        raise HTTPException(409, ERR_AR.get(str(e), str(e))) from e


# ---- contract policies (tool_contract.POLICIES), registered at import (app/ports.py) ---------------------------
# Each rule is looked up by name at call time, so a monkeypatched module attribute is the rule that runs.
def _register_policies() -> None:
    from . import ports  # noqa: PLC0415
    ports.register_policy("credential_probe_read", lambda args: probe_policy(args))


_register_policies()


# ---- approval kind (approvals.KINDS), registered at import (app/ports.py) -------------------------------------
# approvals.create / recovery never import this module; each hook is looked up by name at call time, so a
# monkeypatched module attribute is the one that runs.
def _register_approval_kind() -> None:
    from . import ports  # noqa: PLC0415
    ports.register_approval_kind("account.register",
                                 validate=lambda payload: validate_registration(payload),
                                 outcome=lambda op_id: registration_outcome(op_id),
                                 mark_in_doubt=lambda op_id, why: mark_registration_in_doubt(op_id, why))

_register_approval_kind()
