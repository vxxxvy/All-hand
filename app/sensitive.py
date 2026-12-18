"""Sensitive-content detector (كاشف المعلومات الحساسة). Pure code, no model call: a message that carries a password,
an API key, a token or a one-time code must never become a task goal, a log line or a model prompt.

detect(text) -> None, or {"items": [{"kind", "value", "label"}], "identifier", "site", "rest"}
- "identifier": the account login (email / username) when the message names one.
- "site": the registrable domain the secret belongs to, when the message or the email says so.
- "rest": the message with every secret removed (safe to show and to use as an instruction).
"""
from __future__ import annotations

import re
from urllib.parse import urlparse

EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
URL = re.compile(r"https?://[^\s<>\"']+")

# well-known key shapes: (regex, kind, label)
KEYS = [
    (r"\bsk-(?:proj-|ant-|or-v1-)?[A-Za-z0-9_-]{20,}", "api_key", "مفتاح API"),
    (r"\bAIza[0-9A-Za-z_-]{35}\b", "api_key", "مفتاح Google API"),
    (r"\bya29\.[0-9A-Za-z_-]{20,}", "access_token", "رمز وصول Google"),
    (r"\b1//0[0-9A-Za-z_-]{30,}", "refresh_token", "رمز تجديد Google"),
    (r"\bGOCSPX-[0-9A-Za-z_-]{20,}", "client_secret", "سر عميل OAuth (Google)"),
    (r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}\b|\bgithub_pat_[A-Za-z0-9_]{40,}", "api_key", "رمز GitHub"),
    (r"\bxox[abpors]-[A-Za-z0-9-]{10,}", "api_key", "رمز Slack"),
    (r"\bAKIA[0-9A-Z]{16}\b", "api_key", "مفتاح AWS"),
    (r"\b\d{8,10}:AA[A-Za-z0-9_-]{30,}\b", "api_key", "رمز بوت Telegram"),
    (r"\bgsk_[A-Za-z0-9]{30,}\b", "api_key", "مفتاح Groq"),
    (r"\b(?:hf|pk|rk)_[A-Za-z0-9]{24,}\b", "api_key", "مفتاح API"),
    (r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}", "access_token", "رمز JWT"),
]
KEYS = [(re.compile(p), k, label) for p, k, label in KEYS]

# "password: xxx", "كلمة السر xxx", "الباسورد = xxx" ...
PW_WORDS = r"(?:password|passwd|pass|pwd|كلمة\s*(?:ال)?(?:سر|مرور)|كلمه\s*(?:ال)?(?:سر|مرور)|(?:ال)?باسورد|(?:ال)?باسوورد|(?:ال)?رقم\s*(?:ال)?سري)"
PW = re.compile(PW_WORDS + r"\s*(?:هي|هو|is)?\s*[:=：\-–]?\s*(\S{4,128})", re.I)
KEY_WORDS = r"(?:api[\s_-]?key|secret|token|access[\s_-]?key|مفتاح(?:\s*(?:ال)?api)?|(?:ال)?توكن|(?:ال)?رمز\s*(?:ال)?سري|(?:ال)?سر)"
KEYV = re.compile(KEY_WORDS + r"\s*(?:هو|is)?\s*[:=：]?\s*([A-Za-z0-9_\-\.:/+=]{16,512})", re.I)
OTP_WORDS = re.compile(r"(?:code|otp|رمز\s*(?:ال)?(?:تحقق|دخول)|كود|الرمز)\s*[:=]?\s*(\d{4,8})\b", re.I)
USER_WORDS = re.compile(r"(?:user(?:name)?|login|اسم\s*المستخدم|المستخدم|اليوزر|يوزر)\s*[:=：]?\s*(\S{3,80})", re.I)
# a long, mixed token alone on a line (likely a key someone pasted without a label)
BARE = re.compile(r"(?m)^\s*([A-Za-z0-9_\-]{32,256})\s*$")

EMAIL_SITE = {
    "gmail.com": "google.com", "googlemail.com": "google.com", "outlook.com": "microsoft.com", "hotmail.com": "microsoft.com",
    "live.com": "microsoft.com", "msn.com": "microsoft.com", "yahoo.com": "yahoo.com", "icloud.com": "apple.com",
    "me.com": "apple.com", "proton.me": "proton.me", "protonmail.com": "proton.me",
}
NAMED_SITES = [
    (r"\b(?:google|gmail|جوجل|قوقل|غوغل|جيميل)", "google.com"), (r"\b(?:github|جيت\s*هب|جيتهب)", "github.com"),
    (r"\b(?:microsoft|outlook|hotmail|مايكروسوفت|اوتلوك)", "microsoft.com"), (r"\bopenrouter", "openrouter.ai"),
    (r"\bopenai|chatgpt", "openai.com"), (r"\b(?:anthropic|claude)", "anthropic.com"), (r"\bgroq\b", "groq.com"),
    (r"\b(?:aws|amazon)", "amazon.com"), (r"\b(?:cloudflare|كلاودفلير)", "cloudflare.com"),
    (r"\b(?:telegram|تيليجرام|تلغرام|تليجرام)", "telegram.org"), (r"\b(?:apple|icloud|ابل)", "apple.com"),
    (r"\bslack", "slack.com"), (r"\b(?:supabase)", "supabase.com"), (r"\b(?:vercel)", "vercel.com"),
]
NAMED_SITES = [(re.compile(p, re.I), d) for p, d in NAMED_SITES]
KIND_SITE = {"مفتاح Google API": "google.com", "رمز وصول Google": "google.com", "رمز تجديد Google": "google.com",
             "سر عميل OAuth (Google)": "google.com", "رمز GitHub": "github.com", "رمز Slack": "slack.com",
             "مفتاح AWS": "amazon.com", "رمز بوت Telegram": "telegram.org", "مفتاح Groq": "groq.com"}


def _reg_domain(host: str) -> str:
    host = (host or "").lower().strip(".")
    parts = host.split(".")
    if len(parts) >= 3 and parts[-2] in ("co", "com", "org", "net", "gov", "edu", "ac") and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:]) if len(parts) >= 2 else host


def site_of(text: str, identifier: str = "") -> str:
    for u in URL.findall(text or ""):
        h = urlparse(u).hostname
        if h:
            return _reg_domain(h)
    for rx, d in NAMED_SITES:
        if rx.search(text or ""):
            return d
    if "@" in (identifier or ""):
        dom = identifier.rsplit("@", 1)[1].lower()
        return EMAIL_SITE.get(dom, _reg_domain(dom))
    return ""


def detect(text: str, expect_otp: bool = False) -> dict | None:
    t = text or ""
    if not t.strip():
        return None
    items: list[dict] = []
    spans: list[tuple[int, int]] = []

    def add(m: re.Match, g: int, kind: str, label: str):
        s, e = m.span(g)
        if any(a <= s < b or a < e <= b for a, b in spans):
            return
        v = m.group(g).strip().strip(".,،;")
        if v:
            items.append({"kind": kind, "value": v, "label": label})
            spans.append((s, e))

    for rx, kind, label in KEYS:
        for m in rx.finditer(t):
            add(m, 0, kind, label)
    for m in PW.finditer(t):
        sep = bool(re.search(r"[:=：\-–]|هي|هو|\bis\b", m.group(0)[: m.start(1) - m.start(0)]))
        if sep or re.search(r"[0-9!@#$%^&*_.]", m.group(1)):
            add(m, 1, "password", "كلمة مرور")
    for m in KEYV.finditer(t):
        add(m, 1, "api_key", "مفتاح / رمز")
    emails = EMAIL.findall(t)
    identifier = emails[0] if emails else ""
    if not identifier:
        mu = USER_WORDS.search(t)
        if mu and items:
            identifier = mu.group(1).strip()
    # "email\npassword" or "email password" with no label: the token right after the email is the password
    if emails and not any(i["kind"] == "password" for i in items):
        m = re.search(re.escape(emails[0]) + r"[\s,،:|/]+(\S{6,128})", t)
        if m and not EMAIL.fullmatch(m.group(1)) and not URL.match(m.group(1)) and \
                re.search(r"[0-9!@#$%^&*_\-]", m.group(1)) and not re.fullmatch(r"[\u0600-\u06FF]+", m.group(1)):
            add(m, 1, "password", "كلمة مرور")
    for m in BARE.finditer(t):
        v = m.group(1)
        if re.search(r"[A-Za-z]", v) and re.search(r"\d", v):
            add(m, 1, "api_key", "مفتاح / رمز")
    if expect_otp or items:
        for m in OTP_WORDS.finditer(t):
            add(m, 1, "otp", "رمز تحقق مؤقت")
    if expect_otp and not items:
        m = re.fullmatch(r"\s*(\d{4,8})\s*", t)
        if m:
            add(m, 1, "otp", "رمز تحقق مؤقت")
    if not items:
        return None
    rest = t
    for i in sorted(items, key=lambda x: -len(x["value"])):
        rest = rest.replace(i["value"], "•••")
    site = site_of(t, identifier)
    if not site:
        for i in items:
            if i["label"] in KIND_SITE:
                site = KIND_SITE[i["label"]]
                break
    return {"items": items, "identifier": identifier, "site": site, "rest": " ".join(rest.split())[:500]}


def mask(text: str) -> str:
    """The text with any detected secret replaced: for logs, goals and replies."""
    d = detect(text)
    return d["rest"] if d else text


SCRUBBED = "[محجوب]"


def scrub_for_model(text: str) -> tuple[str, int]:
    """The text with every credential replaced by SCRUBBED, unchanged otherwise (no truncation, no whitespace
    change), and the number of values removed. Used on every prompt before it leaves for a model provider
    (docs/security/DECISIONS.md D9: no secrets or credentials to external services, Pollinations included).

    Deterministic and conservative: only well-known key shapes (KEYS), labelled passwords (PW) and labelled
    keys / tokens (KEYV), plus one-time codes in a message that also holds a credential. The bare-token heuristic
    of detect() is NOT used here: it would also hide commit SHAs and hashes the task needs."""
    t = text or ""
    if not t.strip():
        return t, 0
    spans: list[tuple[int, int]] = []

    def add(s: int, e: int):
        if e > s and not any(a < e and s < b for a, b in spans):
            spans.append((s, e))
    for rx, _k, _l in KEYS:
        for m in rx.finditer(t):
            add(*m.span(0))
    for m in PW.finditer(t):
        sep = bool(re.search(r"[:=：\-–]|هي|هو|\bis\b", m.group(0)[: m.start(1) - m.start(0)]))
        if sep or re.search(r"[0-9!@#$%^&*_.]", m.group(1)):
            add(*m.span(1))
    for m in KEYV.finditer(t):
        add(*m.span(1))
    if spans:
        for m in OTP_WORDS.finditer(t):
            add(*m.span(1))
    out, last = [], 0
    for s, e in sorted(spans):
        out += [t[last:s], SCRUBBED]
        last = e
    out.append(t[last:])
    return "".join(out), len(spans)
