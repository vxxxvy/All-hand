"""AGOS execution sandbox: runs Python or bash for one workspace at a time, behind a signed endpoint on a Unix socket.

POST /exec        {"workspace", "language": "python"|"bash", "code", "timeout_s"} -> exit, stdout, stderr, files
POST /files/read  {"workspace", "path"}             -> text content (utf-8, clipped)
POST /files/write {"workspace", "path", "content"}  -> size
POST /workspace/delete {"workspace"}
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

SECRET = os.environ.get("SANDBOX_SECRET", "")
MAX_CONCURRENCY = int(os.environ.get("SANDBOX_MAX_CONCURRENCY", "3"))
TTL_H = float(os.environ.get("SANDBOX_WORKSPACE_TTL_H", "48"))
log = logging.getLogger("agos.sandbox")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
app = FastAPI(title="AGOS Sandbox", docs_url=None, redoc_url=None, openapi_url=None)
STATE = {"sem": asyncio.Semaphore(MAX_CONCURRENCY), "started": time.time(),
         "stats": {"exec": 0, "ok": 0, "nonzero": 0, "timeout": 0, "rejected": 0}}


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
            "network": "none", "concurrency": MAX_CONCURRENCY, "stats": STATE["stats"]}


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
    STATE["stats"]["exec"] += 1
    async with STATE["sem"]:
        _sweep()
        uid = _prepare(ws)
        d = jail.ws_dir(ws)
        script = os.path.join(d, ".tmp", "main.py" if lang == "python" else "main.sh")
        with open(script, "w", encoding="utf-8") as f:
            f.write(code)
        os.chown(script, uid, uid)
        t0 = time.monotonic()
        proc = await asyncio.create_subprocess_exec(
            *jail.LANGUAGES[lang], script, cwd=d, env=_env(ws), stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            preexec_fn=jail.limits(cpu_s=timeout), user=uid, group=uid, extra_groups=[])
        timed_out = False
        try:
            out, er = await asyncio.wait_for(proc.communicate(), timeout=timeout + 2)
        except asyncio.TimeoutError:
            timed_out = True
            try:
                os.killpg(proc.pid, 9)
            except ProcessLookupError:
                pass
            out, er = await proc.communicate()
        leftover = jail.kill_uid(uid)  # background children, daemons, fork bombs: nothing outlives the call
        if proc.returncode in (-9, -24) and time.monotonic() - t0 >= timeout - 0.5:
            timed_out = True  # killed by the CPU limit
        try:
            os.remove(script)
        except OSError:
            pass
    STATE["stats"]["timeout" if timed_out else ("ok" if proc.returncode == 0 else "nonzero")] += 1
    res = {"ok": not timed_out and proc.returncode == 0, "exit": proc.returncode, "timed_out": timed_out,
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
