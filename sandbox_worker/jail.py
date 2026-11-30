"""Pure rules of the AGOS execution sandbox (no FastAPI import, so CI tests them directly).

The sandbox container has no network at all (compose `network_mode: none`) and no secrets. Each workspace runs as its
own Unix uid (20000-29999, derived from the workspace id) in a 0700 directory, so one run cannot read another's files
or signal its processes. Every command has CPU, memory, file-size, process-count and wall-clock limits.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import resource
import time

WORK_ROOT = os.environ.get("SANDBOX_WORK_ROOT", "/work")
UID_BASE, UID_SPAN = 20000, 10000
MAX_TIMEOUT_S = 120
MAX_OUTPUT = 40_000
MAX_FILE_READ = 400_000
MAX_FILE_WRITE = 2_000_000
LANGUAGES = {"python": ["python3", "-I", "-u"], "bash": ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail"]}
_WS = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


def sign(secret: str, body: bytes, ts: int) -> str:
    return hmac.new(secret.encode(), str(ts).encode() + b"." + body, hashlib.sha256).hexdigest()


def verify_signature(secret: str, body: bytes, ts: int, sig: str, now: float | None = None, skew: int = 120) -> bool:
    if not secret or abs((now or time.time()) - ts) > skew:
        return False
    return hmac.compare_digest(sign(secret, body, ts), sig or "")


def workspace_ok(ws: str) -> bool:
    return bool(_WS.match(ws or ""))


def uid_for(ws: str) -> int:
    return UID_BASE + int(hashlib.sha256(ws.encode()).hexdigest()[:8], 16) % UID_SPAN


def ws_dir(ws: str) -> str:
    return os.path.join(WORK_ROOT, ws)


def safe_path(ws: str, rel: str) -> str | None:
    """Absolute path of `rel` inside the workspace, or None if it escapes it (.., absolute, symlink outside)."""
    if not rel or "\x00" in rel or len(rel) > 300:
        return None
    root = os.path.realpath(ws_dir(ws))
    p = os.path.realpath(os.path.join(root, rel.lstrip("/")))
    return p if p == root or p.startswith(root + os.sep) else None


def limits(cpu_s: int, mem_mb: int = 1024, fsize_mb: int = 100, nproc: int = 64):
    """preexec_fn for the child: hard limits, then the workspace uid is set by the caller."""
    def apply():
        resource.setrlimit(resource.RLIMIT_CPU, (cpu_s, cpu_s))
        resource.setrlimit(resource.RLIMIT_AS, (mem_mb * 2**20, mem_mb * 2**20))
        resource.setrlimit(resource.RLIMIT_FSIZE, (fsize_mb * 2**20, fsize_mb * 2**20))
        resource.setrlimit(resource.RLIMIT_NPROC, (nproc, nproc))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        os.setsid()
    return apply


def clip(s: str, n: int = MAX_OUTPUT) -> str:
    return s if len(s) <= n else s[: n // 2] + f"\n...[قُطع {len(s) - n} حرفًا]...\n" + s[-n // 2:]


def listing(ws: str, limit: int = 200) -> list[dict]:
    root = ws_dir(ws)
    out = []
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if not x.startswith(".")]
        for f in files:
            p = os.path.join(d, f)
            try:
                out.append({"path": os.path.relpath(p, root), "size": os.lstat(p).st_size})
            except OSError:
                continue
            if len(out) >= limit:
                return out
    return out


def kill_uid(uid: int) -> int:
    """SIGKILL every process left by a workspace uid (a job's children must not outlive it). Returns how many."""
    import signal
    n = 0
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            with open(f"/proc/{pid}/status") as f:
                line = next((ln for ln in f if ln.startswith("Uid:")), "")
            if line and int(line.split()[1]) == uid:
                os.kill(int(pid), signal.SIGKILL)
                n += 1
        except (OSError, ValueError, StopIteration):
            continue
    return n
