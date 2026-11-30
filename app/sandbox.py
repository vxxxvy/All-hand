"""Client of the AGOS execution sandbox (sandbox_worker/): a separate container with no network and no secrets.

The app reaches it over a Unix socket on a volume shared only by the two containers (SANDBOX_SOCKET), with
HMAC-signed requests (SANDBOX_SECRET). Without both, run_python keeps its in-process fallback and run_shell is
not offered to agents. Each run has its own workspace ("run-<id>"), kept between the run's tool calls so files
written in one step can be read in the next.
"""
from __future__ import annotations

import contextvars
import hashlib
import hmac
import json
import os
import re
import time

WORKSPACE: contextvars.ContextVar[str] = contextvars.ContextVar("sandbox_workspace", default="adhoc")
MAX_TIMEOUT_S = 120
_SAFE = re.compile(r"[^a-zA-Z0-9_-]")


def configured() -> bool:
    return bool(os.environ.get("SANDBOX_SOCKET") and os.environ.get("SANDBOX_SECRET"))


def workspace_for(run_id: str) -> str:
    return ("run-" + _SAFE.sub("", run_id or ""))[:64] or "adhoc"


def sign(secret: str, body: bytes, ts: int) -> str:
    return hmac.new(secret.encode(), str(ts).encode() + b"." + body, hashlib.sha256).hexdigest()


async def call(path: str, payload: dict, transport=None, timeout: float = MAX_TIMEOUT_S + 15) -> dict:
    """POST to the sandbox. Never raises: failures come back as {"ok": False, "failure": ...}."""
    import httpx
    sock, secret = os.environ.get("SANDBOX_SOCKET", ""), os.environ.get("SANDBOX_SECRET", "")
    if not (sock and secret) and transport is None:
        return {"ok": False, "failure": "sandbox_unavailable"}
    payload = {"workspace": WORKSPACE.get(), **payload}
    body = json.dumps(payload, ensure_ascii=False).encode()
    ts = int(time.time())
    headers = {"content-type": "application/json", "x-agos-ts": str(ts), "x-agos-signature": sign(secret, body, ts)}
    tr = transport or httpx.AsyncHTTPTransport(uds=sock)
    try:
        async with httpx.AsyncClient(transport=tr, timeout=timeout) as c:
            r = await c.post("http://sandbox" + path, content=body, headers=headers)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "failure": "sandbox_unavailable", "error": type(e).__name__}
    if r.status_code != 200:
        return {"ok": False, "failure": f"sandbox_http_{r.status_code}"}
    try:
        return r.json()
    except ValueError:
        return {"ok": False, "failure": "bad_response"}


def format_exec(d: dict) -> str:
    if d.get("failure"):
        return f"خطأ: بيئة التنفيذ: {d['failure']}" + (f" — {d['message']}" if d.get("message") else "")
    head = (f"exit={d.get('exit')}" + (" (تجاوز الحد الزمني)" if d.get("timed_out") else "") +
            (" (تجاوز حصة القرص؛ أُفرغت مساحة العمل)" if d.get("disk_exceeded") else "") + f" — {d.get('elapsed_s')}s")
    res = f"{head}\n--- stdout ---\n{d.get('stdout', '')}"
    if d.get("stderr"):
        res += f"\n--- stderr ---\n{d['stderr']}"
    files = [f for f in d.get("files") or [] if not f["path"].startswith(".tmp/")]
    if files:
        res += "\n--- ملفات مساحة العمل ---\n" + "\n".join(f"{f['path']} ({f['size']} B)" for f in files[:50])
    return res


async def status() -> dict:
    if not configured():
        return {"enabled": False, "note": "غير مفعّل: run_python يعمل في عملية فرعية داخل التطبيق"}
    import httpx
    try:
        async with httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(uds=os.environ["SANDBOX_SOCKET"]), timeout=5) as c:
            r = await c.get("http://sandbox/health")
        h = r.json()
        return {"enabled": True, "status": h.get("status"), "network": h.get("network"), "stats": h.get("stats")}
    except Exception as e:  # noqa: BLE001
        return {"enabled": True, "status": "unreachable", "error": type(e).__name__}


def mock_sandbox(secret: str):
    """httpx MockTransport that checks signatures and runs code in-process (tests only)."""
    import subprocess
    import httpx
    files: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        ts = int(request.headers.get("x-agos-ts", "0"))
        if not hmac.compare_digest(sign(secret, request.content, ts), request.headers.get("x-agos-signature", "")):
            return httpx.Response(401, json={"ok": False, "failure": "bad_signature"})
        req = json.loads(request.content)
        ws = req["workspace"]
        if request.url.path == "/exec":
            cmd = ["python3", "-c", req["code"]] if req.get("language", "python") == "python" else ["bash", "-c", req["code"]]
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
            return httpx.Response(200, json={"ok": p.returncode == 0, "exit": p.returncode, "timed_out": False,
                                             "stdout": p.stdout, "stderr": p.stderr, "elapsed_s": 0.01,
                                             "files": [{"path": k[1], "size": len(v)} for k, v in files.items() if k[0] == ws],
                                             "workspace": ws})
        if request.url.path == "/files/write":
            files[(ws, req["path"])] = req["content"]
            return httpx.Response(200, json={"ok": True, "path": req["path"], "size": len(req["content"])})
        if request.url.path == "/files/read":
            if (ws, req["path"]) not in files:
                return httpx.Response(200, json={"ok": False, "failure": "not_found"})
            return httpx.Response(200, json={"ok": True, "content": files[(ws, req["path"])], "truncated": False})
        return httpx.Response(404)
    return httpx.MockTransport(handler)
