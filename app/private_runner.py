"""Private runner client: jobs that must not run inside the app process go to the owner's private runner
(service code: github.com/vxxxvy/All-hand-private, runner/; protocol and contract: docs/PRIVATE_RUNNER.md).

Configuration (environment only; nothing is stored in the repository):
  AGOS_RUNNER_URL       e.g. http://runner:8100 (the compose service on an internal network). Plain http is
                        accepted only for a single-label host (a compose service), localhost or a private address;
                        anything else must be https.
  AGOS_RUNNER_KEY       the shared HMAC key (>= 32 characters), or AGOS_RUNNER_KEY_FILE pointing to a file with it.
  AGOS_RUNNER_CONTRACT  optional sha256 of the runner's contract.json: a runner reporting another contract is refused.

Every request is signed: X-Runner-Timestamp, X-Runner-Nonce (random, single use) and
X-Runner-Signature = hex HMAC-SHA256(key, "agos-runner-v1\\n<ts>\\n<nonce>\\n<sha256(body)>"). The runner refuses an
old timestamp (> 60 s), a reused nonce and a wrong signature. Its response is signed over the request's nonce
(X-Runner-Signature = HMAC(key, "agos-runner-v1-response\\n<nonce>\\n<sha256(body)>")), so a reply cannot be forged or
replayed onto another request; an unsigned or mis-signed reply is refused here. No secret, environment variable or
vault value is ever sent: a job carries only its code (or the oss entry), its arguments and its limits.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import time
from urllib.parse import urlsplit

import httpx

VERSION = "agos-runner-v1"
MAX_RESPONSE = 4 * 2**20
TRANSPORT = None  # tests: an httpx transport standing in for the runner


class RunnerError(Exception):
    pass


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


async def _post(path: str, job: dict, timeout_s: float) -> dict:
    if not configured():
        raise RunnerError("runner_not_configured")
    k = key()
    body = json.dumps(job, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ts, nonce = str(int(time.time())), secrets.token_hex(16)
    headers = {"Content-Type": "application/json", "X-Runner-Timestamp": ts, "X-Runner-Nonce": nonce,
               "X-Runner-Signature": sign(k, ts, nonce, body)}
    try:
        async with httpx.AsyncClient(timeout=timeout_s + 15, transport=TRANSPORT, follow_redirects=False) as c:
            r = await c.post(url() + path, content=body, headers=headers)
    except httpx.HTTPError as e:
        raise RunnerError(f"unreachable: {type(e).__name__}") from None
    raw = r.content[:MAX_RESPONSE + 1]
    if len(raw) > MAX_RESPONSE:
        raise RunnerError("response_too_large")
    sig = r.headers.get("X-Runner-Signature", "")
    if not sig or not hmac.compare_digest(sig, sign_response(k, nonce, raw)):
        raise RunnerError("bad_response_signature")
    try:
        d = json.loads(raw)
    except ValueError:
        raise RunnerError("bad_response") from None
    if r.status_code != 200:
        raise RunnerError(f"refused ({r.status_code}): {str(d.get('error', ''))[:200]}")
    want = (os.environ.get("AGOS_RUNNER_CONTRACT") or "").strip().lower()
    got = str((d.get("runner") or {}).get("contract_sha", ""))
    if want and got != want:
        raise RunnerError("contract_mismatch")
    return d


async def run_python(program: str, timeout_s: int = 60) -> dict:
    """{"exit", "stdout", "stderr", "timed_out"} of a Python program run in isolation on the runner."""
    d = await _post("/v1/jobs", {"kind": "python", "code": program, "timeout_s": int(timeout_s)}, timeout_s)
    return {"exit": d.get("exit"), "stdout": str(d.get("stdout", "")), "stderr": str(d.get("stderr", ""))[-4000:],
            "timed_out": bool(d.get("timed_out")), "runner": d.get("runner")}


async def run_oss(project: str, entry: str, args: dict, *, tree_sha: str, timeout_s: int = 60) -> dict:
    """{"ok", "result" | "error", ...}: a declared entry of an imported project, called on the runner."""
    return await _post("/v1/jobs", {"kind": "oss_tool", "project": project, "entry": entry,
                                    "args": args if isinstance(args, dict) else {}, "tree_sha": tree_sha,
                                    "timeout_s": int(timeout_s)}, timeout_s)


async def ping() -> dict:
    t = time.monotonic()
    d = await _post("/v1/jobs", {"kind": "ping"}, 10)
    return {"ok": bool(d.get("ok")), "runner": d.get("runner"), "ms": round((time.monotonic() - t) * 1000, 1)}


def status() -> dict:
    u = url()
    return {"configured": configured(), "url_set": bool(u), "key_set": bool(key()), "url_ok": _url_ok(u) if u else None,
            "contract_pinned": bool(os.environ.get("AGOS_RUNNER_CONTRACT"))}
