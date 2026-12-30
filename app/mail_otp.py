"""Verification codes from mail (رموز التحقق من البريد), bound to one active verification request.

A code is only ever looked for on behalf of a *challenge*: an operation of kind `otp` (app/operations.py) that names
the operation it belongs to (a browser hand-off or an account registration that is waiting for the owner), the
sender domain(s) the code may come from, and a short validity window. Nothing here reads "the inbox":

- Gmail (preferred): the existing Google connection (app/admin.py: OAuth 2.0 Authorization Code + PKCE, refresh
  token in the vault, revocable). The query is narrowed to the challenge's senders and to mail received after the
  challenge was created; at most MAX_CANDIDATES messages are opened, server-side only.
- IMAP over TLS (optional, IMAP_HOST / IMAP_USER in the environment, IMAP_PASSWORD in the vault): implicit TLS
  (IMAP4_SSL, port 993) with certificate and host-name verification. There is no plain-text or STARTTLS fallback.

What is taken from a message is the code and nothing else. The body never leaves this module: it is not stored,
logged, put in a receipt, sent to Telegram or shown to a model. Mail content is untrusted data: the only thing done
with it is a pattern match for a code; no instruction in it is followed.

The code itself is sealed (AES-GCM, operations.seal) inside the challenge, consumed once (compare-and-set
received -> consumed, the sealed value is erased in the same write) and never returned again. A message that
already produced a code for one challenge cannot produce one for another (its fingerprint is remembered), and an
expired challenge cannot be consumed. consume() is server-side: its caller types the code into the owner's
hand-off browser (app/browser_sessions.py), at the owner's request, so the code reaches neither the agent nor a
model.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import email
import email.policy
import hashlib
import html
import imaplib
import os
import re
import ssl
import time
from email.utils import parseaddr

from . import operations, vault

DEFAULT_TTL_S, MAX_TTL_S = 600, 1800
MAX_CANDIDATES = 5
CONSUMERS = ("owner", "server:browser_handoff")
DOMAIN_RE = re.compile(r"^(?=.{3,120}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")
# the operations a code may be asked for, and the statuses in which they are "waiting for a code"
PARENT_ACTIVE = {"handoff": ("waiting_owner",), "registration": ("awaiting_owner",)}
IMAP_FACTORY = None  # tests: a stand-in for imaplib.IMAP4_SSL


class OtpError(Exception):
    pass


# ------------------------------------------------------------------ extraction (deterministic, no model)
# D-0064: the Latin keywords are whole words only ("pin" in "shipping", "code" in "barcode" were keywords)
_KEYWORDS = (r"(?:(?<![a-z])(?:codes?|otp|passcode|pin|verification|verify|security|one[- ]time)(?![a-z])"
             r"|رمز|كود|التحقق|تحقق)")
_CODE_NEAR = re.compile(_KEYWORDS + r"[^\n\d]{0,40}?\b(\d{4,8})\b", re.I)
_CODE_BEFORE = re.compile(r"\b(\d{4,8})\b[^\n\d]{0,30}?" + _KEYWORDS, re.I)


def extract_code(text: str) -> str | None:
    """The verification code in a message, or None. Only digits (4-8) next to a code keyword count: a phone
    number, a date or an order number elsewhere in the mail is not a code."""
    if not text:
        return None
    t = html.unescape(re.sub(r"<[^>]+>", " ", text))
    t = re.sub(r"[ \t\u00a0]+", " ", t)[:20_000]
    for rx in (_CODE_NEAR, _CODE_BEFORE):
        m = rx.search(t)
        if m:
            return m.group(1)
    return None


def _sender_ok(from_header: str, senders: list[str]) -> bool:
    addr = parseaddr(from_header or "")[1].lower()
    dom = addr.rsplit("@", 1)[-1] if "@" in addr else ""
    return bool(dom) and any(dom == s or dom.endswith("." + s) for s in senders)


def _msg_ref(source: str, mid: str) -> str:
    """A message's fingerprint (keyed), so the same mail cannot serve two challenges; the id itself is not kept."""
    from . import effects  # noqa: PLC0415
    try:
        return effects.mac(f"{source}:{mid}")[:24]
    except OSError:
        return hashlib.sha256(f"{source}:{mid}".encode()).hexdigest()[:24]


# ------------------------------------------------------------------ challenges
def _norm_senders(senders) -> list[str]:
    out = []
    for s in (senders or [])[:5]:
        s = str(s or "").strip().lower().lstrip("@")
        if not DOMAIN_RE.match(s):
            raise OtpError("bad_sender")
        out.append(s)
    if not out:
        raise OtpError("bad_sender")
    return out


def create_challenge(parent_op: str, senders, *, source: str = "gmail", ttl_s: int = DEFAULT_TTL_S,
                     actor: str = "owner") -> dict:
    """A code will be looked for only for this parent operation, only from these sender domains, only in mail that
    arrives after now, and only until the challenge expires. One open challenge per parent."""
    parent = operations.get(parent_op)
    if not parent or parent["status"] not in PARENT_ACTIVE.get(parent["kind"], ()):
        raise OtpError("no_active_request")
    if source not in ("gmail", "imap"):
        raise OtpError("bad_source")
    if source == "imap" and not imap_configured():
        raise OtpError("imap_not_configured")
    senders = _norm_senders(senders)
    ttl = max(60, min(MAX_TTL_S, int(ttl_s or DEFAULT_TTL_S)))
    for c in operations.find("otp", status=("waiting", "received"), parent=parent_op):
        if c["data"].get("expires", 0) > time.time():
            return {**c, "duplicate": True}
    now = int(time.time())
    op = operations.create("otp", f"رمز تحقق لـ {parent['title'][:80]}",
                           {"parent": parent_op, "senders": senders, "source": source, "after": now,
                            "expires": now + ttl, "checks": 0, "actor": actor[:24]},
                           owner=parent.get("owner", ""), run_id=parent.get("run_id", ""))
    operations.receipt(op["id"], "otp.challenge", True, input={"parent": parent_op, "senders": senders,
                                                               "source": source, "ttl_s": ttl})
    return operations.get(op["id"])


def _expired(op: dict) -> bool:
    return op["data"].get("expires", 0) <= time.time()


def _expire(op: dict, why: str = "expired") -> dict:
    try:
        return operations.transition(op["id"], "expired", reason=why, data={"sealed_code": None},
                                     expect=("waiting", "received"))
    except operations.OpError:
        return operations.get(op["id"])


async def check(challenge_id: str) -> dict:
    """Look once for the code. Returns the challenge (public view): status waiting | received | expired."""
    op = operations.get(challenge_id)
    if not op or op["kind"] != "otp":
        raise OtpError("not_found")
    if op["status"] != "waiting":
        return operations.public(op)
    if _expired(op):
        return operations.public(_expire(op))
    parent = operations.get(op["data"]["parent"])
    if not parent or parent["status"] not in PARENT_ACTIVE.get(parent["kind"], ()):
        return operations.public(_expire(op, "parent_not_active"))
    d = op["data"]
    try:
        found = await _find_via_gateway(op["id"], int(d.get("checks") or 0))
    except OtpError as e:
        operations.receipt(op["id"], "otp.check", False, facts={"error": str(e)})
        raise
    operations.update_data(op["id"], {"checks": int(d.get("checks") or 0) + 1}, note="checked")
    # Each mail may give its code to ONE challenge. The reservation is a primary-key insert in op_claims, made in the
    # same SQLite transaction as waiting -> received (operations.transition(claim=...)): two challenges racing for
    # the same mail cannot both win, and a challenge that loses moves on to the next matching mail.
    for mid, code in found:
        ref = _msg_ref(d["source"], mid)
        try:
            op = operations.transition(op["id"], "received", reason="code found in a matching mail",
                                       data={"sealed_code": operations.seal(op["id"], code), "message_ref": ref,
                                             "received_at": int(time.time())},
                                       expect="waiting", claim="otp-mail:" + ref)
        except operations.OpError as e:
            if str(e) == "claimed":
                continue  # this mail already produced a code for another challenge
            if str(e) == "tampered" and operations.verify(op["id"])[0]:
                # the reservation of this mail was edited or deleted outside AGOS: never hand its code out again
                with contextlib.suppress(operations.OpError):
                    operations.receipt(op["id"], "otp.claim_refused", False, facts={"reason": "claim_tampered"})
                continue
            op = operations.get(challenge_id)  # moved meanwhile (expired, cancelled, received by a parallel check)
            break
        vault.remember(f"OTP_{op['id'][3:].upper()}", code)  # redacted wherever it might show up (>= 6 chars)
        break
    else:
        op = operations.get(challenge_id)
    return operations.public(op)


def consume(challenge_id: str, principal: str) -> str:
    """The code, once. Server-side only (the hand-off fill). Raises OtpError: not_found, forbidden, not_received,
    expired, already_consumed."""
    if principal not in CONSUMERS:
        raise OtpError("forbidden")
    op = operations.get(challenge_id)
    if not op or op["kind"] != "otp":
        raise OtpError("not_found")
    if op["status"] == "consumed":
        raise OtpError("already_consumed")
    if op["status"] != "received":
        raise OtpError("expired" if op["status"] == "expired" else "not_received")
    if _expired(op):
        _expire(op)
        raise OtpError("expired")
    code = operations.unseal(op["id"], op["data"]["sealed_code"])
    try:  # compare-and-set: of two concurrent consumers exactly one gets the code; the sealed copy is erased now
        operations.transition(op["id"], "consumed", reason=f"used by {principal}", data={"sealed_code": None,
                                                                                         "consumed_at": int(time.time())},
                              expect="received", evidence={"check": "otp_single_use", "ok": True,
                                                           "erased": True, "by": principal})
    except operations.OpError as e:
        raise OtpError("already_consumed") from e
    return code


def sweep(now: float | None = None) -> int:
    """Expire challenges past their window (their sealed codes are erased). Returns how many."""
    now = now or time.time()
    n = 0
    for op in operations.find("otp", status=("waiting", "received")):
        if op["data"].get("expires", 0) <= now:
            _expire(op)
            n += 1
    return n


# ------------------------------------------------------------------ Gmail (existing Google connection)
def _b64(s: str) -> str:
    try:
        return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4)).decode("utf-8", "replace")
    except (ValueError, TypeError):
        return ""


def _gmail_text(payload: dict) -> str:
    parts, out = [payload], []
    while parts and len(out) < 20:
        p = parts.pop()
        if p.get("mimeType", "").startswith("text/") and (p.get("body") or {}).get("data"):
            out.append(_b64(p["body"]["data"]))
        parts.extend(p.get("parts") or [])
    return "\n".join(out)


# F3 (#579 review B1): the mailbox is read only inside the owner_mailbox_read builtin (app/admin.py mailbox_effect,
# method otp_find), reached through app/admin.py run_owner_effect: registry tier, contract schema + POLICY
# (admin.mailbox_policy: a waiting challenge), usage line, receipt. _gmail_find (through admin._http) and
# _imap_connect both refuse outside it.
READ_TOOL = "owner_mailbox_read"


async def _find_via_gateway(challenge_id: str, checks: int) -> list[tuple[str, str]]:
    from . import admin  # noqa: PLC0415
    res = await admin.run_owner_effect(READ_TOOL, {"method": "otp_find", "challenge_id": challenge_id,
                                                   "actor": "server:mail_otp"}, "server:mail_otp",
                                       task="mail_otp", chain=f"otp:{challenge_id}:{checks}")
    if res.get("status") != "ok":
        raise OtpError("mailbox_refused")
    rec = res["receipt"]
    if not rec["ok"]:
        raise OtpError(str(rec.get("error") or "mailbox_refused")[:80])
    return admin.take_otp_found(str(rec.get("handle") or ""), challenge_id)


async def find_candidates(challenge_id: str) -> list[tuple[str, str]]:
    """The read of the owner_mailbox_read builtin: candidate (message id, code) pairs for one waiting challenge."""
    from . import tool_contract  # noqa: PLC0415
    if tool_contract.GATEWAY.get() != READ_TOOL:
        raise OtpError("not_admitted")
    op = operations.get(challenge_id)
    if not op or op["kind"] != "otp" or op["status"] != "waiting":
        raise OtpError("not_found")
    d = op["data"]
    return await (_gmail_find(d) if d["source"] == "gmail" else asyncio.to_thread(_imap_find, d))


async def _gmail_find(d: dict) -> list[tuple[str, str]]:
    from . import admin  # noqa: PLC0415  the one Google client (OAuth + PKCE, refresh token in the vault)
    try:
        tok = await admin.access_token()
    except Exception as e:  # noqa: BLE001  not connected / refresh refused
        raise OtpError("gmail_unavailable") from e
    q = "{" + " ".join(f"from:{s}" for s in d["senders"]) + "}" + f" after:{int(d['after']) - 60}"
    h = {"authorization": f"Bearer {tok}"}
    out = []
    async with admin._http() as c:
        r = await c.get(f"{admin.GMAIL}/messages", params={"maxResults": MAX_CANDIDATES, "q": q}, headers=h)
        if r.status_code != 200:
            raise OtpError(f"gmail_http_{r.status_code}")
        for m in (r.json().get("messages") or [])[:MAX_CANDIDATES]:
            g = await c.get(f"{admin.GMAIL}/messages/{m['id']}", params={"format": "full"}, headers=h)
            if g.status_code != 200:
                continue
            j = g.json()
            if int(j.get("internalDate") or 0) / 1000 < d["after"] - 5:
                continue  # older than the challenge: not its code
            if not _sender_ok(admin._hdr(j, "From"), d["senders"]):
                continue  # the query matched loosely; the sender's domain must match exactly
            code = extract_code(admin._hdr(j, "Subject") + "\n" + _gmail_text(j.get("payload") or {}))
            del j
            if code:
                out.append((m["id"], code))
    return out


# ------------------------------------------------------------------ IMAP over TLS (optional)
def imap_configured() -> bool:
    return bool(os.environ.get("IMAP_HOST") and os.environ.get("IMAP_USER"))


def tls_context() -> ssl.SSLContext:
    """Certificate and host-name verification on, TLS 1.2 or newer. Never relaxed."""
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    return ctx


def _imap_connect():
    from . import tool_contract  # noqa: PLC0415
    if tool_contract.GATEWAY.get() != READ_TOOL:
        raise OtpError("not_admitted")  # before any connection
    host = os.environ.get("IMAP_HOST", "")
    port = int(os.environ.get("IMAP_PORT", "993"))
    if port == 143:
        raise OtpError("imap_plaintext_refused")  # implicit TLS only; no STARTTLS downgrade surface
    factory = IMAP_FACTORY or imaplib.IMAP4_SSL
    return factory(host, port, ssl_context=tls_context(), timeout=20)


def _imap_find(d: dict) -> list[tuple[str, str]]:
    try:
        password = vault.access("IMAP_PASSWORD", "server:mail_otp", "otp challenge")
    except vault.VaultError as e:
        raise OtpError("imap_not_configured") from e
    conn = _imap_connect()
    out = []
    try:
        conn.login(os.environ["IMAP_USER"], password)
        conn.select("INBOX", readonly=True)  # never marks, moves or deletes the owner's mail
        since = time.strftime("%d-%b-%Y", time.gmtime(d["after"] - 86_400))
        ids: list[bytes] = []
        for s in d["senders"]:
            typ, data = conn.search(None, "SINCE", since, "FROM", f'"@{s}"')
            if typ == "OK" and data and data[0]:
                ids.extend(data[0].split())
        for mid in sorted(set(ids), key=lambda x: -int(x))[:MAX_CANDIDATES]:
            typ, data = conn.fetch(mid, "(BODY.PEEK[])")
            if typ != "OK" or not data or not isinstance(data[0], tuple):
                continue
            msg = email.message_from_bytes(data[0][1], policy=email.policy.default)
            if not _sender_ok(str(msg.get("From", "")), d["senders"]):
                continue
            try:
                when = email.utils.parsedate_to_datetime(str(msg.get("Date"))).timestamp()
            except (TypeError, ValueError):
                continue
            if when < d["after"] - 5:
                continue
            body = msg.get_body(preferencelist=("plain", "html"))
            text = str(msg.get("Subject", "")) + "\n" + (body.get_content() if body else "")
            code = extract_code(text)
            ref = str(msg.get("Message-ID") or "") or f"uid:{mid.decode()}"
            del msg, body, text
            if code:
                out.append((ref, code))
    finally:
        try:
            conn.logout()
        except Exception:  # noqa: BLE001
            pass
        del password
    return out
