"""Free-first model router: every free provider the owner configured, tried in order, with failover.

Why: one free provider is not enough for a long task. The keyless provider (Pollinations) allows about 100 replies a
day per server IP, and a market study needs about 90. When one provider's quota is spent, the provider is down, or
its key is refused, the run should continue on the next free provider instead of pausing until tomorrow.

Rules (owner decisions, docs/architecture/PROVIDERS.md):
- Free first, always. A paid model is never called unless AGOS_ALLOW_PAID_MODELS=1 (the owner's explicit approval).
  OpenRouter models are used only when their id ends with ":free" or their listed price is 0.
- One account per provider, the owner's own. The router never creates accounts or rotates keys to get around a quota.
- Keys come from the vault (or the environment for OPENROUTER_API_KEY, as before) and never leave the server: the run
  records only provider names and models.
- A switch is recorded on the run (event "provider_switched") with the reason, so the owner sees what happened.

Members, in order (each only when its key exists):
  1. OpenRouter free models (OPENROUTER_API_KEY). The free list is read from openrouter.ai/api/v1/models and cached.
  2. Google AI Studio / Gemini (GEMINI_API_KEY in the vault), OpenAI-compatible endpoint.
  3. Groq (GROQ_API_KEY in the vault).
  4. Pollinations, keyless (FREE_LLM_ENABLED, as before).
"""
from __future__ import annotations

import asyncio
import os
import time
from dataclasses import dataclass, field

import httpx

from .llm import LLM, OPENROUTER_BASE, FREE_BASE, FREE_MODEL, LLMConfig, LLMError, ModelPaused, hold_for, hold_key, model_destination

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
GROQ_BASE = "https://api.groq.com/openai/v1"
MODELS_URL = "https://openrouter.ai/api/v1/models"
MODELS_TTL = 6 * 3600
# Preference among OpenRouter's free models when several are listed (first match wins; the list changes often).
# "openrouter/free" is OpenRouter's own router over its free chat models: it skips the ones that are down or rate
# limited, so it is the most reliable single free member when no preferred family is listed.
PREFER = ("deepseek/deepseek-chat", "deepseek/deepseek-r1", "qwen/qwen3", "meta-llama/llama-3.3-70b", "google/gemini",
          "z-ai/glm-5", "openrouter/free", "nvidia/nemotron-3-ultra", "google/gemma-4-31b", "mistralai/mistral-small",
          "openai/gpt-oss")
# Listed free, but not general chat models: tool-choice-only routers refuse a request without tools (HTTP 400).
NOT_CHAT = ("toolcall", "guard", "embed", "rerank", "moderation")
FALLBACK_FREE = ("deepseek/deepseek-chat-v3-0324:free", "meta-llama/llama-3.3-70b-instruct:free")
# Kinds after which the next provider is tried. invalid_response is the request's own fault: switching won't help.
SWITCH_ON = {"quota_exhausted", "rate_limited", "provider_unavailable", "timeout", "authentication_error"}
TRANSPORT: httpx.BaseTransport | None = None  # tests: a MockTransport for the model list
_MODELS: dict = {"at": 0.0, "free": []}


def paid_allowed() -> bool:
    return os.environ.get("AGOS_ALLOW_PAID_MODELS") == "1"


def is_free_model(model: str) -> bool:
    return (model or "").endswith(":free")


def _secret(name: str) -> str | None:
    try:
        from . import ports
        v = ports.vault().read(name, "server:providers", "model provider")
    except Exception:  # noqa: BLE001 - vault off, refused or unreadable: that provider is simply not configured
        v = None
    return v or os.environ.get(name) or None


def _has(name: str) -> bool:
    """Presence only (names(), no decryption)."""
    try:
        from . import ports
        if ports.vault().exists(name):
            return True
    except Exception:  # noqa: BLE001
        pass
    return bool(os.environ.get(name))


def chat_text_model(m: dict) -> bool:
    """A model AGOS can call as plain text chat: text in, text out, nothing else required out. OpenRouter lists free
    music/audio and image generators too (e.g. google/lyria-4 refuses a request without "modalities": ["audio"]);
    one of those in the chain fails every planning call. A row without an architecture is kept (older listings)."""
    if any(w in str(m.get("id", "")).lower() for w in NOT_CHAT):
        return False
    a = m.get("architecture") or {}
    ins, outs = a.get("input_modalities"), a.get("output_modalities")
    if ins is None and outs is None:
        mod = str(a.get("modality") or "")
        return not mod or mod.split("->")[-1].strip() == "text"
    return "text" in (ins or ["text"]) and list(outs or ["text"]) == ["text"]


def _ollama_root() -> str:
    u = (os.environ.get("LOCAL_LLM_URL") or "").rstrip("/")
    return u[:-3] if u.endswith("/v1") else ""


async def local_models() -> list[dict]:
    """Models installed in the server's own Ollama: [{name, size, parameter_size}]. [] when none or unreachable."""
    root = _ollama_root()
    if not root:
        return []
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.get(model_destination(root + "/api/tags"))
        return [{"name": m["name"], "size": m.get("size", 0), "parameter_size": (m.get("details") or {}).get("parameter_size", "")}
                for m in (r.json().get("models") or [])] if r.status_code == 200 else []
    except (httpx.HTTPError, LLMError, ValueError, KeyError, TypeError):
        return []


async def unload_local(model: str) -> bool:
    """Free a local model's memory now (Ollama keep_alive 0): the OpenAI-compatible endpoint ignores keep_alive,
    so a model asked once would stay loaded five minutes, beside the next one, on a host other services share."""
    root = _ollama_root()
    if not root or not model:
        return False
    try:
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.post(model_destination(root + "/api/generate"), json={"model": model, "keep_alive": 0})
        return r.status_code == 200
    except (httpx.HTTPError, LLMError):
        return False


async def free_openrouter_models(limit: int = 2) -> list[str]:
    """OpenRouter's currently free models (price 0 or ':free'), best first. Cached; a failed read keeps the last list."""
    now = time.time()
    if now - _MODELS["at"] > MODELS_TTL or not _MODELS["free"]:
        try:
            kw = {"transport": TRANSPORT} if TRANSPORT else {}
            async with httpx.AsyncClient(timeout=15, **kw) as c:
                r = await c.get(model_destination(MODELS_URL))
            rows = r.json().get("data") or [] if r.status_code == 200 else []
            free = []
            for m in rows:
                p = m.get("pricing") or {}
                zero = str(p.get("prompt", "1")) in ("0", "0.0") and str(p.get("completion", "1")) in ("0", "0.0")
                if (zero or is_free_model(m.get("id", ""))) and int(m.get("context_length") or 0) >= 32000 \
                        and chat_text_model(m):
                    free.append(m["id"])
            if free:
                rank = lambda i: next((n for n, pre in enumerate(PREFER) if i.startswith(pre)), len(PREFER))  # noqa: E731
                _MODELS.update(at=now, free=sorted(free, key=rank))
        except (httpx.HTTPError, LLMError, ValueError, KeyError, TypeError):  # LLMError: model_egress refusal
            pass
    return list(_MODELS["free"] or FALLBACK_FREE)[:limit]


@dataclass
class RouterConfig:
    """Looks like an LLMConfig to the rest of the app (provider, model, public()), but names a chain."""
    owner: bool = True
    requested: str | None = None  # a paid model the owner asked for and the router refused (shown, not used)
    provider: str = "auto"
    base_url: str = "router"
    model: str = "auto"
    api_key: str | None = None
    concurrency: int = 8
    min_interval: float = 0.0
    members: list = field(default_factory=list)  # filled by members(); names only in public()
    lead: LLMConfig | None = None  # the owner-approved paid model, tried first; the free chain is behind it
    local_only: bool = False  # the public free provider: behind it only the server's own model (no owner quota spent)

    def public(self) -> dict:
        d = {"provider": self.provider, "model": self.model, "base_url": self.base_url,
             "chain": [m.provider + ":" + m.model for m in self.members] or names()}
        if self.requested:
            d["refused_paid_model"] = self.requested
        return d


def names() -> list[str]:
    """Which providers the router would use now (no network, no secrets)."""
    out = []
    if _has("OPENROUTER_API_KEY"):
        out.append("openrouter:free")
    if _has("GEMINI_API_KEY"):
        out.append("gemini:" + os.environ.get("AGOS_GEMINI_MODEL", "gemini-2.5-flash"))
    if _has("GROQ_API_KEY"):
        out.append("groq:" + os.environ.get("AGOS_GROQ_MODEL", "llama-3.3-70b-versatile"))
    if os.environ.get("FREE_LLM_ENABLED", "1") == "1":
        out.append("pollinations:" + FREE_MODEL)
    if os.environ.get("LOCAL_LLM_URL"):
        out.append("local:" + LOCAL_MODEL())
    return out


def LOCAL_MODEL() -> str:  # noqa: N802
    return os.environ.get("LOCAL_LLM_MODEL", "qwen2.5:latest")


def router_config(owner: bool = True, requested: str | None = None, lead: LLMConfig | None = None) -> RouterConfig:
    """`lead`: an approved paid model that goes first. When its credit runs out (HTTP 402), it is rate limited or
    down, the run moves to the free chain instead of pausing: no task stops because one account is empty."""
    if lead is not None:
        return RouterConfig(owner=owner, model=lead.model, api_key=lead.api_key, lead=lead)
    if not names():
        raise LLMError("لا يوجد أي مزود نماذج مجاني مهيأ على هذا الخادم.")
    return RouterConfig(owner=owner, requested=requested)


async def members() -> list[LLMConfig]:
    out: list[LLMConfig] = []
    key = _secret("OPENROUTER_API_KEY")
    if key:
        models = await free_openrouter_models(limit=3)
        out += [LLMConfig("openrouter", OPENROUTER_BASE, m, key, concurrency=4) for m in models]
    g = _secret("GEMINI_API_KEY")
    if g:
        out.append(LLMConfig("gemini", GEMINI_URL, os.environ.get("AGOS_GEMINI_MODEL", "gemini-2.5-flash"), g, concurrency=2,
                             min_interval=float(os.environ.get("AGOS_GEMINI_INTERVAL", "6"))))
    q = _secret("GROQ_API_KEY")
    if q:
        out.append(LLMConfig("groq", GROQ_BASE, os.environ.get("AGOS_GROQ_MODEL", "llama-3.3-70b-versatile"), q, concurrency=2,
                             min_interval=float(os.environ.get("AGOS_GROQ_INTERVAL", "3"))))
    if os.environ.get("FREE_LLM_ENABLED", "1") == "1":
        out.append(LLMConfig("free", FREE_BASE, FREE_MODEL, None, concurrency=1,
                             min_interval=float(os.environ.get("FREE_LLM_INTERVAL", "46"))))
    if os.environ.get("LOCAL_LLM_URL"):  # last: the server's own model never runs out of quota; slow on CPU, so last
        out.append(LLMConfig("local", os.environ["LOCAL_LLM_URL"].rstrip("/"), LOCAL_MODEL(), None,
                             concurrency=int(os.environ.get("LOCAL_LLM_CONCURRENCY", "1"))))
    return out


class RouterLLM(LLM):
    """An LLM that moves to the next free provider when the current one cannot answer. Everything the run already
    has is kept: the switch happens between two model calls, and usage keeps counting across providers."""

    def __init__(self, cfg: RouterConfig, timeout: float = 120.0):
        super().__init__(LLMConfig("auto", "router", "auto"), timeout)
        self.router = cfg
        self.chain: list[LLMConfig] | None = None
        self.idx = 0
        self.switches: list[dict] = []
        self.on_switch = None  # async callable(dict): the run records the switch as an event
        self._lock = asyncio.Lock()
        self.exclude_vendor = ""  # set by orchestrator.bind_router_to_reviewer: the reviewer's vendor

    def _filtered(self, chain: list[LLMConfig]) -> list[LLMConfig]:
        if not self.exclude_vendor:
            return chain
        from .orchestrator import config_vendor  # noqa: PLC0415
        return [m for m in chain if (v := config_vendor(m)) and v != self.exclude_vendor]

    def exclude(self, vendor: str) -> None:
        """Keep `vendor`, and every member whose vendor is unknown, out of the chain (review 2026-12-29)."""
        self.exclude_vendor = vendor
        if self.chain is not None:
            current = self.cfg
            self.chain = self._filtered(self.chain)
            self.router.members = self.chain
            if self.chain:
                self._use(self.chain.index(current) if current in self.chain else self._first_available(0))

    def chain_ok(self) -> bool:
        """The chain, if built, has a member left after the exclusion (an empty one refuses at the first call)."""
        return self.chain is None or bool(self.chain)

    async def _ensure(self):
        if self.chain is None:
            async with self._lock:
                if self.chain is None:
                    rest = await members()
                    if self.router.local_only:
                        rest = [m for m in rest if m.provider == "local"]
                    self.chain = self._filtered(([self.router.lead] if self.router.lead else []) + rest)
                    self.router.members = self.chain
                    if not self.chain:
                        raise LLMError("لا يوجد أي مزود نماذج مجاني مهيأ على هذا الخادم."
                                       + (f" (بعد استبعاد نماذج {self.exclude_vendor}، مزوّد المدقق، والمزودين غير "
                                          "المعروفين)" if self.exclude_vendor else ""))
                    self._use(self._first_available(0))

    def _first_available(self, start: int) -> int:
        for i in range(start, len(self.chain)):
            if not hold_for(hold_key(self.chain[i])):
                return i
        return start

    def _use(self, i: int):
        self.idx = i
        self.cfg = self.chain[i]
        self._sem = asyncio.Semaphore(max(1, self.cfg.concurrency))
        self.router.model = self.cfg.provider + ":" + self.cfg.model

    async def chat(self, messages: list[dict], temperature: float = 0.3, max_tokens: int = 2000) -> str:
        await self._ensure()
        last: ModelPaused | None = None
        tried = set()
        refused = False
        while True:
            i = self.idx
            tried.add(i)
            try:
                text = await super().chat(messages, temperature, max_tokens)
                name = self.cfg.provider + ":" + self.cfg.model
                self.usage.by_provider[name] = self.usage.by_provider.get(name, 0) + 1
                return text
            except ModelPaused as e:
                if e.kind not in SWITCH_ON:
                    raise
                last = e
                nxt = next((j for j in range(len(self.chain)) if j not in tried and not hold_for(hold_key(self.chain[j]))),
                           None)
                if nxt is None:  # every free provider is spent or down: pause, resume when the earliest comes back
                    raise ModelPaused(f"كل المزودين المجانيين غير متاحين الآن. آخرهم: {e}", kind=last.kind,
                                      status=last.status, resume_after=self._earliest(last)) from e
                sw = {"from": f"{self.cfg.provider}:{self.cfg.model}", "to": f"{self.chain[nxt].provider}:{self.chain[nxt].model}",
                      "reason": e.kind, "status": e.status, "at": time.time()}
                if self.idx == i:  # another concurrent call may already have switched
                    self._use(nxt)
                    self.switches.append(sw)
                    if self.on_switch:
                        try:
                            await self.on_switch(sw)
                        except Exception:  # noqa: BLE001
                            pass
                elif self.idx in tried:
                    self._use(nxt)
            except LLMError as e:
                # A plain chat request that one model refuses (HTTP 400/404/422: it needs tools or audio, or it was
                # withdrawn) may be that model's limit: the next member is asked once. If a second model refuses it
                # too, the request itself is at fault, and is not sent to every provider.
                if e.kind != "invalid_response" or e.status not in (400, 404, 422) or refused:
                    raise
                refused = True
                nxt = next((j for j in range(len(self.chain)) if j not in tried and not hold_for(hold_key(self.chain[j]))),
                           None)
                if nxt is None:
                    raise
                sw = {"from": f"{self.cfg.provider}:{self.cfg.model}", "to": f"{self.chain[nxt].provider}:{self.chain[nxt].model}",
                      "reason": "model_refused_request", "status": e.status, "at": time.time()}
                if self.idx == i or self.idx in tried:
                    self._use(nxt)
                    self.switches.append(sw)
                    if self.on_switch:
                        try:
                            await self.on_switch(sw)
                        except Exception:  # noqa: BLE001
                            pass

    def _earliest(self, last: ModelPaused) -> float | None:
        times = [h["until"] for h in (hold_for(hold_key(c)) for c in self.chain) if h]
        if last.resume_after:
            times.append(last.resume_after)
        return min(times) if times else None


def with_local_fallback(cfg):
    """The public free provider alone stops a run the moment it is rate limited or asks for a key. When the server
    has its own model (LOCAL_LLM_URL), put it behind: it never runs out of quota, so the run keeps going."""
    if (isinstance(cfg, LLMConfig) and cfg.provider == "free" and os.environ.get("LOCAL_LLM_URL")
            and os.environ.get("AGOS_FREE_LOCAL_FALLBACK", "1") == "1"):
        return RouterConfig(owner=False, provider="free", base_url=cfg.base_url, model=cfg.model, lead=cfg,
                            concurrency=cfg.concurrency, local_only=True)
    return cfg


def make_llm(cfg) -> LLM:
    """The right client for a resolved config: the router for 'auto', the plain client otherwise."""
    cfg = with_local_fallback(cfg)
    return RouterLLM(cfg) if isinstance(cfg, RouterConfig) else LLM(cfg)


def status() -> dict:
    """For /health and settings: configured providers, the paid rule, the cached free list (no secrets)."""
    return {"chain": names(), "paid_allowed": paid_allowed(), "openrouter_free_models": list(_MODELS["free"])[:6],
            "models_checked_at": int(_MODELS["at"]) or None}
