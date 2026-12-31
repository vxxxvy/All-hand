"""HTTP API + static UI."""
from __future__ import annotations

import asyncio
import ctypes
import hashlib
import hmac
import json
import os
import re
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path

import httpx
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import Response, FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import boot  # noqa: F401  first: installs the interfaces of app/ports.py
from . import admin as admin_api
from . import browser_sessions as browser_sessions_api
from . import accounts as accounts_api
from . import approvals
from . import assumptions, exec_guard, export, intake, memory, router, store, tool_contract, toolbox, tools, vault
from . import report as report_mod
from .research import browser, documents, evidence
from .research import manager as research_manager
from .research import relevance as research_relevance
from .agents import ROLES
from .llm import LLM, LLMError, resolve_config
from . import providers
from .llm import holds as llm_holds
from .orchestrator import DEFAULT_MAX_AGENTS, Orchestrator, Run

try:  # make /proc/<pid>/environ unreadable to sandboxed child code running as the same user
    ctypes.CDLL("libc.so.6").prctl(4, 0, 0, 0, 0)  # PR_SET_DUMPABLE = 0
except OSError:
    pass

WEB = Path(__file__).resolve().parent.parent / "web"
MAX_LIVE = 200
MAX_CONCURRENT_RUNS = int(os.environ.get("MAX_CONCURRENT_RUNS", "4"))
# per owner key (audit 2026-12-27 M-5): below the global cap, so one caller always leaves a slot to the others
MAX_RUNS_PER_OWNER = max(1, min(int(os.environ.get("MAX_RUNS_PER_OWNER", "2")), MAX_CONCURRENT_RUNS))

@asynccontextmanager
async def lifespan(_app):
    from . import monitor, resumer
    mon = asyncio.create_task(monitor.loop()) if os.environ.get("AGOS_MONITOR") == "1" else None
    res = asyncio.create_task(resumer.loop()) if resumer.enabled() else None
    # Telegram state is durable (app/tg_state.py): deliver what an earlier process left unsent, expire old rows
    # and keep the inbox / outbox moving (re-processes unfinished updates, retries unsent messages)
    tgr = asyncio.create_task(telegram_api.recover_loop()) if telegram_api.enabled() else None
    rev = asyncio.create_task(_effect_reviews_loop())
    ops = asyncio.create_task(_operations_loop())
    rqs = asyncio.create_task(_requests_recovery_loop())
    ret = asyncio.create_task(_receipts_retention_loop())
    # the image: load the baked model off the event loop, at once
    warm = asyncio.create_task(_warm_embedder()) if os.environ.get("AGOS_EMBED_WARM") == "1" else None
    from . import bootstrap, tool_loader
    if bootstrap.should_run():  # the tools directory and the integrity key (app/bootstrap.py), then discovery
        try:
            bootstrap.log(bootstrap.ensure())
            r = tool_loader.discover([], "system")
            print(f"[tools] discovered {r['found']} tool(s): {len(r['added'])} new, {len(r['changed'])} changed "
                  f"(refused until accepted), {len(r['missing'])} missing, {len(r['errors'])} error(s)", flush=True)
            for e in r["errors"][:20]:
                print(f"[tools] {e['source']} {e['where']}: {e['error']}", flush=True)
        except Exception as e:  # noqa: BLE001  tools stay fail-closed; the failure is visible (adversarial audit H-5)
            print(f"[bootstrap] failed: {type(e).__name__}: {e}", flush=True)
            BOOT.update(ok=False, error=type(e).__name__)
            if bootstrap.production():  # an unset AGOS_ENV is production too (app/bootstrap.py)
                # A production process that could not prepare its tools directory or its integrity key does not
                # serve: uvicorn stops on a startup error, the container exits non-zero, and the deploy sees it.
                raise RuntimeError(f"bootstrap failed in production: {type(e).__name__}") from e
    try:  # the permanent tool manifest: store it and log what changed since the last start (app/tool_contract.py)
        from . import tool_contract
        tool_contract.snapshot()
    except Exception as e:  # noqa: BLE001  a manifest problem must not stop the service; it is visible in the log
        print(f"tool manifest snapshot failed: {type(e).__name__}: {e}", flush=True)
    yield
    for t in (mon, res, tgr, rev, ops, rqs, ret, warm):
        if t:
            t.cancel()
    # Shutdown (deploy/restart): record honestly that live runs were interrupted. If this process still
    # finishes a run before it is killed, the final save overwrites this snapshot.
    await shutdown_runs()


async def _warm_embedder():
    try:
        await memory.hybrid.embedder_async()
    except Exception as e:  # noqa: BLE001  embedder() degrades by itself; this only logs
        print(f"embedder warm-up failed: {type(e).__name__}", flush=True)


async def _effect_reviews_loop(every: float = 600):
    """Slots marked for review whose owner's request was never filed (stopped, or a full queue, in between)."""
    from . import tool_contract
    while True:
        try:
            n = await tool_contract.reconcile_effect_reviews()
            if n:
                print(f"effects: filed {n} owner review request(s) left unfiled", flush=True)
        except Exception as e:  # noqa: BLE001  ledger unavailable: the marks hold the slots; try again later
            print(f"effects review sweep failed: {type(e).__name__}", flush=True)
        await asyncio.sleep(every)


async def _run_journal_status(run_id: str):
    """(effective status, stored receipts) of a stored run for the receipts retention policy; None when unknown."""
    try:
        data = await store.load_checked(run_id)
    except Exception:  # noqa: BLE001  store unreachable: unknown, kept
        return None
    if not data:
        return None
    return store.effective_status(data, live=run_id in RUNS), data.get("receipts") or []


async def _receipts_retention_loop(every: float = 6 * 3600):
    """Run receipt journals past retention, of finished runs whose stored copy holds the same chain
    (app/receipts.py prune_run_journals). Never touches a live, resumable or unknown run; every deletion is receipted."""
    from . import receipts
    while True:
        try:
            if store.enabled():  # without the store, the journal is the only copy of a run's receipts: kept
                r = await receipts.prune_run_journals(_run_journal_status, live=set(RUNS))
                if r["deleted"] or r["errors"]:
                    print(f"receipts retention: deleted {len(r['deleted'])}, errors {r['errors'][:3]}", flush=True)
        except Exception as e:  # noqa: BLE001  the next round tries again
            print(f"receipts retention failed: {type(e).__name__}", flush=True)
        await asyncio.sleep(every)


async def _requests_recovery_loop(every: float = 60):
    """AGOS Requests a stopped process left approved/executing (app/approvals.py recover_stale): closed as failed
    (provably not sent) or in_doubt once their lease has passed, at startup and then every minute. Never resends."""
    from . import approvals
    while True:
        try:
            if approvals.enabled():
                for r in approvals.recover_stale():
                    print(f"requests: {r['id']} recovered as {r['status']} (process stopped mid-execution)", flush=True)
        except Exception as e:  # noqa: BLE001  requests file unreadable: the next round tries again
            print(f"requests recovery failed: {type(e).__name__}", flush=True)
        await asyncio.sleep(every)


async def _operations_loop(every: float = 60):
    """Hand-offs, OTP challenges and expiry notices (app/operations.py sweep_all)."""
    from . import operations
    while True:
        await asyncio.sleep(every)
        r = await operations.sweep_all()
        if r["errors"]:
            print(f"operations sweep: {r['errors']}", flush=True)


ENDED = ("done", "partial", "failed", "cancelled", "needs_input")  # not "interrupted"/"paused_*": those resume
STOP_NOTICE = {"failed": "توقفت المهمة بسبب خطأ", "paused_quota": "توقفت المهمة: بلغت حصة النموذج حدها",
               "paused_provider": "توقفت المهمة: مزود النموذج غير متاح"}


async def run_ended(run) -> dict:
    """A run stopped. If it ended for good, its hand-offs close and its task-scoped browser sessions are revoked.
    A stop because of an error or a limit is told to the owner (Telegram runs already hear it from the bot)."""
    out: dict = {}
    if run.status in ENDED:
        try:
            from . import browser_sessions
            out = await browser_sessions.close_for_run(run.id)
        except Exception as e:  # noqa: BLE001  operations store unavailable: the sweep expires them anyway
            out = {"error": type(e).__name__}
    if run.status in STOP_NOTICE and getattr(run, "source", "") != "telegram":
        from . import telegram
        telegram.notify_event(f"{STOP_NOTICE[run.status]} ({run.id[:8]}).", idem=f"run:{run.id}:{run.status}")
    return out


async def shutdown_runs(wait: float = 10):
    """Mark live runs interrupted, stop them, and save them as interrupted (never as user-cancelled)."""
    live = [r for r in RUNS.values() if r.status == "running"]
    for run in live:
        run.set_status("interrupted", "server shutdown (deploy/restart): stopped by the process, not the user")
    tasks = [TASKS[r.id] for r in live if r.id in TASKS]
    for t in tasks:
        t.cancel()
    if tasks:
        await asyncio.wait(tasks, timeout=wait)  # their own final save runs here
    for run in live:
        if run.saved is not True:
            await store.save({**run.full(), "owner": run.owner, "heartbeat_at": time.time()})


app = FastAPI(title="All-hand", version="3.1.0", lifespan=lifespan)
from . import auth as auth_api  # noqa: E402
app.include_router(auth_api.router)  # owner sign-in: Telegram ID + one-time code through the bot (app/auth.py)


@app.middleware("http")
async def _auth_gate(request: Request, call_next):
    denied = auth_api.gate(request)
    return denied if denied is not None else await call_next(request)


MAX_REQUEST_BYTES = 4 * 1024 * 1024  # above the largest route limit (WhatsApp webhook, 3 MB); every model is far below


class _BodyCap:
    """D-0059: no request body was bounded, so an anonymous POST /api/auth/request with a 60 MB body was read and
    parsed (about 60 MB of memory each) before any route or field limit ran. A declared Content-Length above the cap
    is refused at once; a chunked body is counted as it arrives and refused when it passes the cap."""

    def __init__(self, app_):
        self.app = app_

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        for k, v in scope.get("headers") or ():
            if k == b"content-length":
                try:
                    too_big = int(v) > MAX_REQUEST_BYTES
                except ValueError:
                    too_big = True
                if too_big:
                    return await self._refuse(send)
        state = {"seen": 0, "over": False, "replaced": False}

        async def capped():
            if state["over"]:
                return {"type": "http.disconnect"}
            msg = await receive()
            if msg.get("type") == "http.request":
                state["seen"] += len(msg.get("body") or b"")
                if state["seen"] > MAX_REQUEST_BYTES:  # nothing past the cap reaches the app; the reply becomes 413
                    state["over"] = True
                    return {"type": "http.disconnect"}
            return msg

        async def guarded_send(msg):
            if not state["over"]:
                return await send(msg)
            if not state["replaced"]:
                state["replaced"] = True
                await self._refuse(send)

        try:
            await self.app(scope, capped, guarded_send)
        except Exception:  # noqa: BLE001  a route that failed on the cut body: the answer is still 413
            if not state["over"]:
                raise
        if state["over"] and not state["replaced"]:
            state["replaced"] = True
            await self._refuse(send)

    @staticmethod
    async def _refuse(send):
        body = json.dumps({"detail": "الطلب أكبر من الحد المسموح."}, ensure_ascii=False).encode()
        await send({"type": "http.response.start", "status": 413,
                    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})


app.add_middleware(_BodyCap)


app.include_router(admin_api.router)  # owner API: vault, Google account, AGOS Mail (app/admin.py)
app.include_router(accounts_api.router)  # AGOS Operations: sites, accounts, secrets lifecycle (app/accounts.py)
app.include_router(browser_sessions_api.router)  # owner API: authorized browser sessions (app/browser_sessions.py)
from . import tool_admin  # noqa: E402
app.include_router(tool_admin.router)  # owner API: tool tiers and MCP servers (app/tool_admin.py)
app.include_router(exec_guard.router)  # owner API for code-execution tokens; 404 unless ALLOW_CODE_EXEC=1
from . import whatsapp as whatsapp_api  # noqa: E402
from . import telegram as telegram_api  # noqa: E402
app.include_router(telegram_api.router)  # the owner's Telegram bot: tasks, progress, questions, approvals (app/telegram.py)
app.include_router(whatsapp_api.router)  # WhatsApp Cloud API webhook + owner inbox (app/whatsapp.py)
RUNS: "OrderedDict[str, Run]" = OrderedDict()
TASKS: dict[str, asyncio.Task] = {}
STARTED = time.time()


class RunRequest(BaseModel):
    goal: str = Field(min_length=1, max_length=20000)
    provider: str = "free"  # free | byok | platform
    api_key: str | None = None
    model: str | None = None
    base_url: str | None = None
    access_code: str | None = None
    max_agents: int | None = Field(default=None, ge=1, le=500)
    memory_space: str | None = None  # private random id kept in the browser; None = no memory
    follow_up_of: str | None = None  # id of one of your finished runs: continue that conversation
    resume_from: str | None = None  # id of one of your stopped runs: reuse its plan and verified outputs
    scenario: bool = False  # test / hypothetical run: memory keeps it, but never as facts about the user
    approve_plan: bool = False  # show the plan and wait for the owner's approval before any agent works
    clarify: bool = True  # ask before planning when the request misses essentials (product, budget); see app/intake.py


class PlanDecision(BaseModel):
    action: str = Field(pattern="^(approve|reject)$")
    drop: list[str] = Field(default_factory=list, max_length=50)  # task ids to leave out
    note: str | None = Field(default=None, max_length=2000)  # an instruction every agent must follow


class Clarification(BaseModel):
    answers: dict[str, str] = Field(default_factory=dict, max_length=10)  # question key -> the owner's answer
    assume: bool = False  # continue without the missing details: the team chooses, justifies and labels assumptions


class MemoryEdit(BaseModel):
    content: str | None = Field(default=None, max_length=400)
    nature: str | None = None


_RUN_ID = re.compile(r"[0-9a-f]{12}")


def _owner(x_client_key: str | None) -> str:
    """Every run belongs to the browser that created it. The client keeps a random secret
    (X-Client-Key); the server keeps only its SHA-256, so nobody else can list or read the run."""
    if not memory.valid_space(x_client_key):
        raise HTTPException(400, "مطلوب ترويسة X-Client-Key صالحة.")
    return hashlib.sha256(x_client_key.encode()).hexdigest()


def _owns(data_owner: str | None, owner: str) -> bool:
    if not data_owner:
        return False
    return any(hmac.compare_digest(str(data_owner), o) for o in _owner_set(owner))


def _owner_set(owner: str) -> list[str]:
    """The owner and, for the signed-in owner, the browsers whose history was adopted at sign-in (app/auth.py)."""
    return [owner, *auth_api.aliases(owner)]


def _live(run_id: str, owner: str) -> Run:
    run = RUNS.get(run_id)
    if not run or not _owns(run.owner, owner):
        raise HTTPException(404, "غير موجود")  # same answer whether the run exists or not
    return run


RESUMABLE = {"interrupted", "failed", "partial", "cancelled", "paused_quota", "paused_provider"}
CONTEXT_CHARS = 8000  # how much of the previous answer a follow-up carries


async def _stored(run_id: str) -> dict | None:
    """A stored run, or None if there is no such run. A store that cannot be read is a 503, never a 404: "unknown"
    must not look like "missing" (a missing run may be started again; an unreadable one may not)."""
    try:
        return await store.load_checked(run_id)
    except store.Unreachable:
        raise HTTPException(503, "سجل المهام غير متاح الآن؛ تعذرت قراءة المهمة. حاول بعد قليل.") from None


async def _own_run(run_id: str, owner: str) -> dict:
    """Data of one of the caller's runs, live or stored. Same 404 for missing and foreign runs."""
    if run_id in RUNS:
        return _live(run_id, owner).full()
    if not _RUN_ID.fullmatch(run_id):
        raise HTTPException(404, "غير موجود")
    data = await _stored(run_id)
    if not data or not _owns(data.get("owner"), owner):
        raise HTTPException(404, "غير موجود")
    return {**data, "status": store.effective_status(data, live=False)}


def follow_up_context(prev: dict) -> str:
    """What a follow-up needs from the previous turn: the request, its status, and its answer
    (or, if it has no answer, the outputs of the subtasks that passed verification)."""
    answer = (prev.get("result") or "").strip()
    if not answer:
        answer = "\n\n".join(f"### {t.get('title')}\n{t.get('output')}" for t in (prev.get("tasks") or {}).values()
                              if t.get("status") == "done" and t.get("output"))
    note = {"done": "", "partial": " (اكتملت جزئيًا)", "failed": " (فشلت)", "cancelled": " (أوقفها المستخدم)",
            "interrupted": " (انقطعت قبل اكتمالها)", "paused_quota": " (متوقفة مؤقتًا: نفدت حصة النموذج)",
            "paused_provider": " (متوقفة مؤقتًا: المزود غير متاح)"}.get(prev.get("status"), "")
    if (prev.get("verdict") or {}).get("draft"):
        note += " — نتيجتها مسودة لم يتحقق منها المدقق، فلا تعامل أرقامها كحقائق"
    if len(answer) > CONTEXT_CHARS:
        answer = answer[:CONTEXT_CHARS] + "\n\n[... اختُصرت بقية النتيجة السابقة]"
    return (f"سياق المحادثة السابقة (هذا طلب متابعة للمهمة {prev.get('id')}{note}):\n"
            f"الطلب السابق: {prev.get('goal')}\n\nالنتيجة السابقة:\n{answer or '(لا توجد نتيجة)'}")


def known_rejected(prev: dict) -> dict:
    """Figures the previous run's own final check proved wrong: implausible values anywhere they appear,
    wrong totals and equation results where they are stated as such."""
    v = prev.get("verdict") or {}
    totals = [float(e["stated"]) for e in v.get("arithmetic") or [] if isinstance(e.get("stated"), (int, float))]
    values = []
    for i in v.get("plausibility") or []:
        if i.get("severity") == "error":
            values += [float(x) for x in i.get("values") or [] if isinstance(x, (int, float))]
    return {"values": values[:30], "totals": totals[:30]}


async def _resumable(run_id: str, owner: str) -> dict:
    """Stored data of the caller's own stopped run."""
    data = await _own_run(run_id, owner)
    if data.get("status") == "running":
        raise HTTPException(409, "هذه المهمة ما زالت تعمل.")
    if data.get("status") not in RESUMABLE:
        raise HTTPException(409, "لا يمكن استكمال مهمة اكتملت أو ما زالت تعمل.")
    return data


def _running(owner: str | None = None) -> int:
    return sum(1 for r in RUNS.values() if r.status == "running" and (owner is None or r.owner == owner))


_QUOTA: dict[str, str] = {}  # run id -> the caller the per-owner cap counts it against (report 9, L-2)


def _quota_key(request: Request) -> str:
    """Report 9, L-2: the per-owner cap was keyed on X-Client-Key, which the caller chooses, so rotating the header
    lifted it. The cap now also counts the caller the server can tell apart: the signed-in owner (one key for every
    device) or, without a session, the client's network (IPv6 /64, IPv4 /24)."""
    if auth_api.enabled() and auth_api.session_ok(request):
        return "session"
    return "net:" + auth_api._net(admin_api._ip(request))


def _running_quota(key: str) -> int:
    for rid in [k for k in _QUOTA if k not in RUNS]:
        _QUOTA.pop(rid, None)
    return sum(1 for rid, k in _QUOTA.items() if k == key and RUNS[rid].status == "running")


async def _memory_status() -> dict:
    try:
        await memory.hybrid.HYBRID.ready()
    except Exception:  # noqa: BLE001  health must answer
        pass
    return {"hybrid": memory.hybrid.HYBRID.status()}


PUBLIC_HEALTH_KEYS = ("status",)
# The start-up bootstrap (tools directory, integrity key, discovery). A failure outside production keeps the process
# up for diagnosis, but /health and /ready answer 503 "degraded" instead of "ok" (adversarial audit 2026-12-29, H-5:
# "[bootstrap] failed" then a healthy /health). In production the failure stops the start (lifespan).
BOOT: dict = {"ok": True, "error": ""}


@app.get("/health")
async def health():
    """Public liveness (load balancers, uptime checks, deploy scripts): the minimum, nothing else. No run ids, no
    provider or search errors, no counts, no vault or ledger state, no configuration: those were public before
    (audit B-2) and are now behind the owner's authentication at /api/admin/health. 503 "degraded" when the start-up
    bootstrap failed (BOOT); the reason is in the log and the owner's diagnostics only."""
    if not BOOT["ok"]:
        return JSONResponse({"status": "degraded"}, status_code=503)
    return {"status": "ok"}


@app.get("/ready")
async def ready():
    """Public readiness (deploy gate, load balancer): 200 only when runs can be recorded durably now
    (store.readiness: a configured durable store that answers a read, accepts a probe write that reads back, and
    whose run saves are not failing). 503 otherwise.
    Liveness stays /health. The minimum, like /health: the reasons are owner diagnostics (/api/admin/health)."""
    if not BOOT["ok"]:
        return JSONResponse({"status": "not_ready"}, status_code=503)
    r = await store.readiness()
    return JSONResponse({"status": "ready" if r["ready"] else "not_ready"}, status_code=200 if r["ready"] else 503)


def build_info() -> dict:
    """The commit this image was built from (Dockerfile ARG AGOS_BUILD_COMMIT; audit B-3: the deployed version must
    be verifiable by content, not assumed)."""
    c = os.environ.get("AGOS_BUILD_COMMIT", "").strip()
    return {"commit": c if re.fullmatch(r"[0-9a-f]{7,40}", c) else "unknown",
            "built_at": os.environ.get("AGOS_BUILD_TIME", "").strip()[:32] or "unknown"}


@app.get("/api/admin/health")
async def health_details(request: Request, x_admin_code: str | None = Header(default=None)):
    """Detailed diagnostics for the owner only (Telegram owner session or X-Admin-Code, admin.require_admin: the same
    gate, rate limit and lockout as every admin route). Never public."""
    admin_api.require_admin(request, x_admin_code)
    return await _health_details()


@app.post("/api/admin/fleet")
async def fleet_run(request: Request, models: bool = True, x_admin_code: str | None = Header(default=None)):
    """AGOS as coordinator: run every open-source part at once (services, libraries, search sources, the 200 jellykit
    tools, the local models) and report each one. Owner only; spends no paid model and no free-model quota."""
    admin_api.require_admin(request, x_admin_code)
    from . import fleet
    return await fleet.run_all(include_models=models)


@app.get("/api/admin/fleet")
async def fleet_last(request: Request, x_admin_code: str | None = Header(default=None)):
    admin_api.require_admin(request, x_admin_code)
    from . import fleet
    return fleet.LAST or {"total": 0, "parts": [], "groups": {}}


async def _health_details() -> dict:
    from . import bootstrap as _bs
    return {"status": "ok" if BOOT["ok"] else "degraded", "bootstrap": dict(BOOT), "build": build_info(),
            # review 2026-12-29: an unset AGOS_ENV is production; "explicit": false means the deploy file forgot it
            "environment": {"production": _bs.production(), "explicit": _bs.env_explicit()},
            "uptime_s": round(time.time() - STARTED), "runs_live": _running(),
            "history": "supabase" if store.enabled() else "memory",
            "durability": await store.readiness(),  # run store: backend, ready, reasons, write/read failure counts
            "telegram_state": telegram_api.tg_state.health(),  # backend (postgres | sqlite) and why; no secrets
            "memory": await _memory_status(),  # hybrid memory: backend, embedder, graph/vector on, counters; no content
            "search": {k: v for k, v in tools.STATS.items()},  # counters and the last provider error (no secrets)
            "providers": tools.registry.health(),
            "models": providers.status(), "auto_resume": _resumer_status(),  # the free-first model router: configured providers, paid rule (no secrets)
            "model_holds": llm_holds(),  # provider base URL -> {kind, until}: calls refused locally, not sent  # per provider: breaker state, requests, results, errors
            "research": {"manager": research_manager.ENABLED, "relevance_gate": research_relevance.VERSION, "documents": documents.available(),
                         "document_stats": dict(documents.STATS), "budget": asdict(research_manager.Budget()),
                         "browser_worker": browser.status()},
            "sandbox": await _sandbox_status(), "vault": vault.status(), "approvals": approvals.status(),
            "telegram": telegram_api.status(),
            "whatsapp": whatsapp_api.status(),
            "monitor": _monitor_status(), "admin": len(os.environ.get("AGOS_ADMIN_CODE", "")) >= 16,
            "exec_guard": exec_guard.status(), "effects": await _effects_health(),
            "tool_usage_log": {**tool_contract.USAGE_STATE, "ready": tool_contract.audit_ready() or "ok"}}  # lines not written durably; calls refused for no log


async def _effects_health() -> dict:
    from . import effects
    try:
        return effects.health()
    except Exception as e:  # noqa: BLE001  health must answer
        return {"error": type(e).__name__}


def _resumer_status() -> dict:
    from . import resumer
    return resumer.status()


def _monitor_status() -> dict:
    from . import monitor
    st = monitor.status()
    return {"enabled": os.environ.get("AGOS_MONITOR") == "1", **st}


async def _sandbox_status() -> dict:
    from . import sandbox
    return await sandbox.status()


@app.get("/api/roles")
async def roles():
    return [{"id": r.id, "name": r.name, "mission": r.mission, "tools": list(r.tools)} for r in ROLES.values()]


_CODE_FAILS: dict[str, list[float]] = {}  # ip -> recent wrong access codes


@app.post("/api/runs", status_code=202)
async def create_run(req: RunRequest, request: Request, x_client_key: str | None = Header(default=None),
                     x_exec_token: str | None = Header(default=None), x_admin_code: str | None = Header(default=None)):
    owner = _owner(x_client_key)
    from . import sensitive
    if sensitive.detect(req.goal):  # a password or key in a goal would reach the model, the history and the logs
        raise HTTPException(422, {"code": "goal_has_secret", "message":
                                  "يبدو أن نص المهمة يحوي كلمة مرور أو مفتاحًا. لم تبدأ المهمة ولم يُحفظ النص. "
                                  "احفظ السر من «عمليات AGOS» ثم اكتب المهمة دونه، وسيستخدم AGOS الحساب المحفوظ."})
    quota = _quota_key(request)
    # D-0052: the caps were checked here and the run entered RUNS/_QUOTA only after several awaits, so requests sent
    # together all passed. A slot is reserved now, before the first await, and released once the run is registered.
    pend = list(_PENDING.values())
    if _running() + len(pend) >= MAX_CONCURRENT_RUNS:
        raise HTTPException(429, "الخادم مشغول بمهام أخرى، حاول بعد قليل.")
    if _running(owner) + sum(o == owner for o, _ in pend) >= MAX_RUNS_PER_OWNER or \
            _running_quota(quota) + sum(q == quota for _, q in pend) >= MAX_RUNS_PER_OWNER:
        # audit 2026-12-27 M-5: one caller cannot hold every slot; report 9, L-2: nor by rotating X-Client-Key
        raise HTTPException(429, f"لديك {MAX_RUNS_PER_OWNER} مهام قيد العمل؛ انتظر حتى تنتهي إحداها.")
    slot = object()
    _PENDING[slot] = (owner, quota)
    try:
        return await _create_run(req, request, owner, quota, x_exec_token, x_admin_code)
    finally:
        _PENDING.pop(slot, None)


_PENDING: dict[object, tuple[str, str]] = {}  # D-0052: admitted requests whose run is not in RUNS yet -> (owner, quota)


async def _create_run(req: RunRequest, request: Request, owner: str, quota: str, x_exec_token, x_admin_code):
    gated = (req.provider or "").lower() in ("platform", "auto")
    ip, now = admin_api._ip(request), time.time()
    if gated:  # the access code unlocks the owner's models: a guessing loop is stopped, like the admin code
        fails = [t for t in _CODE_FAILS.get(ip, []) if now - t < admin_api.FAIL_WINDOW]
        _CODE_FAILS[ip] = fails
        if len(fails) >= admin_api.FAIL_MAX:
            raise HTTPException(429, "محاولات خاطئة كثيرة لرمز الوصول. حاول بعد 15 دقيقة.")
    if gated and not req.access_code and auth_api.enabled() and auth_api.session_ok(request):
        req.access_code = os.environ.get("APP_ACCESS_CODE") or os.environ.get("AGOS_API_KEY")  # signed in = the owner
    try:
        cfg = resolve_config(req.provider, req.api_key, req.model, req.base_url, req.access_code)
    except LLMError as e:
        if gated and "رمز الوصول" in str(e):
            _CODE_FAILS.setdefault(ip, []).append(now)
        raise HTTPException(400, str(e)) from e
    if req.memory_space is not None and not memory.valid_space(req.memory_space):
        raise HTTPException(400, "معرّف مساحة الذاكرة غير صالح.")
    if req.resume_from and req.follow_up_of:
        raise HTTPException(400, "اختر الاستكمال أو المتابعة، لا الاثنين.")
    prior = await _resumable(req.resume_from, owner) if req.resume_from else None
    prev = await _own_run(req.follow_up_of, owner) if req.follow_up_of else None
    if prev and prev.get("status") == "running":
        raise HTTPException(409, "انتظر حتى تنتهي المهمة السابقة ثم تابع.")
    # ALLOW_CODE_EXEC=1 no longer opens code execution to everyone: it needs the owner or an owner-issued token
    ident = exec_guard.identify(request, "platform" if getattr(cfg, "owner", False) else cfg.provider, x_exec_token, x_admin_code) if exec_guard.active() else None
    try:
        run = await launch(req, owner, cfg, ident=ident, prior=prior, prev=prev, source="web")
        _QUOTA[run.id] = quota
    except ContinuationTaken:
        latest = await store.load(req.resume_from) or {}
        raise HTTPException(409, f"هذه المهمة تُستكمل بالفعل في {latest.get('resumed_by') or 'مهمة أخرى'}.") from None
    return {"id": run.id, "status": run.status}


async def launch(req: RunRequest, owner: str, cfg, ident=None, prior: dict | None = None, prev: dict | None = None,
                 source: str = "web", llm_factory=None, run_id: str | None = None, gate=None, on_start=None) -> Run:
    """Start a run and return it. One entry point for every channel (web, Telegram, the auto-resumer), so a run
    started from the phone or resumed by the server is the same run, with the same owner, history and checks.
    `run_id`: a caller-chosen id (Telegram derives it from the update, so a re-processed update names the same run).
    `gate`: async (run) -> bool, awaited inside the run's task before its first save and before any step; False means
    "already started elsewhere / cannot be recorded": the run is dropped without saving or executing anything.
    `on_start`: async (run, saved) -> bool, awaited after the first save and before the first step (Telegram records
    there that the run began executing); False: the run is dropped before executing anything."""
    owner_level = bool(getattr(cfg, "owner", cfg.provider == "platform"))  # platform key or the owner's router
    cap = 500 if owner_level else {"free": 25}.get(cfg.provider, DEFAULT_MAX_AGENTS)
    run = Run(goal=prior["goal"] if prior else req.goal.strip(), llm_public=cfg.public(), max_agents=min(req.max_agents or cap, cap),
              can_exec=owner_level or ident is not None,
              memory_space=req.memory_space, owner=owner, clarify=req.clarify,
              # a resumed run reuses its plan without asking again, unless that plan was waiting for the owner's
              # approval when the run stopped (restart): then the approval is still required
              # (a saved rejection or timeout is not an approval: that plan is asked again, never run)
              approve_plan=(req.approve_plan and not prior) or bool(
                  prior and prior.get("approve_plan")
                  and (prior.get("plan_decision") or {}).get("action") != "approve"),
              scenario=req.scenario or any(bool(d and d.get("scenario")) for d in (prior, prev)))  # tests stay tests
    if run_id:
        run.id = run_id
    # smart routing (app/router.py): a run is the AI route; a hybrid decision holds the planner to research first
    run.route = (prior.get("route_decision") if prior else None) or await asyncio.to_thread(router.decide, run.goal, "ai")
    run.chain = (prior.get("chain") or prior.get("id")) if prior else run.id  # the side-effect ledger key (app/effects.py)
    if prior and gate is None and not await store.claim_continuation(prior["id"], run.id):
        raise ContinuationTaken(prior["id"])  # another run already continues it: nothing starts, nothing is saved
    if prior:  # resume keeps the conversation it belonged to
        run.resumed_from = prior.get("id")  # saved owner answers/decisions of that run apply here (app/telegram.py)
        run.follow_up_of, run.thread_id, run.context = prior.get("follow_up_of"), prior.get("thread_id"), prior.get("context") or ""
        run.goal_checks = prior.get("goal_checks")
        run.prior_check = prior.get("prior_check")
        run.delta = prior.get("delta")
        run.brief = prior.get("brief")  # an unanswered intake question is asked again; an answered one is not
    elif prev:
        run.follow_up_of = prev["id"]
        run.thread_id = prev.get("thread_id") or prev["id"]
        run.context = follow_up_context(prev)
        run.research_reuse = prev.get("research_state")  # read evidence stays valid; same owner (checked above)
        kr = known_rejected(prev)
        run.prior_check = {"from": prev["id"], "known_rejected": kr["values"], "known_rejected_totals": kr["totals"],
                           "prev_figures": (prev.get("verdict") or {}).get("figures_checked")}
        change = assumptions.budget_change(run.goal)
        if change and any(not t.get("parent") and t.get("output") for t in (prev.get("tasks") or {}).values()):
            # only the budget changes: keep plan, research and independent results; recompute what depends on it
            run.delta = {"from": prev["id"], "change": change, "old": assumptions.prior_budget(prev)}
            run._base = prev
            run.research_reuse = None
    RUNS[run.id] = run
    while len(RUNS) > MAX_LIVE:
        old_id, old = next(iter(RUNS.items()))
        if old.status == "running":
            break
        RUNS.pop(old_id)

    # Durability (audit F4): every run is saved, or it does not run. Only the test suite's explicit ephemeral mode
    # (store.ephemeral_allowed) runs without a store: saves are still attempted (tests observe them) but their
    # failure is tolerated there, as before; the run's `saved` stays None (not recorded), never True.
    durable = store.mode() != "ephemeral"
    fails = [0]  # consecutive failed saves of this run

    async def persist(final: bool = False) -> bool:
        if llm_ref and hasattr(getattr(llm_ref[0], "usage", None), "as_dict"):
            run.usage = llm_ref[0].usage.as_dict()  # every save carries the consumption so far, not only the last one
            if isinstance(llm_ref[0], providers.RouterLLM) and llm_ref[0].chain is not None:
                run.llm_public = {**llm_ref[0].router.public(), "active": llm_ref[0].router.model}
        try:
            ok = await store.save({**run.full(), "owner": run.owner, "heartbeat_at": time.time()})
        except Exception:  # noqa: BLE001  a save that raised is a failed save, never a silent success
            store.mark_unsaved(run.id)
            ok = False
        fails[0] = 0 if ok else fails[0] + 1
        # Between a failed save and the next good one, external side effects of this run are refused at the tool
        # contract (store.effects_blocked, review 580-M3); a run that lost its row to another writer stops at once.
        if durable and not ok and not final and run.status == "running" and (
                fails[0] >= store.FAIL_LIMIT or run.id in store.conflicted()):
            await suspend()
        return ok

    async def suspend():
        """FAIL_LIMIT saves in a row failed: the run stops (resumable from its last saved checkpoint) instead of
        working on a state nobody can recover. Explicit reason; never shown as finished."""
        why = (f"durable store unavailable: {fails[0]} consecutive saves failed "
               f"({store.STATE.get('last_write_error') or 'unknown'}); suspended, resumable from the last saved state")
        if run.id in store.conflicted():
            why = ("stale writer: another writer saved this run since this process last did "
                   f"({store.STATE.get('last_conflict') or 'unknown'}); stopped here without overwriting it")
        run.set_status("interrupted", why)
        await run.emit("run_suspended", {"reason": "persistence_failed", "failures": fails[0],
                                         "error": store.STATE.get("last_write_error") or ""})
        t = TASKS.get(run.id)
        if t is not None and not t.done():
            t.cancel()  # the orchestrator stops at its next step and records "interrupted" (not cancelled)

    async def first_save() -> bool:
        for attempt in range(store.FAIL_LIMIT):
            if await persist(final=True):  # final=True: retried here, not a reason to suspend
                return True
            await asyncio.sleep(store.RETRY_DELAY * (attempt + 1))
        return False

    async def heartbeat():
        while run.status == "running":
            await asyncio.sleep(store.HEARTBEAT)
            if run.status == "running":
                await persist()

    llm_ref: list = []

    async def go():
        from . import sandbox
        if gate is not None:
            try:
                ok = await gate(run)
            except Exception:  # noqa: BLE001 - an unrecordable start is not a start
                ok = False
            if not ok:
                if RUNS.get(run.id) is run:
                    RUNS.pop(run.id)
                TASKS.pop(run.id, None)
                return
            if prior and not await store.claim_continuation(prior["id"], run.id):
                if RUNS.get(run.id) is run:  # gated (Telegram): continued elsewhere meanwhile, drop like a refused gate
                    RUNS.pop(run.id)
                TASKS.pop(run.id, None)
                return
            started_hooks()
        sandbox.WORKSPACE.set(sandbox.workspace_for(run.id))  # every tool call of this run uses its own workspace
        from . import effects
        effects.start(run.chain)  # external actions of this run are recorded under its chain (at most once)
        exec_guard.IDENTITY.set(ident)  # who the run's code execution is charged to (None: no code tools)
        from . import approvals
        approvals.RUN_ID.set(run.id)  # requests filed by this run's agents carry its id
        use = cfg if llm_factory else providers.with_local_fallback(cfg)  # public free provider: server's model behind it
        llm = llm_factory(use) if llm_factory else (
            providers.RouterLLM(use) if isinstance(use, providers.RouterConfig) else LLM(use))
        llm_ref.append(llm)
        if isinstance(llm, providers.RouterLLM):  # a provider switch is part of the run's record
            async def switched(sw: dict):
                run.llm_public = {**llm.router.public(), "active": sw["to"]}
                await run.emit("provider_switched", sw)
            llm.on_switch = switched
        if prior and hasattr(getattr(llm, "usage", None), "load"):  # a resumed run continues the count of the run it resumes
            llm.usage.load(prior.get("usage"))
        beat = None
        try:
            store.begin_writer(run.id)  # this launch reads the stored rev before its first write (580-M2)
            saved = await first_save() if durable else await persist()  # in history (detectable as interrupted) at once
            if durable and not saved:  # fail closed: a run that cannot be recorded does not execute anything
                run.saved = False
                run.error = "durable_store_unavailable"
                run.finished_at = time.time()
                run.set_status("failed", "not started: the run could not be saved to the durable run store "
                               f"({store.STATE.get('last_write_error') or 'unknown'}); nothing was executed")
                await run.emit("run_refused", {"reason": "persistence_failed",
                                               "error": store.STATE.get("last_write_error") or ""})
                await run.emit("run_finished", {"status": run.status, "usage": run.usage,
                                                "agents_spawned": run.agents_spawned, "saved": False})
                await run_ended(run)
                return
            if on_start is not None:  # the caller records "executing" durably first; if it cannot, nothing executes
                try:
                    go_on = await on_start(run, saved)
                except Exception:  # noqa: BLE001
                    go_on = False
                if not go_on:
                    if RUNS.get(run.id) is run:
                        RUNS.pop(run.id)
                    return
            beat = asyncio.create_task(heartbeat()) if durable else None
            await Orchestrator(run, llm, persist=persist if durable else None, prior=prior).execute()
            await run_ended(run)
        finally:
            if beat:
                beat.cancel()
            await llm.close()
            TASKS.pop(run.id, None)

    run.source = source
    if prior and source == "auto_resume":
        run.auto_resumes = int(prior.get("auto_resumes") or 0) + 1

    def started_hooks():  # (the stopped run already points to this one: claim_continuation, before any step)
        for hook in list(LAUNCH_HOOKS):
            try:
                hook(run, source)
            except Exception:  # noqa: BLE001 - a channel's hook must never stop a run from starting
                pass
    if gate is None:  # gated runs tell the hooks only once the gate let them start
        started_hooks()
    TASKS[run.id] = asyncio.create_task(go())
    return run


LAUNCH_HOOKS: list = [telegram_api.on_launch]  # callables(run, source) told about every new run
approvals.HOOKS.append(telegram_api.on_request)


class ContinuationTaken(RuntimeError):
    """The stopped run is already continued by another run (claim_continuation lost)."""


@app.get("/api/runs")
async def list_runs(x_client_key: str | None = Header(default=None)):
    """The owner's runs: live ones from this process plus stored history (so a restart loses nothing)."""
    owner = _owner(x_client_key)
    live = {r.id: r.summary() for r in reversed(RUNS.values()) if _owns(r.owner, owner)}
    stored = await store.list_for_owner(owner)
    for alias in auth_api.aliases(owner):
        more = await store.list_for_owner(alias)
        if stored is not None and more:
            stored = stored + more
    runs = dict(live)
    for row in stored or []:
        if row["id"] not in runs:
            row["status"] = store.effective_status(row, live=False)
            runs[row["id"]] = {k: v for k, v in row.items() if k != "heartbeat_at"}
    out = sorted(runs.values(), key=lambda r: -(float(r.get("created_at") or 0)))
    hist = "unavailable" if stored is None else ("supabase" if store.enabled() else "memory")
    return JSONResponse(out, headers={"X-History": hist})


@app.get("/api/runs/{run_id}")
async def get_run(run_id: str, x_client_key: str | None = Header(default=None)):
    owner = _owner(x_client_key)
    if run_id in RUNS:
        return _live(run_id, owner).full()
    if not _RUN_ID.fullmatch(run_id):
        raise HTTPException(404, "غير موجود")
    data = await _stored(run_id)
    if not data or not _owns(data.get("owner"), owner):  # rows saved before ownership have no owner: private
        raise HTTPException(404, "غير موجود")
    data.pop("owner", None)
    data["status"] = store.effective_status(data, live=False)
    data.pop("heartbeat_at", None)
    data.pop("deliverable", None)  # the file itself is served by /export; its record (size, checksum) stays
    return data


@app.get("/api/runs/{run_id}/export")
async def export_run(run_id: str, format: str = "md", x_client_key: str | None = Header(default=None)):
    """The run's final file (only the owner; same 404 otherwise). The delivered file is served as stored when its
    checksum still matches; a run without one (stopped before delivery) gets a report rebuilt from its saved data.
    `format` = md | docx | xlsx | pptx | pdf | csv: the same report converted, and opened again before it is served."""
    from . import formats
    fmt = (format or "md").lower()
    if fmt not in formats.FORMATS:
        raise HTTPException(400, "صيغة غير مدعومة. المتاح: " + "، ".join(formats.FORMATS))
    data = await _own_run(run_id, _owner(x_client_key))
    data.pop("owner", None)
    rec = next((f for f in data.get("files") or [] if f.get("verified")), None)
    stored = data.get("deliverable") or ""
    if rec and report_mod.verify_file(rec, stored, []):
        body, source, name = stored, "stored", rec["name"]
    else:
        body, source, name = export.to_markdown(data), "rebuilt", f"all-hand-{run_id}.md"
    if fmt == "md":
        return Response(body, media_type="text/markdown; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{name}"', "X-AGOS-File": source,
                                 "X-AGOS-File-SHA256": hashlib.sha256(body.encode("utf-8")).hexdigest()})
    try:
        blob, info = await asyncio.to_thread(formats.build, fmt, body, formats.title_of(body, data.get("goal") or run_id))
    except formats.FormatError as e:
        msg = {"pdf_font_missing": "صيغة PDF غير متاحة على هذا الخادم (لا يوجد خط عربي مثبت).",
               "no_tables": "لا توجد جداول في هذا التقرير لتصديرها CSV."}.get(str(e), "تعذر إنشاء الملف بهذه الصيغة.")
        raise HTTPException(409 if str(e) in ("pdf_font_missing", "no_tables") else 500, msg) from e
    stem = re.sub(r"\.md$", "", name) or f"all-hand-{run_id}"
    return Response(blob, media_type=formats.FORMATS[fmt],
                    headers={"Content-Disposition": f'attachment; filename="{stem}.{fmt}"', "X-AGOS-File": source,
                             "X-AGOS-File-Check": json.dumps(info, ensure_ascii=True)[:200],
                             "X-AGOS-File-SHA256": hashlib.sha256(blob).hexdigest()})


@app.get("/api/formats")
async def export_formats():
    from . import formats
    return {"formats": formats.available()}


@app.get("/api/runs/{run_id}/evidence")
async def run_evidence(run_id: str, x_client_key: str | None = Header(default=None)):
    """The run's evidence ledger, rebuilt from its recorded tool results (only the owner; same 404 otherwise):
    each URL with the furthest stage it really reached (discovered, opened, extracted, relevant, cited),
    who found it, failure reasons, page dates and table counts."""
    data = await _own_run(run_id, _owner(x_client_key))
    led = evidence.build(data.get("events") or [], data.get("result") or "")
    st = data.get("research_state") or {}
    if st:  # what the research manager planned and how each facet ended, and the quality gate's verdict
        led["research"] = {"facets": st.get("facets"), "subject": st.get("subject"), "country": st.get("country"),
                           "status": st.get("status"), "used": st.get("used"), "budget": st.get("budget"),
                           "rounds": st.get("rounds"), "searches": st.get("searches"), "conflicts": st.get("conflicts"),
                           "readings": [{k: r.get(k) for k in ("id", "url", "title", "publisher", "published", "facets", "method",
                                                                "kind", "completeness", "pages", "tables_total", "figures", "class",
                                                                "useful", "label", "from_previous")}
                                        | {"relevance": {f: {k: v.get(k) for k in ("label", "label_ar", "reasons", "usable", "unproven")}
                                                         for f, v in (r.get("relevance") or {}).items()}}
                                        for r in (st.get("readings") or {}).values()],
                           "failed": list((st.get("failed") or {}).values())}
        led["gate"] = data.get("research_gate")
    return led


@app.post("/api/runs/{run_id}/plan")
async def decide_plan(run_id: str, d: PlanDecision, x_client_key: str | None = Header(default=None)):
    """The owner approves (optionally dropping tasks and adding a note) or rejects a plan that is waiting."""
    run = _live(run_id, _owner(x_client_key))
    if run.awaiting != "plan" or not run._decision or run._decision.is_set():
        raise HTTPException(409, "لا توجد خطة تنتظر قرارك في هذه المهمة.")
    root = {t["id"] for t in run.tasks.values() if not t.get("parent")}
    drop = [x for x in d.drop if x in root]
    if d.action == "approve" and len(drop) >= len(root):
        raise HTTPException(400, "لا يمكن اعتماد خطة بلا مهام؛ ارفضها بدلًا من ذلك.")
    run.plan_decision = {"action": d.action, "dropped": drop, "note": (d.note or "").strip() or None, "at": time.time()}
    run._decision.set()
    return {"ok": True, "decision": run.plan_decision}


@app.post("/api/runs/{run_id}/clarify")
async def clarify_run(run_id: str, c: Clarification, x_client_key: str | None = Header(default=None)):
    """The owner answers the intake questions, or chooses to continue with labelled assumptions."""
    run = _live(run_id, _owner(x_client_key))
    if run.awaiting != "clarification" or not run._decision or run._decision.is_set():
        raise HTTPException(409, "لا توجد أسئلة تنتظر إجابتك في هذه المهمة.")
    answers = {k: v.strip() for k, v in c.answers.items() if k in intake.QUESTIONS and v and v.strip()}
    if any(len(v) > 300 for v in answers.values()):
        raise HTTPException(400, "الإجابة طويلة؛ 300 حرف لكل سؤال كحد أقصى.")
    missing = [k for k in (run.brief or {}).get("blocking") or [] if k not in answers]
    if missing and not c.assume:
        raise HTTPException(400, "أجب عن: " + "، ".join(intake.LABEL[k] for k in missing) + "، أو اختر المتابعة بافتراضات.")
    run.clarification = {"action": "answer", "answers": answers, "assume": c.assume, "at": time.time()}
    run._decision.set()
    return {"ok": True}


class OwnerAnswer(BaseModel):
    qid: str = Field(min_length=4, max_length=16)
    text: str = Field(min_length=1, max_length=2000)


@app.post("/api/runs/{run_id}/answer")
async def answer_run(run_id: str, a: OwnerAnswer, x_client_key: str | None = Header(default=None)):
    """The owner answers an agent's question (ask_owner) from the web page instead of Telegram."""
    owner = _owner(x_client_key)
    _live(run_id, owner)
    await telegram_api.answer_from_web(run_id, a.qid, owner, a.text.strip())  # saved durably before the agent wakes
    return {"ok": True}


@app.post("/api/runs/{run_id}/cancel")
async def cancel_run(run_id: str, x_client_key: str | None = Header(default=None)):
    _live(run_id, _owner(x_client_key))
    t = TASKS.get(run_id)
    if not t:
        raise HTTPException(404, "لا توجد مهمة جارية بهذا المعرف")
    t.cancel()
    return {"ok": True}


@app.get("/api/runs/{run_id}/events")
async def stream(run_id: str, request: Request, after: int = -1, x_client_key: str | None = Header(default=None)):
    run = _live(run_id, _owner(x_client_key))

    async def gen():
        q = run.subscribe()
        try:
            for ev in list(run.events):
                if ev["seq"] > after:
                    yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
            last = run.events[-1]["seq"] if run.events else -1
            while run.status == "running" or not q.empty():
                if await request.is_disconnected():
                    return
                try:
                    ev = await asyncio.wait_for(q.get(), timeout=15)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                if ev["seq"] > last:
                    last = ev["seq"]
                    yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
                if ev["type"] == "run_finished":
                    return
        finally:
            run.unsubscribe(q)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# Audit 2026-12-27 H-5: /api/search had no rate limit, and three long concurrent searches from one caller held the
# engine's three slots for everyone. Per caller (the owner key and the client address, both counted): a rate per
# minute and one search at a time per owner, SEARCH_PER_IP_ACTIVE per address. The tables are bounded.
SEARCH_PER_MIN = int(os.environ.get("AGOS_SEARCH_PER_MIN", "6"))
SEARCH_PER_IP_MIN = int(os.environ.get("AGOS_SEARCH_PER_IP_MIN", "12"))
SEARCH_PER_IP_ACTIVE = int(os.environ.get("AGOS_SEARCH_PER_IP_ACTIVE", "2"))
_SEARCH_RATE: dict[str, list[float]] = {}
_SEARCH_ACTIVE: dict[str, int] = {}


def _search_admit(owner: str, ip: str) -> None:
    now = time.time()
    if len(_SEARCH_RATE) > 4096:
        for k in [k for k, v in _SEARCH_RATE.items() if not v or now - v[-1] > 60]:
            _SEARCH_RATE.pop(k, None)
    o = [t for t in _SEARCH_RATE.get("o:" + owner, []) if now - t < 60]
    i = [t for t in _SEARCH_RATE.get("i:" + ip, []) if now - t < 60]
    if len(o) >= SEARCH_PER_MIN or len(i) >= SEARCH_PER_IP_MIN:
        raise HTTPException(429, "عمليات بحث كثيرة في دقيقة واحدة؛ انتظر قليلًا.")
    if _SEARCH_ACTIVE.get("o:" + owner, 0) >= 1 or _SEARCH_ACTIVE.get("i:" + ip, 0) >= SEARCH_PER_IP_ACTIVE:
        raise HTTPException(429, "لديك بحث آخر قيد العمل؛ انتظر حتى ينتهي.")
    _SEARCH_RATE["o:" + owner] = o + [now]
    _SEARCH_RATE["i:" + ip] = i + [now]
    for k in ("o:" + owner, "i:" + ip):
        _SEARCH_ACTIVE[k] = _SEARCH_ACTIVE.get(k, 0) + 1


def _search_release(owner: str, ip: str) -> None:
    for k in ("o:" + owner, "i:" + ip):
        n = _SEARCH_ACTIVE.get(k, 0) - 1
        if n > 0:
            _SEARCH_ACTIVE[k] = n
        else:
            _SEARCH_ACTIVE.pop(k, None)


class SearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=400)


@app.post("/api/search")
async def search(req: SearchRequest, request: Request, x_client_key: str | None = Header(default=None)):
    """AGOS Search (app/search_engine.py): an answer from pages really read, with no model. Streamed as server-sent
    events: plan, search, results, open, read, rank, github, answer, then done (or error)."""
    owner = _owner(x_client_key)
    from . import search_engine, sensitive
    if sensitive.detect(req.query):
        raise HTTPException(422, {"code": "goal_has_secret", "message": "يبدو أن نص البحث يحوي كلمة مرور أو مفتاحًا؛ لم يُرسل."})
    ip = admin_api._ip(request)
    _search_admit(owner, ip)
    q: asyncio.Queue = asyncio.Queue()

    async def emit(ev: dict):
        await q.put(ev)

    async def work():
        try:
            res = await search_engine.run(req.query, emit)
            search_engine.remember(owner, res)
            await q.put({"type": "done", "id": res["id"], "took_s": res["took_s"]})
        except Exception as e:  # noqa: BLE001 - the owner sees why; the server keeps running
            import logging  # noqa: PLC0415
            logging.getLogger("agos.search").exception("search failed")
            await q.put({"type": "error", "message": f"تعذر إكمال البحث: {type(e).__name__}"})
        finally:
            _search_release(owner, ip)

    task = asyncio.create_task(work())

    async def gen():
        try:
            while True:
                try:
                    ev = await asyncio.wait_for(q.get(), timeout=15)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                yield f"data: {json.dumps(ev, ensure_ascii=False, default=str)}\n\n"
                if ev["type"] in ("done", "error"):
                    return
        finally:
            if not task.done() and await request.is_disconnected():
                task.cancel()

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/search")
async def search_history(x_client_key: str | None = Header(default=None)):
    from . import search_engine
    return search_engine.history(_owner(x_client_key))


@app.get("/api/search/{sid}")
async def search_result(sid: str, x_client_key: str | None = Header(default=None)):
    from . import search_engine
    if not re.fullmatch(r"[0-9a-f]{12}", sid):
        raise HTTPException(404, "غير موجود.")
    res = search_engine.get(_owner(x_client_key), sid)
    if res is None:
        raise HTTPException(404, "انتهت صلاحية هذا البحث (يُحفظ آخر 40 بحثًا لكل مالك).")
    return res


# ------------------------------------------------------------------ smart routing and the Tools world
class RouteRequest(BaseModel):
    text: str = Field(min_length=1, max_length=20000)
    mode: str = Field(default="auto", pattern="^(auto|ai|tools)$")  # the user's routing setting


def _tools_identity(request: Request, x_exec_token: str | None, x_admin_code: str | None):
    """(can_exec, exec identity) of a Tools-world caller: the signed-in owner, the owner's admin code or an
    owner-issued execution token may run code; anyone else gets the read and compute tools only."""
    owner_session = auth_api.enabled() and auth_api.session_ok(request)
    ident = None
    if exec_guard.active():
        if owner_session:
            ident = exec_guard.Identity("owner", "owner")
        else:
            ident = exec_guard.identify(request, "tools", x_exec_token, x_admin_code)
    return bool(owner_session or ident is not None), ident


@app.post("/api/route")
async def route(req: RouteRequest, request: Request, x_exec_token: str | None = Header(default=None),
                x_admin_code: str | None = Header(default=None)):
    """The orchestrator's first decision (app/router.py): ai | tools | hybrid, why, and the tool plan. Deterministic,
    no model, no side effect; the client shows it and dispatches to /api/runs, /api/search or /api/tools/{name}."""
    # review 2026-12-29 M-2: the regexes are bounded now (worst case ~0.15 s for 20,000 characters) and run off the
    # event loop, so one long message cannot hold the single uvicorn worker's streams and other requests
    d = await asyncio.to_thread(router.decide, req.text, req.mode)
    can_exec, _ = _tools_identity(request, None, None)
    for step in d["tool_plan"]:
        step["available"] = step["tool"] != "run_python" or can_exec
    return d


@app.get("/api/tools")
async def tools_catalog(request: Request):
    can_exec, _ = _tools_identity(request, None, None)
    return {"can_exec": can_exec, "tools": toolbox.catalog(can_exec)}


class ToolCall(BaseModel):
    args: dict = Field(default_factory=dict)


@app.post("/api/tools/{name}")
async def tools_run(name: str, req: ToolCall, request: Request, x_client_key: str | None = Header(default=None),
                    x_exec_token: str | None = Header(default=None), x_admin_code: str | None = Header(default=None)):
    """One direct tool call (the Tools world) through the same registry gate agents use (app/toolbox.py)."""
    owner = _owner(x_client_key)
    if not re.fullmatch(r"[a-z][a-z0-9_]{1,63}|(?:local|oss|pip):[a-z0-9][a-z0-9_.-]{1,120}", name):
        raise HTTPException(404, "أداة غير معروفة.")
    from . import sensitive
    if sensitive.detect(json.dumps(req.args, ensure_ascii=False)):
        raise HTTPException(422, {"code": "goal_has_secret", "message": "يبدو أن المدخل يحوي كلمة مرور أو مفتاحًا؛ لم يُرسل."})
    if len(json.dumps(req.args, ensure_ascii=False)) > 40_000:
        raise HTTPException(413, "المدخل أكبر من الحد المسموح.")
    from .client_ip import client_ip
    # the key is chosen by the client, so the limit is also per address (audit H-4): a new key per call is no way out
    if not toolbox.rate_ok(owner) or not toolbox.rate_ok("ip:" + client_ip(request), limit=toolbox.IP_CALLS_PER_MINUTE):
        raise HTTPException(429, "استدعاءات كثيرة في دقيقة واحدة؛ انتظر قليلًا.")
    can_exec, ident = _tools_identity(request, x_exec_token, x_admin_code)
    return await toolbox.run(name, req.args, owner=owner, can_exec=can_exec, ident=ident)


@app.exception_handler(memory.MemoryUnavailable)
@app.exception_handler(httpx.HTTPError)
async def _memory_down(request: Request, exc: Exception):
    return JSONResponse({"detail": "تعذر الوصول إلى الذاكرة؛ لم يُنفذ الطلب. حاول لاحقًا."}, status_code=502)


def _space(x_memory_space: str | None) -> str:
    if not memory.valid_space(x_memory_space):
        raise HTTPException(400, "مطلوب ترويسة X-Memory-Space صالحة.")
    return x_memory_space


@app.get("/api/memory")
async def memory_list(x_memory_space: str | None = Header(default=None)):
    items = await memory.STORE.list(_space(x_memory_space))
    return {"count": len(items), "items": items}


@app.get("/api/memory/graph")
async def memory_graph(x_memory_space: str | None = Header(default=None)):
    """The space's knowledge graph: entities and typed edges (app/memory_hybrid.py)."""
    return await memory.hybrid.HYBRID.graph(memory.space_hash(_space(x_memory_space)))


@app.get("/api/memory/search")
async def memory_search(q: str, x_memory_space: str | None = Header(default=None)):
    """What recall would hand the planner for this text, and why each item came back (lexical / vector / graph)."""
    space = _space(x_memory_space)
    items = await memory.STORE.list(space)
    signals = await memory.hybrid.HYBRID.signals(memory.space_hash(space), q[:2000], items)
    return {"items": memory.recall(q[:2000], items, signals=signals), "hybrid": signals.get("_meta") or {},
            "status": memory.hybrid.HYBRID.status()}


@app.delete("/api/memory/{item_id}")
async def memory_delete(item_id: str, x_memory_space: str | None = Header(default=None)):
    return {"deleted": await memory.STORE.delete(_space(x_memory_space), [item_id])}


@app.patch("/api/memory/{item_id}")
async def memory_edit(item_id: str, body: MemoryEdit, x_memory_space: str | None = Header(default=None)):
    """User correction. Editing content means the user vouches for it (user_confirmed) unless they pick a nature."""
    space = _space(x_memory_space)
    changes = {}
    if body.content is not None:
        content = memory._clean(body.content)
        if not content:
            raise HTTPException(400, "المحتوى فارغ أو يشبه مفتاحًا سريًا.")
        changes.update(content=content, nature="user_confirmed")
    if body.nature is not None:
        if body.nature not in memory.USER_SETTABLE:
            raise HTTPException(400, "طبيعة غير مسموحة. المتاح: تأكيد، افتراض، بيانات اختبار.")
        changes["nature"] = body.nature
    if not changes:
        raise HTTPException(400, "لا يوجد تعديل.")
    try:
        item = await memory.STORE.update(space, item_id, changes)
    except memory.MemoryDuplicate:
        raise HTTPException(409, "عنصر آخر نشط في الذاكرة يقول الشيء نفسه بالضبط.") from None
    if not item:
        raise HTTPException(404, "العنصر غير موجود.")
    return item


@app.delete("/api/memory")
async def memory_clear(x_memory_space: str | None = Header(default=None)):
    return {"deleted": await memory.STORE.clear(_space(x_memory_space))}


@app.get("/")
async def index():
    """The interface (React, built into web/v4)."""
    return FileResponse(WEB / "v4" / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/sw.js")
async def service_worker():
    """The installable app's worker (ui/public/sw.js), at the root so its scope is the whole interface. Its cache name
    carries the deployed commit, so a deploy retires the previous cache."""
    f = WEB / "v4" / "sw.js"
    if not f.exists():
        raise HTTPException(404, "not found")
    body = f.read_text(encoding="utf-8").replace("__BUILD__", (os.environ.get("AGOS_BUILD_COMMIT") or "dev")[:12])
    return Response(body, media_type="text/javascript", headers={"Cache-Control": "no-cache"})


app.mount("/static", StaticFiles(directory=WEB), name="static")




# The auto-resumer (app/resumer.py, orchestrator set) reads the live runs only through ports.run_table(): exactly the
# names of ports.RUN_TABLE_ATTRS, each read from this module at call time (a monkeypatched attribute of this module is
# what the resumer sees). Nothing else of this module is reachable through it.
class _RunTable:
    __slots__ = ()
    RUNS = property(lambda self: RUNS)
    TASKS = property(lambda self: TASKS)
    MAX_CONCURRENT_RUNS = property(lambda self: MAX_CONCURRENT_RUNS)
    _running = property(lambda self: _running)
    _resumable = property(lambda self: _resumable)
    RunRequest = property(lambda self: RunRequest)
    launch = property(lambda self: launch)
    ContinuationTaken = property(lambda self: ContinuationTaken)


def _install_run_table() -> None:
    from . import ports  # noqa: PLC0415
    ports.install_run_table(_RunTable())


_install_run_table()
