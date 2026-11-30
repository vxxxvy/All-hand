"""Exec guard: who may run code in the sandbox, how much, and when the host is too busy for more.

Active only with ALLOW_CODE_EXEC=1. Without it nothing here is reachable: create_run gives code execution to the
platform provider only (as before), /api/admin/exec/* answers 404 and /health shows {"enabled": false}.

With ALLOW_CODE_EXEC=1 a run of the free/byok provider gets the code tools only with an identity:
- owner: the X-Admin-Code header (AGOS_ADMIN_CODE, the same gate and failure limit as app/admin.py), or
- token: an owner-issued access token in the X-Exec-Token header. Tokens are random (256 bits, prefix "agx_"); only
  their SHA-256 is stored, in a file next to the vault (EXEC_GUARD_DIR, default the vault directory), never in the
  database. The owner sees the token once, when issuing it, and can revoke it at any time.
Platform-provider runs keep code execution (owner class: APP_ACCESS_CODE is the owner's).

Every sandbox call of an identified run then passes through `slot()`:
1. the identity is still valid (token not revoked or expired since the run started);
2. host-load circuit breaker (/proc/loadavg per CPU, MemAvailable, CPU pressure when the kernel exposes it, and a run
   of sandbox failures): when tripped, new runs are refused until a cooldown passes and load is back under 80 %;
3. per-identity rate limit (runs per minute) and daily quotas (runs/day, execution-seconds/day; UTC day), plus a global
   daily execution-seconds cap over all tokens;
4. per-identity and global concurrency caps (a short wait for a free slot, then refusal);
5. per-run limits sent to the sandbox: timeout (also cut to the identity's remaining daily seconds), address-space
   memory, process count, workspace disk quota and minimum free disk.
Execution seconds are charged as wall-clock time of the job (the sandbox's elapsed_s): it bounds CPU use of a job
under the sandbox's `cpus: 1` and also charges jobs that hold a slot while sleeping.
Every decision is appended to an audit log (JSON lines, no code, no token: identity id, event, reason, sizes, times).
"""
from __future__ import annotations

import contextvars
import hashlib
import json
import os
import re
import secrets
import tempfile
import threading
import time
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel, Field

TOKEN_PREFIX = "agx_"
_TOKEN_RE = re.compile(r"^agx_[A-Za-z0-9_-]{20,100}$")
_ID_RE = re.compile(r"^[0-9a-f]{8}$")
AUDIT_MAX_BYTES = 2_000_000
_LOCK = threading.Lock()
router = APIRouter()


def active() -> bool:
    return os.environ.get("ALLOW_CODE_EXEC") == "1"


def _env_num(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


def config() -> dict:
    """Limits, read from the environment at each call (so the owner can tune them with a restart, tests with setenv)."""
    e = _env_num
    return {
        "max_concurrent": int(e("EXEC_MAX_CONCURRENT", 2)), "queue_wait_s": e("EXEC_QUEUE_WAIT_S", 15),
        "per_identity_concurrent": int(e("EXEC_PER_IDENTITY_CONCURRENT", 1)),
        "rate_per_min": int(e("EXEC_RATE_PER_MIN", 6)), "runs_per_day": int(e("EXEC_RUNS_PER_DAY", 60)),
        "cpu_s_per_day": e("EXEC_CPU_S_PER_DAY", 600), "global_cpu_s_per_day": e("EXEC_GLOBAL_CPU_S_PER_DAY", 3600),
        "timeout_s": int(e("EXEC_TIMEOUT_S", 30)), "mem_mb": int(e("EXEC_MEM_MB", 512)),
        "disk_mb": int(e("EXEC_DISK_MB", 200)), "nproc": int(e("EXEC_NPROC", 32)),
        "min_free_disk_mb": int(e("EXEC_MIN_FREE_DISK_MB", 2048)),
        "max_load_per_cpu": e("EXEC_MAX_LOAD", 1.5), "min_mem_mb": int(e("EXEC_MIN_MEM_MB", 768)),
        "max_cpu_psi": e("EXEC_MAX_CPU_PSI", 60), "breaker_cooldown_s": e("EXEC_BREAKER_COOLDOWN_S", 60),
        "breaker_failures": int(e("EXEC_BREAKER_FAILURES", 3)),
        # the owner is never held by daily quotas, but keeps the caps that protect the server
        "owner": {"timeout_s": 60, "mem_mb": 1024, "disk_mb": int(e("EXEC_OWNER_DISK_MB", 1024)), "nproc": 64,
                  "rate_per_min": int(e("EXEC_OWNER_RATE_PER_MIN", 30))},
    }


@dataclass
class Identity:
    id: str  # "owner", "platform" or "tok_<8 hex>"
    kind: str  # "owner" | "token"
    limits: dict = field(default_factory=dict)  # per-token overrides set at issue time
    label: str = ""


IDENTITY: contextvars.ContextVar[Identity | None] = contextvars.ContextVar("exec_identity", default=None)


class Denied(Exception):
    MESSAGES = {
        "identity_required": "تشغيل الكود يتطلب رمز وصول من مالك AGOS.",
        "token_revoked": "أُلغي رمز تشغيل الكود أو انتهت صلاحيته.",
        "sandbox_required": "تشغيل الكود للزوار يتطلب بيئة التنفيذ المعزولة، وهي غير مفعلة على هذا الخادم.",
        "host_busy": "الخادم تحت حمل مرتفع؛ أُوقف تشغيل الكود مؤقتًا لحمايته. حاول بعد دقائق.",
        "rate_limited": "طلبات تشغيل كثيرة في دقيقة واحدة؛ انتظر قليلًا.",
        "quota_runs": "انتهت حصة اليوم من مرات تشغيل الكود لهذا الرمز.",
        "quota_cpu": "انتهت حصة اليوم من ثواني التنفيذ لهذا الرمز.",
        "quota_global": "انتهت الحصة اليومية الكلية لتشغيل الكود على هذا الخادم.",
        "busy_identity": "لديك تشغيل كود آخر قيد العمل؛ انتظر حتى ينتهي.",
        "busy": "كل منافذ التنفيذ مشغولة الآن؛ حاول بعد قليل.",
    }

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason

    def as_result(self) -> dict:
        return {"ok": False, "failure": f"exec_guard:{self.reason}", "message": self.MESSAGES.get(self.reason, "")}


# ------------------------------------------------------------------ files (next to the vault, never the database)
def guard_dir() -> str:
    d = os.environ.get("EXEC_GUARD_DIR")
    if d:
        return d
    return os.path.dirname(os.environ.get("AGOS_VAULT_PATH", "/data/vault/vault.json"))


def _p(name: str) -> str:
    return os.path.join(guard_dir(), name)


def _read_json(name: str, default: dict) -> dict:
    try:
        with open(_p(name), encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except (OSError, ValueError):
        return default


def _write_json(name: str, data: dict) -> None:
    d = guard_dir()
    os.makedirs(d, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".exec.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, _p(name))
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def audit(event: str, ident: str = "", **kw) -> None:
    """One JSON line per decision. Never the code, the token or an IP (only a short hash of it)."""
    rec = {"at": int(time.time()), "event": event, "id": ident, **kw}
    try:
        os.makedirs(guard_dir(), mode=0o700, exist_ok=True)
        p = _p("exec_audit.jsonl")
        with _LOCK:
            if os.path.exists(p) and os.path.getsize(p) > AUDIT_MAX_BYTES:
                os.replace(p, p + ".1")  # one rotated generation: bounded disk use
            fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        STATE["audit_errors"] += 1


def audit_tail(limit: int = 100) -> list[dict]:
    try:
        with open(_p("exec_audit.jsonl"), encoding="utf-8") as f:
            lines = deque(f, maxlen=max(1, min(limit, 1000)))
    except OSError:
        return []
    out = []
    for ln in reversed(lines):
        try:
            out.append(json.loads(ln))
        except ValueError:
            continue
    return out


# ------------------------------------------------------------------ tokens
def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _tokens() -> dict:
    d = _read_json("exec_tokens.json", {"version": 1, "tokens": {}})
    d.setdefault("tokens", {})
    return d


def _public(rec: dict) -> dict:
    return {k: rec.get(k) for k in ("id", "label", "created", "expires", "revoked", "limits", "fp", "by")}


def issue(label: str, days: float = 30, limits: dict | None = None, actor: str = "owner") -> tuple[str, dict]:
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    tid = secrets.token_hex(4)
    now = int(time.time())
    lim = {k: v for k, v in (limits or {}).items() if v is not None and k in ("runs_per_day", "cpu_s_per_day", "timeout_s")}
    rec = {"id": tid, "label": (label or "").strip()[:80], "created": now, "expires": now + int(days * 86400) if days else None,
           "revoked": None, "limits": lim, "fp": _hash(token)[:8], "by": actor[:20]}
    with _LOCK:
        d = _tokens()
        d["tokens"][_hash(token)] = rec
        _write_json("exec_tokens.json", d)
    audit("token_issue", "tok_" + tid, label=rec["label"], days=days, by=actor[:20])
    return token, _public(rec)


def revoke(tid: str, actor: str = "owner") -> bool:
    with _LOCK:
        d = _tokens()
        for rec in d["tokens"].values():
            if rec["id"] == tid and not rec.get("revoked"):
                rec["revoked"] = int(time.time())
                _write_json("exec_tokens.json", d)
                break
        else:
            return False
    audit("token_revoke", "tok_" + tid, by=actor[:20])
    return True


def _valid(rec: dict | None, now: float | None = None) -> bool:
    now = now or time.time()
    return bool(rec) and not rec.get("revoked") and (not rec.get("expires") or now < rec["expires"])


def lookup(token: str | None) -> dict | None:
    if not token or not _TOKEN_RE.match(token):
        return None
    rec = _tokens()["tokens"].get(_hash(token))
    return rec if _valid(rec) else None


def token_listing() -> list[dict]:
    recs = sorted(_tokens()["tokens"].values(), key=lambda r: r["created"], reverse=True)
    return [{**_public(r), "valid": _valid(r)} for r in recs]


def _still_valid(ident: Identity) -> bool:
    if ident.kind != "token":
        return True
    tid = ident.id[4:]
    return any(r["id"] == tid and _valid(r) for r in _tokens()["tokens"].values())


# ------------------------------------------------------------------ identify a run's caller (POST /api/runs)
_FAILS: dict[str, list[float]] = {}
FAIL_WINDOW, FAIL_MAX = 900, 10


def _iphash(ip: str) -> str:
    return hashlib.sha256(ip.encode()).hexdigest()[:8]


def identify(request: Request, provider: str, exec_token: str | None, admin_code: str | None) -> Identity | None:
    """The run's code-execution identity, or None (the run gets no code tools). Raises 401/429 on a bad credential."""
    if provider == "platform":
        return Identity("platform", "owner")
    from . import admin
    if admin_code:
        admin.require_admin(request, admin_code)  # same constant-time check and per-address failure limit
        return Identity("owner", "owner")
    if not exec_token:
        return None
    ip, now = admin._ip(request), time.time()
    fails = [t for t in _FAILS.get(ip, []) if now - t < FAIL_WINDOW]
    _FAILS[ip] = fails
    if len(fails) >= FAIL_MAX:
        raise HTTPException(429, "محاولات خاطئة كثيرة لرمز تشغيل الكود. حاول بعد 15 دقيقة.")
    rec = lookup(exec_token)
    if not rec:
        fails.append(now)
        audit("token_bad", "", ip=_iphash(ip))
        raise HTTPException(401, "رمز تشغيل الكود غير صالح أو منتهٍ.")
    return Identity("tok_" + rec["id"], "token", dict(rec.get("limits") or {}), rec.get("label", ""))


# ------------------------------------------------------------------ usage (daily, UTC) and live state
STATE: dict = {"active": 0, "per_identity": {}, "rate": {}, "audit_errors": 0, "fail_streak": 0,
               "breaker": {"open": False, "since": None, "reason": "", "trips": 0, "last_sample": None},
               "denied": {}, "allowed": 0}


def _today() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())


def usage() -> dict:
    d = _read_json("exec_usage.json", {})
    if d.get("day") != _today():
        d = {"day": _today(), "ids": {}, "global": {"runs": 0, "cpu_s": 0.0, "denied": 0}}
    d.setdefault("ids", {})
    d.setdefault("global", {"runs": 0, "cpu_s": 0.0, "denied": 0})
    return d


def _charge(ident: str, runs: int = 0, cpu_s: float = 0.0, denied: int = 0) -> None:
    with _LOCK:
        d = usage()
        u = d["ids"].setdefault(ident, {"runs": 0, "cpu_s": 0.0, "denied": 0})
        for tgt in (u, d["global"]):
            tgt["runs"] += runs
            tgt["cpu_s"] = round(tgt["cpu_s"] + cpu_s, 2)
            tgt["denied"] += denied
        try:
            _write_json("exec_usage.json", d)
        except OSError:
            STATE["audit_errors"] += 1


# ------------------------------------------------------------------ host-load circuit breaker
def host_load() -> dict:
    """Host-wide readings (a container sees the host's /proc/loadavg and /proc/meminfo unless lxcfs is used)."""
    out: dict = {"cpus": os.cpu_count() or 1}
    try:
        out["load1"] = float(open("/proc/loadavg").read().split()[0])
    except (OSError, ValueError, IndexError):
        out["load1"] = None
    try:
        for ln in open("/proc/meminfo"):
            if ln.startswith("MemAvailable:"):
                out["mem_avail_mb"] = int(ln.split()[1]) // 1024
                break
    except (OSError, ValueError):
        pass
    try:  # Linux PSI: share of time some task waited for CPU over the last 10 s
        line = open("/proc/pressure/cpu").readline()
        out["cpu_psi"] = float(line.split("avg10=")[1].split()[0])
    except (OSError, ValueError, IndexError):
        out["cpu_psi"] = None
    return out


LOAD_READER = host_load  # tests replace this


def _over(sample: dict, cfg: dict, factor: float = 1.0) -> str:
    if sample.get("load1") is not None and sample["load1"] / max(1, sample["cpus"]) > cfg["max_load_per_cpu"] * factor:
        return f"load {sample['load1']:.2f}/{sample['cpus']} cpu"
    if sample.get("mem_avail_mb") is not None and sample["mem_avail_mb"] < cfg["min_mem_mb"] / factor:
        return f"memory {sample['mem_avail_mb']} MB free"
    if sample.get("cpu_psi") is not None and sample["cpu_psi"] > cfg["max_cpu_psi"] * factor:
        return f"cpu pressure {sample['cpu_psi']}%"
    return ""


def _trip(reason: str) -> None:
    b = STATE["breaker"]
    if not b["open"]:
        b["trips"] += 1
        audit("breaker_open", "", reason=reason)
    b.update(open=True, since=time.time(), reason=reason)


def breaker_check(cfg: dict | None = None) -> bool:
    """True when new runs may start. Opens on overload; closes after the cooldown once load is under 80 % of limits."""
    cfg = cfg or config()
    b = STATE["breaker"]
    sample = LOAD_READER()
    b["last_sample"] = sample
    if not b["open"]:
        reason = _over(sample, cfg)
        if reason:
            _trip(reason)
            return False
        return True
    if time.time() - (b["since"] or 0) < cfg["breaker_cooldown_s"]:
        return False
    reason = _over(sample, cfg, factor=0.8)
    if reason:
        b.update(since=time.time(), reason=reason)
        return False
    b.update(open=False, reason="")
    STATE["fail_streak"] = 0
    audit("breaker_close", "")
    return True


# ------------------------------------------------------------------ admission
def limits_for(ident: Identity, cfg: dict) -> dict:
    if ident.kind == "owner":
        o = cfg["owner"]
        return {"timeout_s": o["timeout_s"], "mem_mb": o["mem_mb"], "disk_mb": o["disk_mb"], "nproc": o["nproc"],
                "rate_per_min": o["rate_per_min"], "runs_per_day": None, "cpu_s_per_day": None,
                "concurrent": cfg["max_concurrent"]}
    lim = ident.limits or {}
    return {"timeout_s": min(int(lim.get("timeout_s") or cfg["timeout_s"]), cfg["owner"]["timeout_s"]),
            "mem_mb": cfg["mem_mb"], "disk_mb": cfg["disk_mb"], "nproc": cfg["nproc"], "rate_per_min": cfg["rate_per_min"],
            "runs_per_day": int(lim.get("runs_per_day") or cfg["runs_per_day"]),
            "cpu_s_per_day": float(lim.get("cpu_s_per_day") or cfg["cpu_s_per_day"]),
            "concurrent": cfg["per_identity_concurrent"]}


def _deny(ident: str, reason: str, **kw):
    STATE["denied"][reason] = STATE["denied"].get(reason, 0) + 1
    _charge(ident or "anonymous", denied=1)
    audit("deny", ident, reason=reason, **kw)
    raise Denied(reason)


async def _admit(payload: dict, local: bool, kind: str) -> tuple[Identity, dict, dict]:
    import asyncio
    cfg = config()
    ident = IDENTITY.get()
    if ident is None:
        _deny("", "identity_required", kind=kind)
    if local and ident.kind == "token":
        _deny(ident.id, "sandbox_required", kind=kind)
    if not _still_valid(ident):
        _deny(ident.id, "token_revoked", kind=kind)
    if not breaker_check(cfg):
        _deny(ident.id, "host_busy", kind=kind, detail=STATE["breaker"]["reason"])
    lim = limits_for(ident, cfg)
    now = time.time()
    q = STATE["rate"].setdefault(ident.id, deque())
    while q and now - q[0] > 60:
        q.popleft()
    if len(q) >= lim["rate_per_min"]:
        _deny(ident.id, "rate_limited", kind=kind)
    u = usage()
    mine = u["ids"].get(ident.id, {"runs": 0, "cpu_s": 0.0})
    left_s = None
    if ident.kind == "token":
        if mine["runs"] >= lim["runs_per_day"]:
            _deny(ident.id, "quota_runs", kind=kind)
        if mine["cpu_s"] >= lim["cpu_s_per_day"]:
            _deny(ident.id, "quota_cpu", kind=kind)
        tok_cpu = sum(v["cpu_s"] for k, v in u["ids"].items() if k.startswith("tok_"))
        if tok_cpu >= cfg["global_cpu_s_per_day"]:
            _deny(ident.id, "quota_global", kind=kind)
        left_s = min(lim["cpu_s_per_day"] - mine["cpu_s"], cfg["global_cpu_s_per_day"] - tok_cpu)
    deadline = time.monotonic() + cfg["queue_wait_s"]
    while STATE["active"] >= cfg["max_concurrent"]:
        if STATE["per_identity"].get(ident.id, 0) >= lim["concurrent"]:
            break  # waiting would not help: refused below
        if time.monotonic() >= deadline:
            _deny(ident.id, "busy", kind=kind)
        await asyncio.sleep(0.2)
    if STATE["per_identity"].get(ident.id, 0) >= lim["concurrent"]:
        _deny(ident.id, "busy_identity", kind=kind)
    # admitted: take the slot before any await so two callers cannot both pass the checks above
    STATE["active"] += 1
    STATE["per_identity"][ident.id] = STATE["per_identity"].get(ident.id, 0) + 1
    q.append(now)
    p = dict(payload)
    timeout = min(int(p.get("timeout_s") or lim["timeout_s"]), lim["timeout_s"])
    if left_s is not None:
        timeout = max(1, min(timeout, int(left_s + 0.999)))
    p.update(timeout_s=timeout, mem_mb=lim["mem_mb"], nproc=lim["nproc"], disk_mb=lim["disk_mb"],
             min_free_mb=cfg["min_free_disk_mb"])
    return ident, p, lim


@asynccontextmanager
async def slot(payload: dict, local: bool = False, kind: str = "exec"):
    """Admit one execution (raises Denied), yield {"payload": limited payload}; the caller stores "result"."""
    ident, p, _ = await _admit(payload, local, kind)
    STATE["allowed"] += 1
    ticket: dict = {"payload": p, "result": None}
    t0 = time.monotonic()
    try:
        yield ticket
    finally:
        STATE["active"] -= 1
        STATE["per_identity"][ident.id] -= 1
        if not STATE["per_identity"][ident.id]:
            STATE["per_identity"].pop(ident.id, None)
        res = ticket.get("result") or {}
        wall = time.monotonic() - t0
        spent = float(res.get("elapsed_s") or wall) if isinstance(res, dict) else wall
        _charge(ident.id, runs=1, cpu_s=round(spent, 2))
        failure = res.get("failure") if isinstance(res, dict) else None
        if failure in ("sandbox_unavailable", "bad_response") or (failure or "").startswith("sandbox_http_5"):
            STATE["fail_streak"] += 1
            if STATE["fail_streak"] >= config()["breaker_failures"]:
                _trip(f"sandbox failing ({failure})")
        elif isinstance(res, dict) and res:
            STATE["fail_streak"] = 0
        audit("exec", ident.id, kind=kind, lang=payload.get("language"), code_len=len(str(payload.get("code") or "")),
              code_sha=hashlib.sha256(str(payload.get("code") or "").encode()).hexdigest()[:12],
              timeout_s=p.get("timeout_s"), elapsed_s=round(spent, 2), exit=res.get("exit") if isinstance(res, dict) else None,
              timed_out=bool(res.get("timed_out")) if isinstance(res, dict) else None,
              disk_exceeded=bool(res.get("disk_exceeded")) if isinstance(res, dict) else None, failure=failure,
              local=local)


def files_payload(payload: dict) -> dict:
    """read_file / write_file: need an identity (no quota charge); writes carry the workspace disk quota."""
    cfg = config()
    ident = IDENTITY.get()
    if ident is None:
        _deny("", "identity_required", kind="files")
    if not _still_valid(ident):
        _deny(ident.id, "token_revoked", kind="files")
    return {**payload, "disk_mb": limits_for(ident, cfg)["disk_mb"]}


# ------------------------------------------------------------------ status (public /health and monitor) and admin API
def status() -> dict:
    """Aggregates only: no token ids, labels or usage per identity (those are on the owner's endpoint)."""
    if not active():
        return {"enabled": False}
    cfg = config()
    u = usage()
    b = STATE["breaker"]
    return {"enabled": True, "breaker": {"open": b["open"], "reason": b["reason"], "trips": b["trips"]},
            "active": STATE["active"], "max_concurrent": cfg["max_concurrent"],
            "today": {"runs": u["global"]["runs"], "cpu_s": u["global"]["cpu_s"], "denied": u["global"]["denied"]},
            "global_cpu_s_per_day": cfg["global_cpu_s_per_day"], "audit_errors": STATE["audit_errors"]}


def monitor_check() -> tuple[bool, str]:
    if not active():
        return True, "disabled"
    s = status()
    b = s["breaker"]
    detail = (f"breaker={'open: ' + b['reason'] if b['open'] else 'closed'} active={s['active']}/{s['max_concurrent']} "
              f"today={s['today']['runs']} runs/{s['today']['cpu_s']}s denied={s['today']['denied']}")
    return (not b["open"]) and s["audit_errors"] == 0, detail


def _admin(request: Request, code: str | None) -> str:
    if not active():
        raise HTTPException(404, "Not Found")  # nothing new is exposed while code execution is off
    from . import admin
    return admin.require_admin(request, code)


class TokenIn(BaseModel):
    label: str = Field(min_length=1, max_length=80)
    days: float = Field(30, ge=0, le=365)  # 0 = no expiry
    runs_per_day: int | None = Field(None, ge=1, le=10_000)
    cpu_s_per_day: float | None = Field(None, ge=1, le=86_400)
    timeout_s: int | None = Field(None, ge=1, le=60)


@router.get("/api/admin/exec")
async def admin_exec_status(request: Request, x_admin_code: str | None = Header(None)):
    _admin(request, x_admin_code)
    u = usage()
    toks = token_listing()
    for t in toks:
        t["today"] = u["ids"].get("tok_" + t["id"], {"runs": 0, "cpu_s": 0.0, "denied": 0})
    return {"guard": status(), "config": config(), "breaker": STATE["breaker"], "denied": STATE["denied"],
            "usage": u, "tokens": toks}


@router.post("/api/admin/exec/tokens")
async def admin_exec_issue(body: TokenIn, request: Request, x_admin_code: str | None = Header(None)):
    actor = _admin(request, x_admin_code)
    token, rec = issue(body.label, body.days, {"runs_per_day": body.runs_per_day, "cpu_s_per_day": body.cpu_s_per_day,
                                               "timeout_s": body.timeout_s}, actor)
    return {"token": token, "record": rec, "note": "يظهر الرمز مرة واحدة فقط؛ لا يُخزَّن إلا بصمته."}


@router.delete("/api/admin/exec/tokens/{tid}")
async def admin_exec_revoke(tid: str, request: Request, x_admin_code: str | None = Header(None)):
    actor = _admin(request, x_admin_code)
    if not _ID_RE.match(tid) or not revoke(tid, actor):
        raise HTTPException(404, "غير موجود أو أُلغي من قبل.")
    return {"ok": True}


@router.get("/api/admin/exec/audit")
async def admin_exec_audit(request: Request, limit: int = 100, x_admin_code: str | None = Header(None)):
    _admin(request, x_admin_code)
    return {"audit": audit_tail(limit)}


@router.post("/api/admin/exec/breaker/reset")
async def admin_exec_breaker_reset(request: Request, x_admin_code: str | None = Header(None)):
    actor = _admin(request, x_admin_code)
    STATE["breaker"].update(open=False, reason="", since=None)
    STATE["fail_streak"] = 0
    audit("breaker_reset", "", by=actor[:20])
    return {"ok": True}


def reset_state() -> None:
    """Live counters back to zero (tests; the files on disk are untouched)."""
    STATE.update(active=0, per_identity={}, rate={}, audit_errors=0, fail_streak=0, denied={}, allowed=0,
                 breaker={"open": False, "since": None, "reason": "", "trips": 0, "last_sample": None})
    _FAILS.clear()
