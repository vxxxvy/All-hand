#!/usr/bin/env python3
"""Probe the volume that holds AGOS receipts (docs/architecture/RECEIPTS_STORAGE.md) for what the receipts rely on.

Run it ON THE PRODUCTION HOST, against the real data directory (default /data/vault), from every container that
mounts it if there are several:

    python3 scripts/receipts_volume_check.py /data/vault            # standalone checks (no app import)
    python3 scripts/receipts_volume_check.py /data/vault --app      # plus the real SystemLedger, from the repo root
    python3 scripts/receipts_volume_check.py /data/vault --json     # machine-readable report

It writes only inside a fresh sub-directory `.receipts_volume_check.<pid>` of the target and removes it at the end.
It never touches receipts_system*.jsonl or receipts_runs/. Exit status: 0 when no check FAILs (WARN allowed; with
--strict a WARN fails too), 1 otherwise.

Checks:
  filesystem   the mount's type: tmpfs/ramfs FAIL (not durable); overlay WARN (the container's layer, lost when the
               container is recreated); nfs/cifs/smb/fuse WARN (flock, fsync and timestamps depend on server and mount
               options; see the doc); others PASS.
  fsync        fsync and fdatasync of a file, fsync of the directory, succeed.
  rename       tmp + fsync + rename over + dir fsync: the new content and a new inode at the path, the old fd still
               reads the old content (what the seals and rotation rely on).
  flock        an exclusive flock held by ANOTHER PROCESS blocks this one (LOCK_NB fails), and is granted once released;
               two open file descriptions in one process exclude each other too.
  appenders    N processes append M hash-linked lines each under flock + O_APPEND + fsync: every line whole, no fork,
               one chain of N*M lines.
  timestamps   the ctime granularity, compared with the receipts' racy window (RACY_NS, 2 s).
  app          (--app) N processes append to a real SystemLedger with tiny segments: one verified chain across segments.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import time

RACY_NS = 2_000_000_000
NOT_DURABLE = {"tmpfs", "ramfs", "devtmpfs"}
CONTAINER_LAYER = {"overlay", "overlayfs", "aufs"}
NETWORK = ("nfs", "nfs4", "cifs", "smb3", "smbfs", "fuse", "9p", "virtiofs", "glusterfs", "ceph", "lustre", "gpfs")


def mount_of(path: str) -> dict:
    path = os.path.realpath(path)
    best = {"mount": "/", "fstype": "unknown", "options": ""}
    try:
        with open("/proc/self/mounts", encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if len(parts) < 4:
                    continue
                mnt = parts[1].replace("\\040", " ")
                if (path == mnt or path.startswith(mnt.rstrip("/") + "/")) and len(mnt) >= len(best["mount"]):
                    best = {"mount": mnt, "fstype": parts[2], "options": parts[3], "source": parts[0]}
    except OSError:
        pass
    return best


def check_filesystem(target: str) -> tuple[str, str, dict]:
    m = mount_of(target)
    t = m["fstype"].lower()
    if t in NOT_DURABLE:
        return "FAIL", f"{t}: in memory, receipts do not survive a restart", m
    if t in CONTAINER_LAYER:
        return "WARN", f"{t}: the container's own layer, lost when the container is recreated; use a volume", m
    if t.startswith(NETWORK):
        return "WARN", f"{t}: network/shared filesystem; flock, fsync and ctime depend on server and options", m
    return "PASS", t, m


def check_fsync(d: str) -> tuple[str, str, dict]:
    p = os.path.join(d, "fsync.bin")
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    t0 = time.perf_counter()
    try:
        os.write(fd, b"x" * 4096)
        os.fsync(fd)
        os.fdatasync(fd) if hasattr(os, "fdatasync") else None
    finally:
        os.close(fd)
    file_ms = (time.perf_counter() - t0) * 1000
    dfd = os.open(d, os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)
    with open(p, "rb") as f:
        ok = f.read() == b"x" * 4096
    return ("PASS" if ok else "FAIL"), f"file+dir fsync ok, {file_ms:.1f} ms", {"fsync_ms": round(file_ms, 2)}


def check_rename(d: str) -> tuple[str, str, dict]:
    p = os.path.join(d, "seal.json")
    with open(p, "wb") as f:
        f.write(b"old")
        f.flush()
        os.fsync(f.fileno())
    old = open(p, "rb")
    ino_old = os.fstat(old.fileno()).st_ino
    tmp = p + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.write(fd, b"new")
    os.fsync(fd)
    os.close(fd)
    os.replace(tmp, p)
    dfd = os.open(d, os.O_RDONLY)
    os.fsync(dfd)
    os.close(dfd)
    with open(p, "rb") as f:
        now = f.read()
    ino_new = os.stat(p).st_ino
    still = old.read()
    old.close()
    ok = now == b"new" and ino_new != ino_old and still == b"old" and not os.path.exists(tmp)
    return ("PASS" if ok else "FAIL"), ("atomic replace, new inode, old fd unaffected" if ok else
                                       f"content={now!r} inode_changed={ino_new != ino_old} old_fd={still!r}"), {}


HOLD = r"""
import fcntl, os, sys, time
fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)
fcntl.flock(fd, fcntl.LOCK_EX)
print("locked", flush=True)
sys.stdin.readline()
fcntl.flock(fd, fcntl.LOCK_UN)
print("released", flush=True)
"""


def _try_lock(path: str) -> bool:
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return True
    except BlockingIOError:
        return False
    finally:
        os.close(fd)


def check_flock(d: str) -> tuple[str, str, dict]:
    p = os.path.join(d, "lock")
    child = subprocess.Popen([sys.executable, "-c", HOLD, p], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "locked"
        blocked = not _try_lock(p)  # another process holds it: must be refused
        child.stdin.write("\n")
        child.stdin.flush()
        assert child.stdout.readline().strip() == "released"
        granted = _try_lock(p)
    finally:
        child.kill() if child.poll() is None else None
        child.wait(10)
    a = os.open(p, os.O_RDWR)
    b = os.open(p, os.O_RDWR)
    try:
        fcntl.flock(a, fcntl.LOCK_EX)
        try:
            fcntl.flock(b, fcntl.LOCK_EX | fcntl.LOCK_NB)
            same_process = False
        except BlockingIOError:
            same_process = True
    finally:
        os.close(a)
        os.close(b)
    ok = blocked and granted and same_process
    return ("PASS" if ok else "FAIL"), (f"cross-process exclusive={blocked}, granted after release={granted}, "
                                       f"open-file-descriptions exclusive={same_process}"), {}


APPEND = r"""
import fcntl, hashlib, json, os, sys
path, who, n = sys.argv[1], sys.argv[2], int(sys.argv[3])
for i in range(n):
    fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        with open(path, "rb") as f:
            lines = [x for x in f.read().split(b"\n") if x.strip()]
        prev = json.loads(lines[-1])["h"] if lines else "0" * 64
        body = {"seq": len(lines) + 1, "who": who, "i": i, "prev": prev, "pad": "p" * 300}
        body["h"] = hashlib.sha256((prev + json.dumps(body, sort_keys=True)).encode()).hexdigest()
        os.write(fd, (json.dumps(body) + "\n").encode())
        os.fsync(fd)
    finally:
        os.close(fd)
"""


def check_appenders(d: str, procs: int, each: int) -> tuple[str, str, dict]:
    p = os.path.join(d, "chain.jsonl")
    t0 = time.perf_counter()
    ps = [subprocess.Popen([sys.executable, "-c", APPEND, p, f"w{k}", str(each)]) for k in range(procs)]
    codes = [x.wait(300) for x in ps]
    secs = time.perf_counter() - t0
    prev, bad = "0" * 64, []
    with open(p, "rb") as f:
        lines = [x for x in f.read().split(b"\n") if x.strip()]
    for k, raw in enumerate(lines, 1):
        try:
            rec = json.loads(raw)
        except ValueError:
            bad.append(f"line {k} torn")
            break
        h = rec.pop("h")
        if rec["seq"] != k or rec["prev"] != prev or \
                hashlib.sha256((prev + json.dumps(rec, sort_keys=True)).encode()).hexdigest() != h:
            bad.append(f"fork or bad link at line {k}")
            break
        prev = h
    ok = not bad and len(lines) == procs * each and all(c == 0 for c in codes)
    return ("PASS" if ok else "FAIL"), (f"{len(lines)}/{procs * each} lines, one chain, {secs:.1f} s" if ok else
                                       "; ".join(bad) or f"{len(lines)}/{procs * each} lines, exit {codes}"), \
        {"lines": len(lines), "seconds": round(secs, 2)}


def check_timestamps(d: str) -> tuple[str, str, dict]:
    p = os.path.join(d, "ts")
    open(p, "w").close()
    seen = []
    end = time.time() + 1.0
    while time.time() < end:
        with open(p, "a") as f:
            f.write("x")
        seen.append(os.stat(p).st_ctime_ns)
    steps = sorted({b - a for a, b in zip(sorted(set(seen)), sorted(set(seen))[1:])})
    gran = steps[0] if steps else 10 ** 9
    if gran * 2 > RACY_NS:
        return "WARN", f"ctime granularity ~{gran / 1e6:.0f} ms: too coarse for the {RACY_NS / 1e9:.0f} s racy window", \
            {"ctime_granularity_ns": gran}
    return "PASS", f"ctime granularity ~{gran / 1e6:.1f} ms (racy window {RACY_NS / 1e9:.0f} s)", \
        {"ctime_granularity_ns": gran}


APP = r"""
import os, sys
sys.path.insert(0, sys.argv[3])
from app import boot  # noqa: F401  the services' start-up: installs the interfaces of app/ports.py
from app import receipts
led = receipts.SystemLedger(sys.argv[1])
for i in range(int(sys.argv[2])):
    led.add("probe", None, True, f"{os.getpid()} {i}", "", excerpt=False)
"""


def check_app(d: str, procs: int, each: int) -> tuple[str, str, dict]:
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if not os.path.isdir(os.path.join(root, "app")):
        return "WARN", "app/ not found next to scripts/: run from the repository", {}
    p = os.path.join(d, "receipts_system.jsonl")
    # A throwaway ledger in the probe's own directory: signed with a random probe key in legacy mode and never
    # anchored, so the probe can neither touch nor be confused with the production key authority or anchor.
    probe_env = {"AGOS_KEY_AUTHORITY": "legacy-kek", "AGOS_BYOK_KEK": secrets.token_hex(32), "AGOS_ANCHOR": "off"}
    env = {**os.environ, "AGOS_RECEIPTS_SEGMENT_RECORDS": "7", "PYTHONPATH": root, **probe_env}
    ps = [subprocess.Popen([sys.executable, "-c", APP, p, str(each), root], env=env, cwd=root) for _ in range(procs)]
    codes = [x.wait(600) for x in ps]
    sys.path.insert(0, root)
    os.environ["AGOS_RECEIPTS_SEGMENT_RECORDS"] = "7"
    os.environ.update(probe_env)
    from app import boot  # noqa: F401,PLC0415  the services' start-up (app/ports.py)
    from app import receipts  # noqa: PLC0415
    led = receipts.SystemLedger(p)
    ok_chain, at = led.verify()
    n = len(led.all())
    ok = ok_chain and n == procs * each and all(c == 0 for c in codes)
    return ("PASS" if ok else "FAIL"), (f"{n}/{procs * each} receipts, {len(led._sealed())} sealed segments, chain ok"
                                       if ok else f"chain_ok={ok_chain} at={at} receipts={n} exit={codes}"), {}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("target", nargs="?", default="/data/vault")
    ap.add_argument("--procs", type=int, default=4)
    ap.add_argument("--each", type=int, default=100)
    ap.add_argument("--app", action="store_true", help="also run the real SystemLedger (from the repository)")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--strict", action="store_true", help="a WARN fails too")
    a = ap.parse_args()
    if not os.path.isdir(a.target) or not os.access(a.target, os.W_OK):
        print(f"FAIL target {a.target!r} is not a writable directory", file=sys.stderr)
        return 1
    d = tempfile.mkdtemp(prefix=f".receipts_volume_check.{os.getpid()}.", dir=a.target)
    report = {"target": os.path.realpath(a.target), "host": os.uname().nodename, "at": time.time(), "checks": {}}
    checks = [("filesystem", lambda: check_filesystem(a.target)), ("fsync", lambda: check_fsync(d)),
              ("rename", lambda: check_rename(d)), ("flock", lambda: check_flock(d)),
              ("appenders", lambda: check_appenders(d, a.procs, a.each)), ("timestamps", lambda: check_timestamps(d))]
    if a.app:
        checks.append(("app", lambda: check_app(d, a.procs, max(10, a.each // 4))))
    try:
        for name, fn in checks:
            try:
                status, detail, extra = fn()
            except Exception as e:  # noqa: BLE001  a check that cannot run is a failure, with its reason
                status, detail, extra = "FAIL", f"{type(e).__name__}: {e}", {}
            report["checks"][name] = {"status": status, "detail": detail, **extra}
            if not a.json:
                print(f"{status:4}  {name:11} {detail}", flush=True)
    finally:
        shutil.rmtree(d, ignore_errors=True)
    states = [c["status"] for c in report["checks"].values()]
    failed = "FAIL" in states or (a.strict and "WARN" in states)
    report["result"] = "FAIL" if failed else ("WARN" if "WARN" in states else "PASS")
    if a.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"result: {report['result']} ({report['target']} on {report['host']})")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
