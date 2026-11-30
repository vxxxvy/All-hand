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


# ------------------------------------------------------------------ per-request limits (sent by the app's exec guard)
MAX_MEM_MB, MIN_MEM_MB = 1024, 64
MAX_NPROC, MIN_NPROC = 64, 8
MAX_FSIZE_MB = 100


def clamp(v, lo: int, hi: int, default: int) -> int:
    try:
        v = int(v)
    except (TypeError, ValueError):
        return default
    return max(lo, min(v, hi))


def run_limits(req: dict, env_disk_mb: int = 0) -> dict:
    """Limits of one /exec. Without the new fields every value is what the sandbox always used (1 GB, 64 processes,
    100 MB files, no workspace quota), so callers that do not send them see no change."""
    disk = clamp(req.get("disk_mb"), 0, 100_000, env_disk_mb) if req.get("disk_mb") is not None else env_disk_mb
    fsize = MAX_FSIZE_MB if not disk else max(1, min(MAX_FSIZE_MB, disk))
    return {"mem_mb": clamp(req.get("mem_mb"), MIN_MEM_MB, MAX_MEM_MB, MAX_MEM_MB),
            "nproc": clamp(req.get("nproc"), MIN_NPROC, MAX_NPROC, MAX_NPROC),
            "fsize_mb": fsize, "disk_mb": disk,
            "min_free_mb": clamp(req.get("min_free_mb"), 0, 1_000_000, 0)}


ENTRY_BYTES = 16384  # each file or directory is charged at least this much: 20 000 empty files cost inodes too


def dir_size(path: str, cap: int | None = None) -> int:
    """Bytes charged under `path`: blocks used, with at least ENTRY_BYTES per entry (symlinks not followed, sparse
    holes free). Stops early once above `cap`."""
    total = 0
    for d, dirs, files in os.walk(path):
        for name in files + dirs:
            try:
                total += max(os.lstat(os.path.join(d, name)).st_blocks * 512, ENTRY_BYTES)
            except OSError:
                continue
        if cap is not None and total > cap:
            return total
    return total


def free_mb(path: str) -> int:
    import shutil
    try:
        return shutil.disk_usage(path).free // 2**20
    except OSError:
        return -1


def reset_workspace(ws: str) -> None:
    """Empties a workspace that went over its quota (the directory itself stays, owned by the workspace uid)."""
    import shutil
    root = ws_dir(ws)
    for name in os.listdir(root):
        p = os.path.join(root, name)
        if os.path.isdir(p) and not os.path.islink(p):
            shutil.rmtree(p, ignore_errors=True)
        else:
            try:
                os.remove(p)
            except OSError:
                pass
