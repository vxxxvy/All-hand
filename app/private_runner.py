"""Private runner client: jobs that must not run inside the app process go to the owner's private runner
(service code: github.com/vxxxvy/All-hand-private, runner/; protocol and contract: docs/PRIVATE_RUNNER.md).

Configuration (environment only; nothing is stored in the repository):
  AGOS_RUNNER_URL       e.g. http://runner:8100 (the compose service on an internal network). Plain http is
                        accepted only for a single-label host (a compose service), localhost or a private address;
                        anything else must be https.
  AGOS_RUNNER_KEY       the shared HMAC key (>= 32 characters), or AGOS_RUNNER_KEY_FILE pointing to a file with it.
  AGOS_RUNNER_CODE      sha256 the runner reports for its own code and seccomp program (runner.code_sha): another
                        value is refused. Required in production (review 2026-12-29, M-5).
  AGOS_RUNNER_CONTRACT  sha256 of the runner's contract.json: a runner reporting another contract is refused. Required
                        in production (report 7, L-5): without it no job is sent there; optional in development.

Every request is signed: X-Runner-Timestamp, X-Runner-Nonce (random, single use) and
X-Runner-Signature = hex HMAC-SHA256(key, "agos-runner-v1\\n<ts>\\n<nonce>\\n<sha256(body)>"). The runner refuses an
old timestamp (> 60 s), a reused nonce and a wrong signature. Its response is signed over the request's nonce
(X-Runner-Signature = HMAC(key, "agos-runner-v1-response\\n<nonce>\\n<sha256(body)>")) and, binding the HTTP status,
X-Runner-Signature-2 = HMAC(key, "agos-runner-v1-response-2\\n<nonce>\\n<status>\\n<sha256(body)>"); both are required, so a reply cannot be forged or
replayed onto another request; an unsigned or mis-signed reply is refused here. No secret, environment variable or
vault value is ever sent: a job carries only its code (or the oss entry), its arguments and its limits.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import threading
import time
from urllib.parse import urlsplit

import httpx

VERSION = "agos-runner-v1"
MAX_RESPONSE = 4 * 2**20
TRANSPORT = None  # tests: an httpx transport standing in for the runner


class RunnerError(Exception):
    def __init__(self, msg: str, status: int = 0, doc: dict | None = None):
        super().__init__(msg)
        self.status, self.doc = status, doc or {}


def url() -> str:
    return (os.environ.get("AGOS_RUNNER_URL") or "").strip().rstrip("/")


def key() -> bytes:
    k = os.environ.get("AGOS_RUNNER_KEY", "")
    f = os.environ.get("AGOS_RUNNER_KEY_FILE", "")
    if not k and f:
        try:
            with open(f, encoding="utf-8") as fh:
                k = fh.read().strip()
        except OSError:
            k = ""
    return k.encode() if len(k) >= 32 else b""


def _url_ok(u: str) -> bool:
    try:
        p = urlsplit(u)
    except ValueError:
        return False
    if p.scheme == "https" and p.hostname:
        return True
    if p.scheme != "http" or not p.hostname:
        return False
    h = p.hostname
    if "." not in h or h == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        return False
    return ip.is_private or ip.is_loopback


def configured() -> bool:
    return bool(url()) and bool(key()) and _url_ok(url())


def sign(k: bytes, ts: str, nonce: str, body: bytes) -> str:
    msg = f"{VERSION}\n{ts}\n{nonce}\n{hashlib.sha256(body).hexdigest()}".encode()
    return hmac.new(k, msg, hashlib.sha256).hexdigest()


def sign_response(k: bytes, nonce: str, body: bytes) -> str:
    msg = f"{VERSION}-response\n{nonce}\n{hashlib.sha256(body).hexdigest()}".encode()
    return hmac.new(k, msg, hashlib.sha256).hexdigest()


def sign_response_2(k: bytes, nonce: str, status: int, body: bytes) -> str:
    """v2 also binds the HTTP status, so a signed refusal cannot be replayed as a success (or the reverse)."""
    msg = f"{VERSION}-response-2\n{nonce}\n{int(status)}\n{hashlib.sha256(body).hexdigest()}".encode()
    return hmac.new(k, msg, hashlib.sha256).hexdigest()


def _request(job: dict) -> tuple[bytes, bytes, str, dict]:
    if not configured():
        raise RunnerError("runner_not_configured")
    k = key()
    body = json.dumps(job, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ts, nonce = str(int(time.time())), secrets.token_hex(16)
    headers = {"Content-Type": "application/json", "X-Runner-Timestamp": ts, "X-Runner-Nonce": nonce,
               "X-Runner-Signature": sign(k, ts, nonce, body)}
    return k, body, nonce, headers


def _verify(k: bytes, nonce: str, r: httpx.Response) -> dict:
    raw = r.content[:MAX_RESPONSE + 1]
    if len(raw) > MAX_RESPONSE:
        raise RunnerError("response_too_large")
    sig = r.headers.get("X-Runner-Signature", "")
    if not sig or not hmac.compare_digest(sig, sign_response(k, nonce, raw)):
        raise RunnerError("bad_response_signature")
    sig2 = r.headers.get("X-Runner-Signature-2", "")
    if not sig2 or not hmac.compare_digest(sig2, sign_response_2(k, nonce, r.status_code, raw)):
        raise RunnerError("bad_response_signature")
    try:
        d = json.loads(raw)
    except ValueError:
        raise RunnerError("bad_response") from None
    want = (os.environ.get("AGOS_RUNNER_CONTRACT") or "").strip().lower()
    if not want:
        from .bootstrap import production  # noqa: PLC0415
        if production():
            raise RunnerError("contract_not_pinned")
    got = str((d.get("runner") or {}).get("contract_sha", ""))
    if want and got != want:
        raise RunnerError("contract_mismatch")
    # review 2026-12-29 M-5: the contract sha names a document; the code sha names the runner.py and seccomp program
    # that enforce it (read from the deployed runner by scripts/deploy_runner.sh --pin)
    want_code = (os.environ.get("AGOS_RUNNER_CODE") or "").strip().lower()
    if not want_code:
        from .bootstrap import production  # noqa: PLC0415
        if production():
            raise RunnerError("code_not_pinned")
    got_code = str((d.get("runner") or {}).get("code_sha", ""))
    if want_code and got_code != want_code:
        raise RunnerError("code_mismatch")
    if r.status_code != 200:
        raise RunnerError(f"refused ({r.status_code}): {str(d.get('error', ''))[:200]}", r.status_code, d)
    return d


async def _post(path: str, job: dict, timeout_s: float) -> dict:
    k, body, nonce, headers = _request(job)
    try:
        async with httpx.AsyncClient(timeout=timeout_s + 15, transport=TRANSPORT, follow_redirects=False) as c:
            r = await c.post(url() + path, content=body, headers=headers)
    except httpx.HTTPError as e:
        raise RunnerError(f"unreachable: {type(e).__name__}") from None
    return _verify(k, nonce, r)


def _blocking(make):
    """Run make() (a coroutine factory) to completion on its own event loop in a worker thread, so a synchronous
    caller (tool discovery) can use the one signed transport above whether or not its thread runs a loop."""
    box: dict = {}

    def work():
        try:
            box["v"] = asyncio.run(make())
        except BaseException as e:  # noqa: BLE001  re-raised in the caller
            box["e"] = e
    t = threading.Thread(target=work, name="runner-sync", daemon=True)
    t.start()
    t.join()
    if "e" in box:
        raise box["e"]
    return box["v"]


async def _guarded(kind: str, code: str, timeout_s: int, send) -> dict:
    """Every job a run sends to the runner passes through exec_guard.slot() when ALLOW_CODE_EXEC=1, exactly like a
    sandbox job (audit 2026-12-27 H-3: the runner path skipped it, so a token's identity, its rate limit and daily
    quotas, the concurrency caps and the host-load breaker did not apply). The guard's timeout (cut to the identity's
    remaining daily seconds) replaces the caller's; a refusal is a RunnerError the callers already report."""
    from . import exec_guard  # noqa: PLC0415
    if not exec_guard.active():
        return await send(int(timeout_s))
    try:
        async with exec_guard.slot({"language": kind, "code": code, "timeout_s": int(timeout_s)},
                                   kind="runner:" + kind) as t:
            t0 = time.monotonic()
            try:
                d = await send(int(t["payload"]["timeout_s"]))
            except RunnerError as e:
                failure = "sandbox_unavailable" if not e.status or e.status >= 500 else f"runner_http_{e.status}"
                t["result"] = {"failure": failure, "elapsed_s": round(time.monotonic() - t0, 2)}
                raise
            t["result"] = {"elapsed_s": round(time.monotonic() - t0, 2), "exit": d.get("exit"),
                           "timed_out": bool(d.get("timed_out"))}
            return d
    except exec_guard.Denied as e:
        raise RunnerError(e.as_result()["message"] or f"exec_guard:{e.reason}", 429) from None


async def run_python(program: str, timeout_s: int = 60) -> dict:
    """{"exit", "stdout", "stderr", "timed_out"} of a Python program run in isolation on the runner."""
    d = await _guarded("python", program, timeout_s, lambda t: _post(
        "/v1/jobs", {"kind": "python", "code": program, "timeout_s": t}, t))
    return {"exit": d.get("exit"), "stdout": str(d.get("stdout", "")), "stderr": str(d.get("stderr", ""))[-4000:],
            "timed_out": bool(d.get("timed_out")), "runner": d.get("runner")}


async def run_oss(project: str, entry: str, args: dict, *, tree_sha: str, timeout_s: int = 60) -> dict:
    """{"ok", "result" | "error", ...}: a declared entry of an imported project, called on the runner."""
    a = args if isinstance(args, dict) else {}
    return await _guarded("oss_tool", f"{project}:{entry}:{json.dumps(a, sort_keys=True, default=str)}", timeout_s,
                          lambda t: _post("/v1/jobs", {"kind": "oss_tool", "project": project, "entry": entry,
                                                       "args": a, "tree_sha": tree_sha, "timeout_s": t}, t))


def list_pip(timeout_s: int = 60) -> dict:
    """{"tools": [{"dist", "version", "ep", "entry", "decl", "record_sha"}], "errors": [...]}: the agos pip tools
    installed in the runner image. The runner imports them in a job's child process; agos never imports them."""
    d = _blocking(lambda: _post("/v1/jobs", {"kind": "pip_list", "timeout_s": int(timeout_s)}, timeout_s))
    if not d.get("ok"):
        raise RunnerError(f"pip_list failed: {str(d.get('error'))[:200]}")
    return {"tools": list(d.get("tools") or []), "errors": list(d.get("errors") or []), "runner": d.get("runner")}


async def run_pip(dist: str, entry: str, args: dict, *, record_sha: str, timeout_s: int = 60) -> dict:
    """{"ok", "result" | "error", "record_sha", ...}: one agos pip tool called on the runner."""
    a = args if isinstance(args, dict) else {}
    return await _guarded("pip_tool", f"{dist}:{entry}:{json.dumps(a, sort_keys=True, default=str)}", timeout_s,
                          lambda t: _post("/v1/jobs", {"kind": "pip_tool", "dist": dist, "entry": entry,
                                                       "args": a, "record_sha": record_sha, "timeout_s": t}, t))


async def ping() -> dict:
    t = time.monotonic()
    d = await _post("/v1/jobs", {"kind": "ping"}, 10)
    return {"ok": bool(d.get("ok")), "runner": d.get("runner"), "ms": round((time.monotonic() - t) * 1000, 1)}


def status() -> dict:
    u = url()
    return {"configured": configured(), "url_set": bool(u), "key_set": bool(key()), "url_ok": _url_ok(u) if u else None,
            "contract_pinned": bool(os.environ.get("AGOS_RUNNER_CONTRACT")),
            "code_pinned": bool(os.environ.get("AGOS_RUNNER_CODE"))}
