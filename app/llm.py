"""Model access: any OpenAI-compatible chat endpoint.

Three ways to get a model, chosen per request:
  - "byok":     the user's own key (OpenRouter by default, or any OpenAI-compatible base URL).
  - "platform": the server's OPENROUTER_API_KEY, only with the owner's access code (APP_ACCESS_CODE).
  - "free":     public keyless endpoint (Pollinations), rate limited, for trying the system.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import contextvars
import json
import os
import re
import time
from dataclasses import dataclass, field

import httpx

OPENROUTER_BASE = "https://openrouter.ai/api/v1"
# F3 (#579 review D6): every host a model call may reach. Fixed here (a reviewed code change) plus the owner's own
# server-side list MODEL_EGRESS_HOSTS (environment, never a request field or an agent): a BYOK base_url, FREE_LLM_BASE
# or a provider constant outside these is refused before any connection, and only https is accepted.
MODEL_HOSTS = frozenset({"openrouter.ai", "gen.pollinations.ai", "text.pollinations.ai", "generativelanguage.googleapis.com", "api.groq.com"})
# gen.pollinations.ai requires an sk_ key for every generation since late Nov 2026 (HTTP 401 without one); the keyless,
# per-IP-limited lane is the classic text.pollinations.ai/openai (one reply / 45 s, 100 a day, "openai-fast"), so that
# is the default. A server that holds a Pollinations key can point FREE_LLM_BASE back at gen.pollinations.ai/v1.
FREE_BASE = os.environ.get("FREE_LLM_BASE", "https://text.pollinations.ai/openai")
FREE_MODEL = os.environ.get("FREE_LLM_MODEL", "openai-fast")
MAX_OUTPUT_TOKENS = int(os.environ.get("LLM_MAX_OUTPUT_TOKENS", "12000"))  # ceiling when a reply runs out of tokens


# Every provider failure is one of these kinds. Only some of them end a step; none of them may destroy a run's work.
ERROR_KINDS = ("quota_exhausted", "rate_limited", "provider_unavailable", "timeout", "authentication_error",
               "invalid_response", "unknown_provider_error")
# Kinds that stop the whole run (paused, resumable) instead of failing one step: retrying them now cannot help.
PAUSING = {"quota_exhausted", "rate_limited", "provider_unavailable", "timeout", "authentication_error"}


class LLMError(RuntimeError):
    def __init__(self, message: str = "", kind: str = "unknown_provider_error", status: int | None = None,
                 resume_after: float | None = None):
        super().__init__(message)
        self.kind, self.status, self.resume_after = kind, status, resume_after


class ModelPaused(LLMError):
    """The model cannot answer now (daily quota spent, provider down, key refused...). The run must stop where
    it is, keep everything it has, and wait to be resumed; it is neither done nor failed."""


_DAILY = re.compile(r"a day|per[ -]day|daily|resets? at|/day|quota|insufficient credits|credit balance|out of credits", re.I)
_RESETS_IN = re.compile(r"in (\d+(?:\.\d+)?) (hour|minute|second)s?", re.I)


def classify(status: int | None, text: str = "") -> str:
    """Which kind of failure an HTTP answer is. 402 is not always the daily cap: the free provider also sends
    402 'Retry after 31s' for its per-request spacing, which is a rate limit, not a spent quota."""
    t = text or ""
    if status in (401, 403):
        return "authentication_error"
    if status in (402, 429):
        if _DAILY.search(t):
            return "quota_exhausted"
        if status == 402 and not re.search(r"retry after", t, re.I):
            return "quota_exhausted"  # payment required with no wait hint: credits are gone
        return "rate_limited"
    if status in (408, 504):
        return "timeout"
    if status is not None and status >= 500:
        return "provider_unavailable"
    return "unknown_provider_error"


def quota_resume_after(text: str, now: float | None = None) -> float:
    """When a spent quota comes back: 'resets ... in 21 hours' if the provider says so, else next 00:00 UTC."""
    now = now or time.time()
    m = _RESETS_IN.search(text or "")
    if m:
        n, unit = float(m.group(1)), m.group(2).lower()
        return now + n * {"hour": 3600, "minute": 60, "second": 1}[unit]
    return (now // 86400 + 1) * 86400


# A spent quota is per provider endpoint (per server IP for the free one), not per run: once one call learns it,
# no other call sends a request that is sure to be refused until the reset time.
_HOLDS: dict[str, dict] = {}
NO_RESET_HOLD = 600.0  # seconds to hold when the provider did not say when the quota comes back


def hold_for(base_url: str) -> dict | None:
    h = _HOLDS.get(base_url)
    if h and h["until"] > time.time():
        return h
    _HOLDS.pop(base_url, None)
    return None


def hold_key(cfg) -> str:
    """One quota per endpoint and key: a user's spent key must not hold back other users of the same endpoint."""
    if not cfg.api_key:
        return cfg.base_url
    k = cfg.base_url + "#" + hashlib.sha256(cfg.api_key.encode()).hexdigest()[:12]
    if getattr(cfg, "provider", "") == "platform" and not str(cfg.model or "").endswith(":free"):
        k += "|" + str(cfg.model)  # out of paid credit (402) is not out of the same key's free models
    return k


def holds() -> list[dict]:
    """For /health: which endpoints are on hold and until when (no secrets: keyed holds show only the endpoint)."""
    return [{"endpoint": k.split("#")[0], "keyed": "#" in k, **{x: v[x] for x in ("until", "kind", "status", "since")}}
            for k, v in list(_HOLDS.items()) if hold_for(k)]


PHASE: contextvars.ContextVar[str] = contextvars.ContextVar("llm_phase", default="other")


@contextlib.contextmanager
def phase(name: str):
    """Attribute every model call made inside (including in tasks started inside) to one stage of the run."""
    tok = PHASE.set(name)
    try:
        yield
    finally:
        PHASE.reset(tok)


JSON_CONTINUATIONS = 3
LOCAL_PROMPT_CHARS = int(os.environ.get("LOCAL_LLM_PROMPT_CHARS", "24000"))  # the local model's context window (num_ctx)
KEYLESS_AUTH_HOLD = float(os.environ.get("AGOS_KEYLESS_AUTH_HOLD", str(6 * 3600)))  # Pollinations now 401s anonymous
LOCAL_TIMEOUT = float(os.environ.get("LOCAL_LLM_TIMEOUT", "900"))  # a CPU model is slow, not down
FREE_PROMPT_CHARS = int(os.environ.get("FREE_PROMPT_CHARS", "15000"))  # the free API rejects prompts over 16,000 characters (HTTP 413)


def _clip(text: str, n: int) -> str:
    """Keep the head and the tail (instructions usually open a message, the latest data closes it)."""
    if len(text) <= n:
        return text
    if n < 200:
        return text[:n]
    head = int(n * 0.6)
    return text[:head] + "\n[...اختُصر هنا لحدود طول الطلب؛ ليس نقصًا في الأصل...]\n" + text[-(n - head - 70):]


def scrub_messages(messages: list[dict]) -> list[dict]:
    """Every string content passed through sensitive.scrub_for_model; non-string content (multimodal parts) has its
    text parts scrubbed too. Pure, deterministic, applied to every provider right before the request is built."""
    from .sensitive import scrub_for_model  # noqa: PLC0415
    out = []
    for m in messages:
        c = m.get("content") if isinstance(m, dict) else None
        if isinstance(c, str):
            m = {**m, "content": scrub_for_model(c)[0]}
        elif isinstance(c, list):
            m = {**m, "content": [{**p, "text": scrub_for_model(p["text"])[0]}
                                  if isinstance(p, dict) and isinstance(p.get("text"), str) else p for p in c]}
        out.append(m)
    return out


def fit_messages(messages: list[dict], budget: int) -> list[dict]:
    """Shrink a conversation to a character budget without losing the system prompt or the latest turn:
    older middle turns are shortened first, then dropped, then the remaining messages are clipped evenly."""
    msgs = [dict(m) for m in messages]
    size = lambda: sum(len(str(m.get("content") or "")) for m in msgs)  # noqa: E731
    if size() <= budget:
        return msgs
    for i in range(1, len(msgs) - 1):  # older turns: short versions
        if size() <= budget:
            return msgs
        msgs[i]["content"] = _clip(str(msgs[i].get("content") or ""), 1200)
    while size() > budget and len(msgs) > 3:  # still too long: drop the oldest middle turn (keep the task message)
        del msgs[2]
    if size() > budget:
        share = max(300, budget // len(msgs))
        over = size() - budget
        for m in sorted(msgs, key=lambda m: -len(str(m.get("content") or ""))):
            if over <= 0:
                break
            c = str(m.get("content") or "")
            cut = min(over, max(0, len(c) - share))
            m["content"] = _clip(c, len(c) - cut)
            over -= cut
    return msgs


@dataclass
class LLMConfig:
    provider: str  # byok | platform | free
    base_url: str
    model: str
    api_key: str | None = None
    concurrency: int = 8
    min_interval: float = 0.0  # seconds between request starts, shared by every run (the free limit is per server IP)

    def public(self) -> dict:
        return {"provider": self.provider, "model": self.model, "base_url": self.base_url}


@dataclass
class Usage:
    """Real consumption of one run. calls: replies received (what a 'replies per day' quota counts).
    requests: HTTP requests sent. failed: requests that got no usable reply. retried: requests sent again after a
    failure. avoided: model calls not made because a saved result was reused (counted from what that result cost).
    errors: calls that finally failed after their retries. by_phase: the same counters per stage of the run."""
    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    errors: int = 0
    requests: int = 0
    failed: int = 0
    retried: int = 0
    avoided: int = 0
    by_phase: dict = field(default_factory=dict)
    last_error: dict = field(default_factory=dict)
    carried: int = 0  # replies counted by the run(s) this one resumes (included in calls)
    by_provider: dict = field(default_factory=dict)  # router runs: replies per provider/model (app/providers.py)

    def _ph(self, name: str | None = None) -> dict:
        return self.by_phase.setdefault(name or PHASE.get(), {"calls": 0, "failed": 0, "retried": 0, "avoided": 0})

    def count(self, key: str, n: int = 1, phase_name: str | None = None):
        setattr(self, key, getattr(self, key) + n)
        if key in ("calls", "failed", "retried", "avoided"):
            self._ph(phase_name)[key] += n

    def avoid(self, n: int, phase_name: str | None = None):
        if n > 0:
            self.count("avoided", int(n), phase_name)

    def load(self, d: dict | None):
        """Continue counting from a resumed run's totals, so a run's consumption is measured across its pauses."""
        for k in ("calls", "prompt_tokens", "completion_tokens", "errors", "requests", "failed", "retried", "avoided"):
            setattr(self, k, int((d or {}).get(k) or 0))
        self.by_phase = {k: dict(v) for k, v in ((d or {}).get("by_phase") or {}).items() if isinstance(v, dict)}
        self.by_provider = {k: int(v) for k, v in ((d or {}).get("by_provider") or {}).items() if isinstance(v, (int, float))}
        self.carried = self.calls

    def as_dict(self) -> dict:
        d = {k: v for k, v in self.__dict__.items()}
        d["by_phase"] = {k: dict(v) for k, v in self.by_phase.items()}
        d["by_provider"] = dict(self.by_provider)
        d["last_error"] = dict(self.last_error)
        return d


def resolve_config(provider: str, api_key: str | None, model: str | None,
                   base_url: str | None, access_code: str | None) -> LLMConfig:
    provider = (provider or "free").lower()
    if provider == "byok":
        if not api_key:
            raise LLMError("مطلوب مفتاح API الخاص بك (BYOK).")
        return LLMConfig("byok", (base_url or OPENROUTER_BASE).rstrip("/"),
                         model or "openai/gpt-4o-mini", api_key, concurrency=8)
    if provider == "platform":
        expected = os.environ.get("APP_ACCESS_CODE") or os.environ.get("AGOS_API_KEY")
        key = os.environ.get("OPENROUTER_API_KEY")
        if not expected or not access_code or not hmac.compare_digest(access_code.encode(), expected.encode()):
            raise LLMError("رمز الوصول غير صحيح؛ مفتاح المنصة متاح للمالك فقط.")
        if not key:
            raise LLMError("لا يوجد OPENROUTER_API_KEY على الخادم.")
        want = model or os.environ.get("LLM_MODEL", "openai/gpt-4o-mini")
        from . import providers
        if not providers.paid_allowed() and not providers.is_free_model(want):
            return providers.router_config(owner=True, requested=want)  # owner rule: no paid model without approval
        paid = LLMConfig("platform", OPENROUTER_BASE, want, key, concurrency=8)
        if providers.is_free_model(want) or os.environ.get("AGOS_PAID_FALLBACK", "1") != "1":
            return paid
        return providers.router_config(owner=True, lead=paid)  # paid first, free chain behind it (no stop on 402)
    if provider == "auto":  # the owner's free-first router: every free provider configured, with failover
        expected = os.environ.get("APP_ACCESS_CODE") or os.environ.get("AGOS_API_KEY")
        if not expected or not access_code or not hmac.compare_digest(access_code.encode(), expected.encode()):
            raise LLMError("رمز الوصول غير صحيح؛ موجّه النماذج متاح للمالك فقط.")
        from . import providers
        return providers.router_config(owner=True)
    if provider == "free":
        if os.environ.get("FREE_LLM_ENABLED", "1") != "1":
            raise LLMError("المزود المجاني معطّل على هذا الخادم.")
        return LLMConfig("free", FREE_BASE, FREE_MODEL, None, concurrency=1,
                         min_interval=float(os.environ.get("FREE_LLM_INTERVAL", "46")))
    raise LLMError(f"مزود غير معروف: {provider}")


def model_hosts() -> frozenset[str]:
    extra = {h.strip().lower() for h in os.environ.get("MODEL_EGRESS_HOSTS", "").split(",") if h.strip()}
    return MODEL_HOSTS | extra


def model_destination(url: str) -> str:
    """The URL a model call goes to, or LLMError before anything is sent: https only, no credentials in the URL, and
    the host in MODEL_HOSTS or the owner's MODEL_EGRESS_HOSTS. A configuration refusal, so it never retries."""
    from urllib.parse import urlsplit  # noqa: PLC0415
    p = urlsplit(url or "")
    host = (p.hostname or "").lower()
    local = (os.environ.get("LOCAL_LLM_URL") or "").rstrip("/")
    if local and (url == local or url.startswith(local + "/")) and not p.username and not p.password:
        return url  # the owner's own model on this server (Ollama): plain http inside the host, nothing leaves it
    root = local[:-3] if local.endswith("/v1") else ""
    if root and url.startswith(root + "/api/") and not p.username and not p.password:
        return url  # the same Ollama's native API (list / unload models): same host and port as above
    if p.scheme != "https" or not host or p.username or p.password:
        raise LLMError("model_egress:https_required", kind="unknown_provider_error")
    if host not in model_hosts():
        raise LLMError(f"model_egress:host_not_allowed:{host[:60]}", kind="unknown_provider_error")
    return url


RETRY_CAP = 75.0  # never wait longer than this for one retry


def retry_after(r: httpx.Response, default: float) -> float:
    """Seconds to wait before retrying a rate-limited call: the Retry-After header, else a
    'retry after Ns' hint in the body (the free provider sends one), else the default."""
    for raw in (r.headers.get("retry-after"), ):
        try:
            if raw is not None:
                return min(RETRY_CAP, float(raw) + 1)
        except ValueError:
            pass
    m = re.search(r"retry after (\d+(?:\.\d+)?)\s*s", r.text or "", re.I)
    return min(RETRY_CAP, float(m.group(1)) + 1) if m else min(RETRY_CAP, default)


RATE_RETRIES = 8  # rate-limit rejections tolerated per call, on top of the ordinary attempts


class Pacer:
    """Spaces request starts to one per `interval` seconds across the whole process, and lets a
    rate-limit answer push the next slot back. Without it, queued agents fire back to back and every
    one of them is rejected by a per-IP limit."""

    def __init__(self, interval: float):
        self.interval, self.next_at, self._lock = interval, 0.0, asyncio.Lock()

    async def slot(self):
        async with self._lock:
            loop = asyncio.get_running_loop()
            delay = self.next_at - loop.time()
            if delay > 0:
                await asyncio.sleep(delay)
            self.next_at = loop.time() + self.interval

    def push_back(self, seconds: float):
        self.next_at = max(self.next_at, asyncio.get_running_loop().time() + seconds)


_PACERS: dict[tuple, Pacer] = {}


def pacer_for(cfg: LLMConfig) -> Pacer | None:
    if cfg.min_interval <= 0:
        return None
    try:
        loop = id(asyncio.get_running_loop())
    except RuntimeError:
        loop = 0
    key = (cfg.base_url, loop)  # one per endpoint and event loop (locks are loop-bound)
    if key not in _PACERS:
        _PACERS[key] = Pacer(cfg.min_interval)
    return _PACERS[key]


class LLM:
    """Thin async client with a concurrency gate, retries and usage accounting."""

    def __init__(self, cfg: LLMConfig, timeout: float = 120.0):
        self.cfg = cfg
        self.usage = Usage()
        self.last_finish = None
        self.last_text = ""
        self._sem = asyncio.Semaphore(max(1, cfg.concurrency))
        self._client = httpx.AsyncClient(timeout=timeout)

    async def close(self):
        await self._client.aclose()

    def _url(self) -> str:
        b = self.cfg.base_url
        return model_destination(b if b.endswith("/openai") or b.endswith("/chat/completions") else b + "/chat/completions")

    def _pause(self, kind: str, message: str, status: int | None = None, resume_after: float | None = None):
        self.usage.errors += 1
        self.usage.last_error = {"kind": kind, "status": status, "message": message[:300], "phase": PHASE.get(),
                                 "at": time.time(), "resume_after": resume_after}
        return ModelPaused(message, kind=kind, status=status, resume_after=resume_after)

    async def chat(self, messages: list[dict], temperature: float = 0.3, max_tokens: int = 2000) -> str:
        held = hold_for(hold_key(self.cfg))
        if held:  # the quota is known to be spent: do not send a request that is sure to be refused
            self.usage.avoid(1)
            raise self._pause("quota_exhausted", held["message"], held.get("status"), held["until"])
        headers = {"Content-Type": "application/json"}
        if self.cfg.api_key:
            headers["Authorization"] = f"Bearer {self.cfg.api_key}"
            headers["HTTP-Referer"] = "https://github.com/reeveero-tech/All-hand"
            headers["X-Title"] = "All-hand"
        budget = FREE_PROMPT_CHARS if self.cfg.provider == "free" else LOCAL_PROMPT_CHARS if self.cfg.provider == "local" else 0
        if budget:
            messages = fit_messages(messages, budget)
        from . import ports  # noqa: PLC0415  a vault value is never sent to a model provider
        messages = [{**m, "content": ports.vault().redact(m["content"])} if isinstance(m.get("content"), str) else m
                    for m in messages]
        messages = scrub_messages(messages)  # D9: no credential reaches any model provider (Pollinations included)
        body = {"model": self.cfg.model, "messages": messages,
                "temperature": temperature, "max_tokens": max_tokens}
        last, attempt, limited, kind, sent = "", 0, 0, "unknown_provider_error", 0
        last_status: int | None = None
        pacer = pacer_for(self.cfg)
        while attempt < 5:
            async with self._sem:
                if pacer:
                    await pacer.slot()
                held = hold_for(hold_key(self.cfg))
                if held:  # another call learned while this one waited that the quota is spent
                    raise self._pause("quota_exhausted", held["message"], held.get("status"), held["until"])
                if sent:
                    self.usage.count("retried")
                sent += 1
                self.usage.requests += 1
                try:
                    r = await self._client.post(self._url(), headers=headers, json=body,
                                                **({"timeout": LOCAL_TIMEOUT} if self.cfg.provider == "local" else {}))
                except httpx.TimeoutException as e:
                    last, kind, r = f"timeout: {e}", "timeout", None
                except httpx.HTTPError as e:
                    last, kind, r = f"network: {e}", "provider_unavailable", None
            if r is None:
                self.usage.count("failed")
            if r is not None:
                last_status = r.status_code
                if r.status_code == 200:
                    try:
                        data = r.json()
                        choice = data["choices"][0]
                        msg = choice["message"]
                        text = msg.get("content") or ""
                        self.last_finish = choice.get("finish_reason")
                        calls = msg.get("tool_calls") or []
                        if not text.strip() and calls:  # model used native tool calling: map to our protocol
                            fn = calls[0].get("function", {})
                            try:
                                args = json.loads(fn.get("arguments") or "{}")
                            except json.JSONDecodeError:
                                args = {"query": fn.get("arguments")}
                            text = json.dumps({"action": "tool", "tool": fn.get("name"), "input": args}, ensure_ascii=False)
                    except Exception as e:  # noqa: BLE001
                        last, kind = f"bad response: {e}", "invalid_response"
                        self.usage.count("failed")
                    else:
                        self.usage.count("calls")
                        u = data.get("usage") or {}
                        self.usage.prompt_tokens += int(u.get("prompt_tokens") or 0)
                        self.usage.completion_tokens += int(u.get("completion_tokens") or 0)
                        if text.strip():
                            from . import ports  # noqa: PLC0415  model output never carries a vault value
                            return ports.vault().redact(text)
                        last, kind = "empty response", "invalid_response"
                else:
                    self.usage.count("failed")
                    kind = classify(r.status_code, r.text)
                    last = f"HTTP {r.status_code}: {r.text[:200]}"
                    if kind == "authentication_error":
                        if not self.cfg.api_key:  # a keyless provider that now demands a key: skip it for hours,
                            _HOLDS[hold_key(self.cfg)] = {"until": time.time() + KEYLESS_AUTH_HOLD, "kind": kind,  # not
                                                         "status": r.status_code, "since": time.time(),  # 90 s per run
                                                         "message": f"HTTP {r.status_code}: {r.text[:240]}"}
                        raise self._pause(kind, f"المزود رفض المفتاح ({r.status_code}): {r.text[:200]}", r.status_code)
                    if kind == "quota_exhausted":  # waiting minutes cannot bring back a daily quota: stop now
                        until = quota_resume_after(r.text) if _DAILY.search(r.text or "") else time.time() + NO_RESET_HOLD
                        _HOLDS[hold_key(self.cfg)] = {"until": until, "kind": kind, "status": r.status_code,
                                                     "message": f"HTTP {r.status_code}: {r.text[:240]}", "since": time.time()}
                        raise self._pause(kind, f"نفدت حصة النموذج: HTTP {r.status_code}: {r.text[:240]}", r.status_code, until)
                    if r.status_code == 400 and "output_token_limit" in r.text and body["max_tokens"] < MAX_OUTPUT_TOKENS:
                        # reasoning models can spend the whole budget thinking (production: the writer failed 2/2)
                        body["max_tokens"] = min(MAX_OUTPUT_TOKENS, body["max_tokens"] * 2)
                        attempt += 1
                        continue
                    if r.status_code == 413 and budget > 4000:  # still too long for the provider: shrink and retry
                        budget = int(budget * 0.75)
                        body["messages"] = fit_messages(messages, budget)
                        attempt += 1
                        continue
                    if kind == "rate_limited":  # wait as long as the provider asks
                        wait = retry_after(r, default=6 * (attempt + 1))
                        limited += 1
                        if pacer:  # everyone waits, not just this call; don't spend an ordinary attempt
                            pacer.push_back(wait)
                            if limited <= RATE_RETRIES:
                                continue
                        else:
                            await asyncio.sleep(wait)
                        attempt += 1
                        continue
                    if r.status_code < 500 and r.status_code not in (408, 409, 425):
                        kind = "invalid_response"  # the request itself was refused: resending it will not help
                        break
            attempt += 1
            await asyncio.sleep(1.5 * attempt ** 2)
        if kind in PAUSING:
            raise self._pause(kind, f"فشل استدعاء النموذج بعد عدة محاولات: {last}", last_status)
        self.usage.errors += 1
        self.usage.last_error = {"kind": kind, "status": last_status, "message": last[:300], "phase": PHASE.get(), "at": time.time()}
        raise LLMError(f"فشل استدعاء النموذج بعد عدة محاولات: {last}", kind=kind, status=last_status)

    async def chat_long(self, messages: list[dict], temperature: float = 0.3, max_tokens: int = 4000, parts: int = 3) -> str:
        """A long answer: when the provider stops at its output limit, ask it to continue where it stopped."""
        text = piece = await self.chat(messages, temperature, max_tokens)
        for _ in range(parts - 1):
            if getattr(self, "last_finish", None) != "length" and not looks_truncated(piece):
                break
            more = await self.chat(messages + [{"role": "assistant", "content": text[-6000:]},
                                               {"role": "user", "content": "توقف ردك قبل اكتماله. أكمل من حيث توقفت بالضبط، "
                                                                           "بلا تكرار ولا مقدمة."}], temperature, max_tokens)
            piece = more
            text = text.rstrip() + ("\n" if text.rstrip().endswith("|") else "") + more.lstrip()
        return text

    async def chat_json(self, messages: list[dict], temperature: float = 0.2, max_tokens: int = 2000) -> dict:
        text = await self.chat(messages, temperature, max_tokens)
        for _ in range(JSON_CONTINUATIONS):  # the free API stops replies at ~2,500 characters (finish_reason=length);
            if getattr(self, "last_finish", None) != "length":  # a cut JSON would parse to an inner object (a2085661bb506)
                break
            text += await self.chat(messages + [{"role": "assistant", "content": text[-6000:]},
                                                {"role": "user", "content": "توقف ردك قبل اكتماله. أكمل نص JSON من الحرف الذي توقفت عنده بالضبط، "
                                                                            "بلا تكرار ولا مقدمة ولا ```."}], 0.0, max_tokens)
        self.last_text = text
        try:
            return extract_json(text)
        except ValueError:
            repair = messages + [{"role": "assistant", "content": text},
                                 {"role": "user", "content": "ردك ليس JSON صالحًا. أعد الرد نفسه ككائن JSON صالح فقط بلا أي نص آخر."}]
            return extract_json(await self.chat(repair, 0.0, max_tokens))


_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.S)


def looks_truncated(text: str) -> bool:
    """A reply that stops mid-structure: an open table row or bold marker, an unclosed code fence, or a dangling word."""
    t = (text or "").rstrip()
    if not t:
        return True
    last = t.splitlines()[-1].strip()
    if t.count("```") % 2:
        return True
    if last.startswith("|") and not last.endswith("|"):
        return True
    if last.count("**") % 2:
        return True
    return bool(re.search(r"[،,:\-–(]$", last))


def extract_objects(text: str) -> list[dict]:
    """Every complete JSON object in text, at any nesting level (salvages the finished parts of a cut reply)."""
    out, c = [], text or ""
    for start in [i for i, ch in enumerate(c) if ch == "{"]:
        depth, in_str, esc = 0, False, False
        for i in range(start, len(c)):
            ch = c[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            elif ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        obj = json.loads(c[start:i + 1])
                        if isinstance(obj, dict):
                            out.append(obj)
                    except json.JSONDecodeError:
                        pass
                    break
    return out


def extract_json(text: str) -> dict:
    """Return the first JSON object found in text (handles code fences and chatter)."""
    candidates = [m.group(1) for m in _FENCE.finditer(text)] + [text]
    for c in candidates:
        c = c.strip()
        start = c.find("{")
        while start != -1:
            depth, in_str, esc = 0, False, False
            for i in range(start, len(c)):
                ch = c[i]
                if in_str:
                    if esc:
                        esc = False
                    elif ch == "\\":
                        esc = True
                    elif ch == '"':
                        in_str = False
                elif ch == '"':
                    in_str = True
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        try:
                            obj = json.loads(c[start:i + 1])
                            if isinstance(obj, dict):
                                return obj
                        except json.JSONDecodeError:
                            pass
                        break
            start = c.find("{", start + 1)
    raise ValueError("no JSON object in model output")
