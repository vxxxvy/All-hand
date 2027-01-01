"""AGOS WhatsApp: the official WhatsApp Cloud API (Meta Graph API) for the owner's own business number.

What it does
- Webhook (public, no admin code): GET verifies the subscription (hub.mode/hub.verify_token/hub.challenge); POST accepts
  only payloads whose X-Hub-Signature-256 is a valid HMAC-SHA256 of the raw body under the app secret (constant-time
  compare). Inbound messages and delivery statuses are stored in a file next to the vault (no DB, no migration).
- Owner inbox (admin code): list messages/statuses, see whether each contact's 24-hour customer service window is open.
- Outbound: never direct. The owner (or later an agent) files an AGOS Request of kind `whatsapp.send`; only the owner's
  approval sends it, exactly once, through `execute()`.

Cost guard (Meta per-message pricing, see docs/research/WHATSAPP_CLOUD_API.md)
- Free-form ("service", non-template) text is allowed only while the contact's 24h window is open, and only while this
  number's AGOS-counted service messages this month stay under a safety margin of Meta's 1,000/month free tier.
- Every template / business-initiated message is classified as paid (marketing, utility and authentication templates are
  all charged per delivered message as of 2026-10-01) and HARD BLOCKED unless the owner stored WHATSAPP_ALLOW_PAID=1 in
  the vault. Even then it needs approval and the request shows the estimated cost category.
- Hard daily caps (UTC day) on all sends and on paid sends. Env vars can only lower them.

Disabled until WHATSAPP_TOKEN, WHATSAPP_PHONE_NUMBER_ID, WHATSAPP_APP_SECRET and WHATSAPP_VERIFY_TOKEN are in the vault.
Secrets are read server-side only and never logged, stored in the inbox file, or returned in errors.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import tempfile
import threading
import time

import httpx
from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field

from . import approvals, vault

router = APIRouter()
REQUIRED = ("WHATSAPP_TOKEN", "WHATSAPP_PHONE_NUMBER_ID", "WHATSAPP_APP_SECRET", "WHATSAPP_VERIFY_TOKEN")
ALLOW_PAID = "WHATSAPP_ALLOW_PAID"
KIND = "whatsapp.send"
WINDOW_S = 24 * 3600
MAX_BODY = 3 * 1024 * 1024          # Meta: webhook payloads can be up to 3 MB
MAX_AGE_S = 8 * 24 * 3600            # Meta retries undelivered webhooks for up to 7 days; older = replay
MAX_FUTURE_S = 300
POST_RATE = 600                      # signed POSTs per minute; over it -> 429 and Meta retries later
HARD_DAILY_CAP, HARD_DAILY_PAID_CAP = 50, 10
SERVICE_FREE_TIER, SERVICE_MARGIN = 1000, 100   # Meta free tier per number per month; AGOS stops 100 short
TEXT_MAX = 4096
KEEP_MSG, KEEP_STATUS, KEEP_SEEN = 2000, 2000, 5000
PHONE_RE = re.compile(r"^[1-9][0-9]{6,14}$")
TEMPLATE_RE = re.compile(r"^[a-z0-9_]{1,512}$")
LANG_RE = re.compile(r"^[a-z]{2,3}(_[A-Z]{2})?$")
PAID_CATEGORIES = {"marketing": "تسويقية", "utility": "خدمية (utility)", "authentication": "مصادقة"}
_LOCK = threading.Lock()
_RATE: list[float] = []


class WhatsAppError(Exception):
    pass


class WhatsAppUnclear(WhatsAppError):
    """The request may have reached Meta and the message may have been sent: the outcome is unknown (in_doubt), never
    "failed" and never retried. Raised after the connection was made (a read timeout, a dropped answer) or on an
    answer that is not a definite refusal (5xx, 408)."""


ERR_AR = {
    "disabled": "واتساب غير مفعّل: أدخل الأسرار الأربعة في الخزنة أولًا.",
    "bad_recipient": "رقم المستلم غير صالح (أرقام فقط بالصيغة الدولية بلا +).",
    "empty_text": "نص الرسالة فارغ.", "text_too_long": "النص أطول من 4096 حرفًا.",
    "window_closed": "نافذة خدمة العملاء (24 ساعة) مغلقة لهذا الرقم: الرد الحر غير مسموح، ويلزم قالب مدفوع.",
    "paid_blocked": "رسائل القوالب/التي يبدأها النشاط مدفوعة ومحجوبة تمامًا ما لم يضبط المالك WHATSAPP_ALLOW_PAID=1.",
    "service_tier_guard": "اقترب عدد رسائل الخدمة هذا الشهر من الحد المجاني (1000)؛ ما بعده مدفوع ومحجوب.",
    "daily_cap": "بلغ حد الإرسال اليومي لواتساب.", "daily_paid_cap": "بلغ حد الرسائل المدفوعة اليومي.",
    "bad_template": "اسم القالب أو اللغة غير صالح.", "bad_category": "فئة القالب يجب أن تكون marketing أو utility أو authentication.",
    "bad_type": "نوع رسالة غير مدعوم.", "store_unreadable": "تعذّرت قراءة سجل واتساب.",
}


# ------------------------------------------------------------------ config (vault only; never logged)
def _exists(name: str) -> bool:
    try:
        return vault.exists(name)
    except vault.VaultError:
        return False


def _secret(name: str) -> str:
    try:
        return vault.read(name, "server:whatsapp", "cloud api") or ""
    except vault.VaultError:
        return ""


def missing() -> list[str]:
    return [n for n in REQUIRED if not _exists(n)]


def enabled() -> bool:
    return vault.configured() and not missing()


def allow_paid() -> bool:
    return _secret(ALLOW_PAID).strip() == "1"


def _cap(env: str, hard: int) -> int:
    try:
        v = int(os.environ.get(env, hard))
    except ValueError:
        v = hard
    return max(0, min(v, hard))  # env can only lower a hard cap


def daily_cap() -> int:
    return _cap("WHATSAPP_DAILY_CAP", HARD_DAILY_CAP)


def daily_paid_cap() -> int:
    return _cap("WHATSAPP_DAILY_PAID_CAP", HARD_DAILY_PAID_CAP)


def graph_base() -> str:
    return os.environ.get("WHATSAPP_GRAPH_BASE", "https://graph.facebook.com").rstrip("/")


def graph_version() -> str:
    v = os.environ.get("WHATSAPP_GRAPH_VERSION", "v27.0")
    return v if re.fullmatch(r"v\d{1,3}\.\d", v) else "v27.0"


# ------------------------------------------------------------------ storage (one JSON file next to the vault, mode 600)
def path() -> str:
    return os.environ.get("AGOS_WHATSAPP_PATH") or os.path.join(
        os.path.dirname(os.environ.get("AGOS_VAULT_PATH", "/data/vault/vault.json")), "whatsapp.json")


def _empty() -> dict:
    return {"version": 1, "messages": [], "statuses": [], "seen": [], "windows": {}, "daily": {}, "monthly": {},
            "sent": []}


def _load() -> dict:
    try:
        with open(path(), encoding="utf-8") as f:
            d = json.load(f)
    except FileNotFoundError:
        return _empty()
    except (OSError, ValueError) as e:
        raise WhatsAppError("store_unreadable") from e
    base = _empty()
    base.update(d if isinstance(d, dict) else {})
    return base


def _save(d: dict) -> None:
    p = path()
    os.makedirs(os.path.dirname(p) or ".", mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(p) or ".", prefix=".wa-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _day(now: float | None = None) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(now or time.time()))


def _month(now: float | None = None) -> str:
    return time.strftime("%Y-%m", time.gmtime(now or time.time()))


# ------------------------------------------------------------------ signature + webhook parsing
def signature_ok(raw: bytes, header: str | None, app_secret: str) -> bool:
    if not header or not app_secret or not header.startswith("sha256="):
        return False
    got = header[7:].strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", got):
        return False
    want = hmac.new(app_secret.encode(), raw, hashlib.sha256).hexdigest()
    return hmac.compare_digest(want, got)


def _ts(v, now: float) -> int | None:
    try:
        t = int(v)
    except (TypeError, ValueError):
        return None
    if t > now + MAX_FUTURE_S or t < now - MAX_AGE_S:
        return None
    return t


def _clip(s, n: int = TEXT_MAX) -> str:
    return str(s or "")[:n]


def _message_text(m: dict) -> str:
    t = m.get("type")
    if t == "text":
        return _clip((m.get("text") or {}).get("body"))
    if t in ("image", "video", "document"):
        return _clip((m.get(t) or {}).get("caption"))
    if t == "button":
        return _clip((m.get("button") or {}).get("text"))
    if t == "interactive":
        i = m.get("interactive") or {}
        r = i.get("button_reply") or i.get("list_reply") or {}
        return _clip(r.get("title"))
    if t == "reaction":
        return _clip((m.get("reaction") or {}).get("emoji"), 16)
    return ""


def ingest(payload: dict, phone_number_id: str, now: float | None = None) -> dict:
    """Stores messages/statuses for our number. Dedupes Meta's retries; old/future timestamps never open a window."""
    now = now or time.time()
    out = {"messages": 0, "statuses": 0, "duplicates": 0, "ignored": 0}
    if not isinstance(payload, dict) or payload.get("object") != "whatsapp_business_account":
        out["ignored"] += 1
        return out
    with _LOCK:
        d = _load()
        seen = set(d["seen"])
        for entry in payload.get("entry") or []:
            for ch in (entry or {}).get("changes") or []:
                v = (ch or {}).get("value") or {}
                if (ch or {}).get("field") != "messages":
                    out["ignored"] += 1
                    continue
                if str((v.get("metadata") or {}).get("phone_number_id", "")) != phone_number_id:
                    out["ignored"] += 1  # another number on the same app: not ours
                    continue
                names = {c.get("wa_id") or c.get("user_id"): _clip((c.get("profile") or {}).get("name"), 100)
                         for c in v.get("contacts") or [] if isinstance(c, dict)}
                for m in v.get("messages") or []:
                    if not isinstance(m, dict):
                        continue
                    key = "m:" + _clip(m.get("id"), 200)
                    if key in seen:
                        out["duplicates"] += 1
                        continue
                    sender = _clip(m.get("from"), 32)
                    uid = _clip(m.get("from_user_id"), 80)
                    ts = _ts(m.get("timestamp"), now)
                    d["messages"].append({"id": key[2:], "from": sender, "user_id": uid,
                                          "name": names.get(sender) or names.get(uid) or "",
                                          "type": _clip(m.get("type"), 32), "text": _message_text(m),
                                          "timestamp": ts, "received": int(now), "stale": ts is None})
                    seen.add(key)
                    d["seen"].append(key)
                    if ts and sender:
                        d["windows"][sender] = max(int(d["windows"].get(sender, 0)), ts)
                    out["messages"] += 1
                for s in v.get("statuses") or []:
                    if not isinstance(s, dict):
                        continue
                    key = f"s:{_clip(s.get('id'), 200)}:{_clip(s.get('status'), 16)}"
                    if key in seen:
                        out["duplicates"] += 1
                        continue
                    pr = s.get("pricing") or {}
                    errs = [{"code": e.get("code"), "title": _clip(e.get("title"), 200)}
                            for e in s.get("errors") or [] if isinstance(e, dict)]
                    d["statuses"].append({"id": key.split(":")[1], "status": _clip(s.get("status"), 16),
                                          "recipient": _clip(s.get("recipient_id"), 32),
                                          "timestamp": _ts(s.get("timestamp"), now), "received": int(now),
                                          "pricing": {"billable": pr.get("billable"),
                                                      "category": _clip(pr.get("category"), 32),
                                                      "type": _clip(pr.get("type"), 40)} if pr else None,
                                          "errors": errs[:3]})
                    seen.add(key)
                    d["seen"].append(key)
                    out["statuses"] += 1
        d["messages"] = d["messages"][-KEEP_MSG:]
        d["statuses"] = d["statuses"][-KEEP_STATUS:]
        d["seen"] = d["seen"][-KEEP_SEEN:]
        _save(d)
    return out


# ------------------------------------------------------------------ window + cost guard
def window(wa_id: str, now: float | None = None, d: dict | None = None) -> dict:
    now = now or time.time()
    d = d if d is not None else _load()
    last = int(d["windows"].get(wa_id, 0))
    left = last + WINDOW_S - now if last else 0
    return {"open": left > 0, "last_inbound": last or None, "closes_at": (last + WINDOW_S) if last else None,
            "seconds_left": max(0, int(left))}


def usage(d: dict | None = None, now: float | None = None) -> dict:
    d = d if d is not None else _load()
    day = d["daily"].get(_day(now), {})
    return {"day": _day(now), "sent_today": int(day.get("all", 0)), "paid_today": int(day.get("paid", 0)),
            "daily_cap": daily_cap(), "daily_paid_cap": daily_paid_cap(),
            "month": _month(now), "service_this_month": int(d["monthly"].get(_month(now), 0)),
            "service_free_tier": SERVICE_FREE_TIER, "service_guard_at": SERVICE_FREE_TIER - SERVICE_MARGIN}


def _phone(v) -> str:
    to = re.sub(r"[\s\-()]", "", str(v or "")).lstrip("+")
    if not PHONE_RE.match(to):
        raise WhatsAppError("bad_recipient")
    return to


def classify(payload: dict, now: float | None = None, d: dict | None = None) -> dict:
    """Normalizes a send payload and decides its cost class. Raises WhatsAppError when the guard blocks it."""
    d = d if d is not None else _load()
    to = _phone(payload.get("to"))
    typ = str(payload.get("type") or "text")
    paid_ok = allow_paid()
    u = usage(d, now)
    if typ == "text":
        text = str(payload.get("text") or "").strip()
        if not text:
            raise WhatsAppError("empty_text")
        if len(text) > TEXT_MAX:
            raise WhatsAppError("text_too_long")
        w = window(to, now, d)
        if not w["open"]:
            raise WhatsAppError("window_closed")
        over_tier = u["service_this_month"] >= u["service_guard_at"]
        if over_tier and not paid_ok:
            raise WhatsAppError("service_tier_guard")
        cost = {"category": "service", "paid": over_tier,
                "label_ar": "رد خدمة داخل نافذة 24 ساعة" + (" — قد يُحتسب (تجاوز الحد المجاني الشهري)" if over_tier
                                                             else " — ضمن الحد المجاني الشهري (1000) وفق عدّاد AGOS")}
        return {"to": to, "type": "text", "text": text, "cost": cost, "window_closes_at": w["closes_at"]}
    if typ == "template":
        name, lang = str(payload.get("template") or ""), str(payload.get("language") or "")
        if not TEMPLATE_RE.match(name) or not LANG_RE.match(lang):
            raise WhatsAppError("bad_template")
        cat = str(payload.get("category") or "marketing")
        if cat not in PAID_CATEGORIES:
            raise WhatsAppError("bad_category")
        if not paid_ok:
            raise WhatsAppError("paid_blocked")
        params = [str(p)[:1024] for p in (payload.get("params") or [])][:10]
        cost = {"category": cat, "paid": True,
                "label_ar": f"رسالة قالب مدفوعة — فئة {PAID_CATEGORIES[cat]} (تحدد Meta الفئة النهائية والسعر حسب بلد المستلم)"}
        return {"to": to, "type": "template", "template": name, "language": lang, "category": cat, "params": params,
                "cost": cost}
    raise WhatsAppError("bad_type")


def validate_request(payload: dict) -> dict:
    """Called by approvals.create for kind whatsapp.send: refuses blocked messages before they reach the queue."""
    if not enabled():
        raise WhatsAppError("disabled")
    return classify(payload)


def request_title(p: dict) -> str:
    if p["type"] == "template":
        return f"واتساب (قالب مدفوع: {p['category']}) إلى +{p['to']}: {p['template']}"
    return f"واتساب (رد خدمة) إلى +{p['to']}"


def _graph_body(p: dict) -> dict:
    if p["type"] == "text":
        return {"messaging_product": "whatsapp", "recipient_type": "individual", "to": p["to"], "type": "text",
                "text": {"preview_url": False, "body": p["text"]}}
    t: dict = {"name": p["template"], "language": {"code": p["language"]}}
    if p.get("params"):
        t["components"] = [{"type": "body", "parameters": [{"type": "text", "text": x} for x in p["params"]]}]
    return {"messaging_product": "whatsapp", "recipient_type": "individual", "to": p["to"], "type": "template",
            "template": t}


def _scrub(s: str, *secrets_: str) -> str:
    for x in secrets_:
        if x:
            s = s.replace(x, "[redacted]")
    return s


def precheck(p: dict) -> dict:
    """Re-run the guard and caps at approval time (the window may have closed since the request was filed). Returns
    the cost as of now: paid if it was paid when filed or is now (D-0063: the free tier may have run out since)."""
    if not enabled():
        raise WhatsAppError("disabled")
    d = _load()
    now = classify(p, d=d)["cost"]
    cost = dict(p.get("cost") or {})
    if now.get("paid") and not cost.get("paid"):
        cost = {**now, "filed_as": cost.get("label_ar", "")}
    u = usage(d)
    if u["sent_today"] >= u["daily_cap"]:
        raise WhatsAppError("daily_cap")
    if cost.get("paid") and u["paid_today"] >= u["daily_paid_cap"]:
        raise WhatsAppError("daily_paid_cap")
    return cost


def _reserve(paid: bool, service: bool) -> None:
    """Counts the send before it happens, under the lock, so caps hold even under concurrent approvals."""
    with _LOCK:
        d = _load()
        day = d["daily"].setdefault(_day(), {"all": 0, "paid": 0})
        if day["all"] >= daily_cap():
            raise WhatsAppError("daily_cap")
        if paid and day["paid"] >= daily_paid_cap():
            raise WhatsAppError("daily_paid_cap")
        day["all"] += 1
        if paid:
            day["paid"] += 1
        if service:
            d["monthly"][_month()] = int(d["monthly"].get(_month(), 0)) + 1
        d["daily"] = dict(sorted(d["daily"].items())[-40:])
        _save(d)


TRANSPORT = None  # tests may inject an httpx transport; the default talks to WHATSAPP_GRAPH_BASE


async def execute(req: dict) -> dict:
    """Sends the stored payload of one claimed request, once. No retries. Errors never contain the token. Only inside
    its gateway builtin (approvals.require_gateway): called directly it refuses and sends nothing."""
    approvals.require_gateway("whatsapp.send")
    p = req["payload"]
    cost = precheck(p) or dict(p.get("cost") or {})  # precheck's cost as of now (D-0063)
    token, pnid = _secret("WHATSAPP_TOKEN"), _secret("WHATSAPP_PHONE_NUMBER_ID")
    _reserve(bool(cost.get("paid")), p["type"] == "text")
    url = f"{graph_base()}/{graph_version()}/{pnid}/messages"
    try:
        async with httpx.AsyncClient(timeout=20, transport=TRANSPORT) as c:
            r = await c.post(url, json=_graph_body(p), headers={"authorization": f"Bearer {token}"})
    except (httpx.ConnectError, httpx.ConnectTimeout) as e:  # never connected: nothing was sent
        raise WhatsAppError(f"network:{type(e).__name__}") from None
    except httpx.HTTPError as e:  # connected, then no (complete) answer: the message may have been sent
        raise WhatsAppUnclear(f"network:{type(e).__name__}") from None
    if r.status_code != 200:
        try:
            err = r.json().get("error") or {}
            detail = f"Graph {r.status_code} code={err.get('code')} {str(err.get('message', ''))[:200]}"
        except ValueError:
            detail = f"Graph {r.status_code}"
        if r.status_code >= 500 or r.status_code == 408:  # not a definite refusal: it may have been sent
            raise WhatsAppUnclear(_scrub(detail, token))
        raise WhatsAppError(_scrub(detail, token))
    try:  # 200: Meta accepted the message; an unreadable body does not undo that
        mid = str(((r.json().get("messages") or [{}])[0] or {}).get("id", ""))
    except (ValueError, AttributeError, IndexError, TypeError):
        mid = ""
    with _LOCK:
        d = _load()
        d["sent"].append({"id": _clip(mid, 200), "request": req["id"], "to": p["to"], "type": p["type"],
                          "cost": cost, "at": int(time.time())})
        d["sent"] = d["sent"][-KEEP_MSG:]
        _save(d)
    return {"id": mid, "to": p["to"], "type": p["type"], "cost": cost}


def status() -> dict:
    """Public-safe summary for /health: on/off only (which secrets exist is shown to the owner, not here)."""
    return {"enabled": enabled()}


# ------------------------------------------------------------------ public webhook
@router.get("/api/whatsapp/webhook")
async def webhook_verify(request: Request):
    q = request.query_params
    want = _secret("WHATSAPP_VERIFY_TOKEN") if enabled() else ""
    got = q.get("hub.verify_token") or ""
    challenge = q.get("hub.challenge") or ""
    if not want:
        return PlainTextResponse("whatsapp_disabled", status_code=403)
    if q.get("hub.mode") != "subscribe" or not hmac.compare_digest(got.encode(), want.encode()):
        return PlainTextResponse("forbidden", status_code=403)
    if not re.fullmatch(r"[0-9A-Za-z_\-]{1,128}", challenge):  # echo only a plain token, never markup
        return PlainTextResponse("bad_challenge", status_code=400)
    return PlainTextResponse(challenge, status_code=200)


def _rate_ok(now: float) -> bool:
    while _RATE and now - _RATE[0] > 60:
        _RATE.pop(0)
    if len(_RATE) >= POST_RATE:
        return False
    _RATE.append(now)
    return True


@router.post("/api/whatsapp/webhook")
async def webhook_receive(request: Request, x_hub_signature_256: str | None = Header(None)):
    if not enabled():
        return JSONResponse({"error": "whatsapp_disabled"}, status_code=503)
    try:
        if int(request.headers.get("content-length") or 0) > MAX_BODY:
            return JSONResponse({"error": "too_large"}, status_code=413)
    except ValueError:
        return JSONResponse({"error": "bad_length"}, status_code=400)
    # adversarial audit 2026-12-29, L-5: «raw += chunk» on bytes copied the body at each chunk (quadratic in the
    # chunk count, up to MAX_BODY). One buffer, grown in place.
    buf = bytearray()
    async for chunk in request.stream():
        buf += chunk
        if len(buf) > MAX_BODY:
            return JSONResponse({"error": "too_large"}, status_code=413)
    raw = bytes(buf)
    if not signature_ok(raw, x_hub_signature_256, _secret("WHATSAPP_APP_SECRET")):
        return JSONResponse({"error": "bad_signature"}, status_code=401)
    if not _rate_ok(time.time()):
        return JSONResponse({"error": "rate_limited"}, status_code=429)
    try:
        payload = json.loads(raw)
    except ValueError:
        return JSONResponse({"error": "bad_json"}, status_code=400)
    try:
        out = ingest(payload, _secret("WHATSAPP_PHONE_NUMBER_ID"))
    except WhatsAppError:
        return JSONResponse({"error": "store_unavailable"}, status_code=503)  # non-200: Meta retries
    return {"ok": True, **out}


# ------------------------------------------------------------------ owner API
def _admin(request: Request, code: str | None) -> str:
    from .admin import require_admin
    return require_admin(request, code)


def _http_err(e: WhatsAppError) -> HTTPException:
    k = str(e)
    code = 409 if k in ("window_closed", "paid_blocked", "service_tier_guard", "daily_cap", "daily_paid_cap",
                        "disabled") else 400
    return HTTPException(code, ERR_AR.get(k, k))


@router.get("/api/admin/whatsapp")
async def wa_status(request: Request, x_admin_code: str | None = Header(None)):
    _admin(request, x_admin_code)
    base = os.environ.get("AGOS_PUBLIC_URL", "http://localhost:8000").rstrip("/")
    try:
        u = usage()
    except WhatsAppError as e:
        raise _http_err(e) from e
    return {"enabled": enabled(), "allow_paid": allow_paid(), "vault": vault.configured(),
            "missing": missing() if vault.configured() else list(REQUIRED), "required": list(REQUIRED), "webhook_url": base + "/api/whatsapp/webhook",
            "usage": u, "graph_version": graph_version()}


@router.get("/api/admin/whatsapp/inbox")
async def wa_inbox(request: Request, limit: int = 50, x_admin_code: str | None = Header(None)):
    _admin(request, x_admin_code)
    try:
        d = _load()
    except WhatsAppError as e:
        raise _http_err(e) from e
    now = time.time()
    msgs = list(reversed(d["messages"][-max(1, min(limit, 200)):]))
    for m in msgs:
        m["window"] = window(m["from"], now, d) if m.get("from") else {"open": False}
    return {"messages": msgs, "statuses": list(reversed(d["statuses"][-50:])), "sent": list(reversed(d["sent"][-50:])),
            "usage": usage(d, now), "enabled": enabled(), "allow_paid": allow_paid()}


class SendIn(BaseModel):
    to: str = Field(min_length=6, max_length=24)
    type: str = Field("text", pattern="^(text|template)$")
    text: str = Field("", max_length=TEXT_MAX)
    template: str = Field("", max_length=512)
    language: str = Field("", max_length=8)
    category: str = Field("", max_length=20)
    params: list[str] = Field(default_factory=list, max_length=10)


@router.post("/api/admin/whatsapp/request")
async def wa_request(body: SendIn, request: Request, x_admin_code: str | None = Header(None)):
    """Files an AGOS Request; nothing is sent until the owner approves it in the Requests list."""
    _admin(request, x_admin_code)
    try:
        r = approvals.create(KIND, "", body.model_dump(), source="owner")
    except WhatsAppError as e:
        raise _http_err(e) from e
    except approvals.ApprovalError as e:
        raise HTTPException(400, approvals.ERR_AR.get(str(e), str(e))) from e
    return {"request": r}


# ---- approval kind (approvals.KINDS), registered at import (app/ports.py) -------------------------------------
# approvals.create / recovery never import this module; each hook is looked up by name at call time, so a
# monkeypatched module attribute is the one that runs.
def _register_approval_kind() -> None:
    from . import ports  # noqa: PLC0415
    ports.register_approval_kind("whatsapp.send", validate=lambda payload: validate_request(payload),
                                 title=lambda payload: request_title(payload))

_register_approval_kind()
