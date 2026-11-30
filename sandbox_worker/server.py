"""AGOS execution sandbox: runs Python or bash for one workspace at a time, behind a signed endpoint on a Unix socket.

POST /exec        {"workspace", "language": "python"|"bash", "code", "timeout_s"} -> exit, stdout, stderr, files
POST /files/read  {"workspace", "path"}             -> text content (utf-8, clipped)
POST /files/write {"workspace", "path", "content"}  -> size
POST /workspace/delete {"workspace"}
POST /mcp/stdio   {"workspace", "command": [argv], "env": {}, "ops": [...], "timeout_s"} -> one MCP stdio session
GET  /health

Every POST needs x-agos-ts / x-agos-signature (HMAC-SHA256 of "ts.body" with SANDBOX_SECRET, ±120 s).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import time

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

import jail
import mcp_stdio

SECRET = os.environ.get("SANDBOX_SECRET", "")
MAX_CONCURRENCY = int(os.environ.get("SANDBOX_MAX_CONCURRENCY", "3"))
TTL_H = float(os.environ.get("SANDBOX_WORKSPACE_TTL_H", "48"))
# Optional workspace disk quota (MB) applied when a request does not send disk_mb; 0 = none (the historic behaviour).
DISK_MB = int(os.environ.get("SANDBOX_WORKSPACE_MAX_MB", "0"))
DISK_POLL_S = float(os.environ.get("SANDBOX_DISK_POLL_S", "0.25"))
LOCKS: dict[str, asyncio.Lock] = {}
log = logging.getLogger("agos.sandbox")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
app = FastAPI(title="AGOS Sandbox", docs_url=None, redoc_url=None, openapi_url=None)
STATE = {"sem": asyncio.Semaphore(MAX_CONCURRENCY), "started": time.time(),
         "stats": {"exec": 0, "ok": 0, "nonzero": 0, "timeout": 0, "rejected": 0, "disk_quota": 0, "disk_low": 0},
         "active": 0}


def _env(ws: str) -> dict:
    d = jail.ws_dir(ws)
    return {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": d, "TMPDIR": os.path.join(d, ".tmp"), "LANG": "C.UTF-8",
            "PYTHONIOENCODING": "utf-8", "MPLBACKEND": "Agg", "MPLCONFIGDIR": os.path.join(d, ".tmp")}


def _prepare(ws: str) -> int:
    uid = jail.uid_for(ws)
    d = jail.ws_dir(ws)
    os.makedirs(os.path.join(d, ".tmp"), exist_ok=True)
    for p in (d, os.path.join(d, ".tmp")):
        os.chown(p, uid, uid)
        os.chmod(p, 0o700)
    return uid


def _sweep():
    now = time.time()
    if len(LOCKS) > 1000:  # forget idle per-workspace locks
        for k in [k for k, v in LOCKS.items() if not v.locked()]:
            LOCKS.pop(k, None)
    try:
        for name in os.listdir(jail.WORK_ROOT):
            p = os.path.join(jail.WORK_ROOT, name)
            if os.path.isdir(p) and now - os.stat(p).st_mtime > TTL_H * 3600:
                shutil.rmtree(p, ignore_errors=True)
    except OSError:
        pass


async def _body(request: Request):
    body = await request.body()
    try:
        ts = int(request.headers.get("x-agos-ts", "0"))
    except ValueError:
        ts = 0
    if not jail.verify_signature(SECRET, body, ts, request.headers.get("x-agos-signature", "")):
        STATE["stats"]["rejected"] += 1
        return None, JSONResponse({"ok": False, "failure": "bad_signature"}, status_code=401)
    try:
        req = json.loads(body)
    except ValueError:
        return None, JSONResponse({"ok": False, "failure": "bad_json"}, status_code=400)
    if not jail.workspace_ok(str(req.get("workspace") or "")):
        return None, JSONResponse({"ok": False, "failure": "bad_workspace"}, status_code=400)
    return req, None


@app.get("/health")
async def health():
    return {"status": "ok", "uptime_s": round(time.time() - STATE["started"]), "languages": list(jail.LANGUAGES),
            "network": "none", "concurrency": MAX_CONCURRENCY, "active": STATE["active"], "stats": STATE["stats"],
            "disk_free_mb": jail.free_mb(jail.WORK_ROOT)}


async def _disk_watch(ws: str, cap_bytes: int, proc, uid: int, hit: list) -> None:
    """Kills the job as soon as its workspace goes over the quota (RLIMIT_FSIZE only bounds a single file)."""
    while proc.returncode is None:
        await asyncio.sleep(DISK_POLL_S)
        if await asyncio.to_thread(jail.dir_size, jail.ws_dir(ws), cap_bytes) > cap_bytes:
            hit.append(True)
            try:
                os.killpg(proc.pid, 9)
            except ProcessLookupError:
                pass
            jail.kill_uid(uid)
            return


@app.post("/exec")
async def exec_(request: Request):
    req, err = await _body(request)
    if err:
        return err
    ws, lang, code = req["workspace"], req.get("language") or "python", str(req.get("code") or "")
    if lang not in jail.LANGUAGES:
        return {"ok": False, "failure": "language_not_allowed"}
    if not code.strip() or len(code) > 200_000:
        return {"ok": False, "failure": "bad_code"}
    timeout = max(1, min(int(req.get("timeout_s") or 30), jail.MAX_TIMEOUT_S))
    lim = jail.run_limits(req, DISK_MB)
    STATE["stats"]["exec"] += 1
    # one job per workspace at a time: the cleanup after a job kills every process of the workspace uid, which would
    # also kill a second job of the same run running in parallel
    lock = LOCKS.setdefault(ws, asyncio.Lock())
    async with lock, STATE["sem"]:
        _sweep()
        if lim["min_free_mb"] and 0 <= jail.free_mb(jail.WORK_ROOT) < lim["min_free_mb"]:
            STATE["stats"]["disk_low"] += 1
            return {"ok": False, "failure": "disk_low"}
        uid = _prepare(ws)
        cap = lim["disk_mb"] * 2**20
        if cap and jail.dir_size(jail.ws_dir(ws), cap) > cap:
            jail.reset_workspace(ws)
            _prepare(ws)
        d = jail.ws_dir(ws)
        script = os.path.join(d, ".tmp", "main.py" if lang == "python" else "main.sh")
        with open(script, "w", encoding="utf-8") as f:
            f.write(code)
        os.chown(script, uid, uid)
        t0 = time.monotonic()
        proc = await asyncio.create_subprocess_exec(
            *jail.LANGUAGES[lang], script, cwd=d, env=_env(ws), stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            preexec_fn=jail.limits(cpu_s=timeout, mem_mb=lim["mem_mb"], fsize_mb=lim["fsize_mb"], nproc=lim["nproc"]),
            user=uid, group=uid, extra_groups=[])
        STATE["active"] += 1
        timed_out, disk_hit = False, []
        watch = asyncio.create_task(_disk_watch(ws, cap, proc, uid, disk_hit)) if cap else None
        try:
            out, er = await asyncio.wait_for(proc.communicate(), timeout=timeout + 2)
        except asyncio.TimeoutError:
            timed_out = True
            try:
                os.killpg(proc.pid, 9)
            except ProcessLookupError:
                pass
            out, er = await proc.communicate()
        finally:
            STATE["active"] -= 1
        if watch:
            watch.cancel()
        leftover = jail.kill_uid(uid)  # background children, daemons, fork bombs: nothing outlives the call
        disk_exceeded = bool(disk_hit) or bool(cap and jail.dir_size(jail.ws_dir(ws), cap) > cap)
        if disk_exceeded:  # over quota: the workspace is emptied so the next call starts within it
            STATE["stats"]["disk_quota"] += 1
            jail.reset_workspace(ws)
        if proc.returncode in (-9, -24) and time.monotonic() - t0 >= timeout - 0.5:
            timed_out = True  # killed by the CPU limit
        try:
            os.remove(script)
        except OSError:
            pass
    STATE["stats"]["timeout" if timed_out else ("ok" if proc.returncode == 0 else "nonzero")] += 1
    res = {"ok": not timed_out and not disk_exceeded and proc.returncode == 0, "exit": proc.returncode,
           "timed_out": timed_out, "disk_exceeded": disk_exceeded, "limits": {**lim, "timeout_s": timeout},
           "stdout": jail.clip(out.decode(errors="replace")), "stderr": jail.clip(er.decode(errors="replace")),
           "elapsed_s": round(time.monotonic() - t0, 2), "files": jail.listing(ws), "killed_leftovers": leftover}
    log.info("exec ws=%s lang=%s exit=%s timeout=%s %.1fs", ws[:12], lang, proc.returncode, timed_out, res["elapsed_s"])
    return res


@app.post("/files/read")
async def read_file(request: Request):
    req, err = await _body(request)
    if err:
        return err
    p = jail.safe_path(req["workspace"], str(req.get("path") or ""))
    if not p or not os.path.isfile(p) or os.path.islink(p):
        return {"ok": False, "failure": "not_found"}
    with open(p, "rb") as f:
        data = f.read(jail.MAX_FILE_READ + 1)
    return {"ok": True, "path": req["path"], "size": os.path.getsize(p), "truncated": len(data) > jail.MAX_FILE_READ,
            "content": data[: jail.MAX_FILE_READ].decode("utf-8", errors="replace")}


@app.post("/files/write")
async def write_file(request: Request):
    req, err = await _body(request)
    if err:
        return err
    content = str(req.get("content") or "")
    if len(content.encode()) > jail.MAX_FILE_WRITE:
        return {"ok": False, "failure": "too_large"}
    uid = _prepare(req["workspace"])
    cap = jail.run_limits(req, DISK_MB)["disk_mb"] * 2**20
    if cap and jail.dir_size(jail.ws_dir(req["workspace"]), cap) + len(content.encode()) > cap:
        STATE["stats"]["disk_quota"] += 1
        return {"ok": False, "failure": "disk_quota"}
    p = jail.safe_path(req["workspace"], str(req.get("path") or ""))
    if not p or p == os.path.realpath(jail.ws_dir(req["workspace"])) or os.path.islink(p):
        return {"ok": False, "failure": "bad_path"}
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        f.write(content)
    for x in (p, os.path.dirname(p)):
        os.chown(x, uid, uid)
    return {"ok": True, "path": req["path"], "size": os.path.getsize(p)}


@app.post("/workspace/delete")
async def delete_ws(request: Request):
    req, err = await _body(request)
    if err:
        return err
    shutil.rmtree(jail.ws_dir(req["workspace"]), ignore_errors=True)
    return {"ok": True}


@app.post("/mcp/stdio")
async def mcp_session(request: Request):
    """Runs one owner-configured MCP stdio server for one session (handshake, ops, stop) as the workspace's uid, with
    the sandbox's limits, no network and no secrets. See mcp_stdio.py."""
    req, err = await _body(request)
    if err:
        return err
    ws, argv, ops = req["workspace"], req.get("command"), req.get("ops")
    if not isinstance(argv, list) or not 1 <= len(argv) <= 32 or not isinstance(ops, list) or not 1 <= len(ops) <= 4:
        return {"ok": False, "failure": "bad_request"}
    timeout = max(1, min(int(req.get("timeout_s") or 30), jail.MAX_TIMEOUT_S))
    STATE["stats"]["exec"] += 1
    async with STATE["sem"]:
        uid = _prepare(ws)
        env = mcp_stdio.clean_env(_env(ws), req.get("env") if isinstance(req.get("env"), dict) else {})
        res = await mcp_stdio.run_session(
            [str(a) for a in argv], ops, env=env, cwd=jail.ws_dir(ws), timeout_s=timeout,
            spawn_kw={"preexec_fn": jail.limits(cpu_s=timeout), "user": uid, "group": uid, "extra_groups": []})
        res["killed_leftovers"] = jail.kill_uid(uid)
    log.info("mcp ws=%s cmd=%s ok=%s failure=%s", ws[:12], str(argv[0])[:40], res.get("ok"), res.get("failure"))
    return res
