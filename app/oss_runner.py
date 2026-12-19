"""OSS task runner: the Execution step after app/oss_controller.Worker.admit (docs/environment/OSS_RUNNER.md).

Any open-source project, tool or agent, including ones that may be hostile, is handled the same way. Its code is
never trusted, so it never runs on the controller and never runs with the runner's privileges:

  1. admit      the signed envelope goes through Worker.admit (signature, freshness, atomic single-use nonce,
                schema and ceilings, enforced egress, readiness for `import`). A refusal ends here: nothing runs.
  2. confine    every command runs inside the worker network namespace (deploy/netns/agos-netns.sh: no route,
                no DNS, nftables drop by default, only the proxy port is reachable) as uid/gid 65534 with no
                capabilities, an empty bounding set, no_new_privs, a clean environment, and kernel rlimits taken
                from the task (address space, processes, file size, open files, CPU seconds, no core dumps).
                A wall-clock deadline kills the whole process group. On a systemd/cgroup-v2 host each step also
                runs in its own transient scope (CPUQuota, MemoryMax without swap, TasksMax), and the scope is
                killed after the step, so a process that called setsid() or daemonized does not survive it.
  3. egress     for the duration of the task only, app/egress_proxy listens on the namespace's single reachable
                address with exactly the task's allow_hosts. It resolves names itself and refuses IP literals,
                non-global addresses, SNI mismatches and every host outside that list. No proxy, no network.
  4. receipts   start, every step, and the end are appended to the hash-chained ledger, with the digest of the
                result and of the proxy decision log. A failure is a receipt with ok=false, never silence.

Modes:
  dry-run   nothing is executed: the receipt records the exact plan (argv, limits, allowlist).
  mirror    oss_mirror builds a restorable bundle (full history, LFS, submodules) through the proxy, then
            verifies it inside the sandbox without network.
  import    mirror + verify + restore of a working tree with the network forbidden. Admission already required
            ENVIRONMENT_READY (owner-approved Gates A-H), so this mode stays closed until the owner opens it.

The runner itself needs root (ip netns exec), and refuses to start in `netns-proxy` mode if the namespace and its
nftables table are not actually there.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from cryptography.hazmat.primitives.serialization import load_pem_public_key

from app import oss_controller as oc
from app.oss_nonces import SqliteNonceStore
from app.receipts import Ledger

ROOT = Path(__file__).resolve().parents[1]
NS = os.environ.get("AGOS_NETNS", "agos-w")
PROXY_HOST, PROXY_PORT = "10.203.0.1", 3128
UNPRIV_UID = 65534
TASK_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
UNPRIV = ["setpriv", f"--reuid={UNPRIV_UID}", f"--regid={UNPRIV_UID}", "--clear-groups", "--inh-caps=-all",
          "--bounding-set=-all", "--no-new-privs", "--"]
# what the kernel enforces per task. rlimits alone bound memory per process and processes per uid (65534 is shared),
# and cannot bound CPU; with a cgroup (systemd-run --scope) the whole task tree gets CPUQuota, MemoryMax (no swap)
# and TasksMax of its own. Without one, `cpus` is reported as not enforced rather than claimed.
ENFORCED = ("memory_mb", "pids", "disk_mb", "wall_seconds")
UNIT = re.compile(r"^agos-oss-[A-Za-z0-9_.-]{1,80}$")


def cgroup_available() -> bool:
    """systemd as PID 1 with the unified (v2) hierarchy: the only setup the runner trusts for per-task cgroups."""
    try:
        comm = Path("/proc/1/comm").read_text().strip()
    except OSError:
        return False
    return comm == "systemd" and Path("/sys/fs/cgroup/cgroup.controllers").exists() and bool(shutil.which("systemd-run"))


def cgroup_prefix(limits: dict, unit: str) -> list[str]:
    """A transient scope for one step: every process the step forks is inside it, whatever uid it runs as."""
    if not UNIT.match(unit):
        raise RunFailed("bad-unit-name")
    return ["systemd-run", "--scope", "--quiet", "--collect", f"--unit={unit}",
            f"-p", f"CPUQuota={int(limits['cpus']) * 100}%",
            "-p", f"MemoryMax={int(limits['memory_mb'])}M", "-p", "MemorySwapMax=0",
            "-p", f"TasksMax={int(limits['pids'])}", "--"]


class RunFailed(Exception):
    pass


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sandbox_argv(cmd: list[str], limits: dict, *, home: str, ns: str = NS, unit: str | None = None) -> list[str]:
    """The full argv that confines `cmd`: cgroup scope (when `unit`), namespace, rlimits, unprivileged identity,
    clean environment."""
    mem = int(limits["memory_mb"]) * 1024 * 1024
    disk = int(limits["disk_mb"]) * 1024 * 1024
    return ((cgroup_prefix(limits, unit) if unit else []) + ["ip", "netns", "exec", ns,
             "prlimit", f"--as={mem}", f"--nproc={int(limits['pids'])}", f"--fsize={disk}", "--nofile=4096",
             f"--cpu={int(limits['wall_seconds'])}", "--core=0", "--"]
            + UNPRIV
            + ["env", "-i", "PATH=/usr/bin:/bin", f"HOME={home}", "LC_ALL=C", "GIT_TERMINAL_PROMPT=0",
               "GIT_CONFIG_NOSYSTEM=1", "GIT_ASKPASS=/bin/true"]
            + list(cmd))


def run_confined(argv: list[str], timeout: int) -> subprocess.CompletedProcess:
    """Run with a hard deadline that kills the whole process group (git and every helper it spawned)."""
    p = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd="/",
                         start_new_session=True)
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(p.pid, signal.SIGKILL)
        out, err = p.communicate()
        return subprocess.CompletedProcess(argv, -9, out, (err or "") + "\nagos: wall-clock limit reached")
    return subprocess.CompletedProcess(argv, p.returncode, out, err)


def reap_unit(unit: str | None) -> None:
    """Kill everything left in the step's scope. A process that called setsid() or daemonized is out of the
    process group, never out of the cgroup: after every step, success or not, nothing of it survives."""
    if not unit:
        return
    scope = f"{unit}.scope"  # systemd-run --scope --unit=X creates X.scope; a bare X would mean X.service
    for cmd in (["systemctl", "kill", "--signal=SIGKILL", scope], ["systemctl", "stop", scope]):
        subprocess.run(cmd, capture_output=True, text=True, timeout=30)


def quota_mount(work: Path, disk_mb: int) -> str:
    """Bound the whole task, not just each file: the work directory is its own ext4 filesystem of `disk_mb`,
    loop-mounted nosuid,nodev,noexec and owned by the sandbox uid. Writing past it fails with ENOSPC; nothing
    checked out of an untrusted repository can be executed or setuid from it. Returns the mechanism name."""
    img = work.parent / f"{work.name}.img"
    if img.exists():
        raise RunFailed("task image already exists")
    with open(img, "xb") as f:
        os.fchmod(f.fileno(), 0o600)
        f.truncate(int(disk_mb) * 1024 * 1024)  # sparse: costs only what the task writes
    for cmd in (["mkfs.ext4", "-q", "-F", "-m", "0", "-E", f"root_owner={UNPRIV_UID}:{UNPRIV_UID}", str(img)],
                ["mount", "-o", "loop,nosuid,nodev,noexec", str(img), str(work)]):
        cp = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if cp.returncode != 0:
            raise RunFailed(f"disk quota: {cmd[0]} failed: {(cp.stderr or '').strip()[-200:]}")
    return "loop-ext4"


def quota_release(work: Path) -> bool:
    """Unmount a task's filesystem and delete its image (the result has been collected). True if it was mounted."""
    img = work.parent / f"{work.name}.img"
    mounted = os.path.ismount(work)
    if mounted:
        cp = subprocess.run(["umount", str(work)], capture_output=True, text=True, timeout=60)
        if cp.returncode != 0:
            raise RunFailed(f"umount failed: {(cp.stderr or '').strip()[-200:]}")
    if img.exists():
        img.unlink()
    if work.exists():
        shutil.rmtree(work)
    return mounted


@contextlib.contextmanager
def proxy_session(allow_hosts: list[str], log_path: Path, listen=(PROXY_HOST, PROXY_PORT), python=sys.executable):
    """app.egress_proxy with exactly this task's allowlist, alive only while the task runs."""
    cfg = log_path.with_suffix(".allow.json")
    cfg.write_text(json.dumps({"allow_hosts": sorted(allow_hosts), "allow_ports": [443]}))
    log = open(log_path, "w")
    proc = subprocess.Popen([python, "-m", "app.egress_proxy", "--config", str(cfg),
                             "--listen", f"{listen[0]}:{listen[1]}"], cwd=ROOT, stdout=log, stderr=subprocess.STDOUT)
    try:
        for _ in range(100):
            if proc.poll() is not None:
                raise RunFailed("egress proxy exited at start")
            with contextlib.suppress(OSError), socket.create_connection(listen, timeout=0.5):
                break
            time.sleep(0.1)
        else:
            raise RunFailed("egress proxy did not come up")
        yield
    finally:
        if proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        log.close()


def netns_present(ns: str = NS) -> bool:
    r = subprocess.run(["ip", "netns", "exec", ns, "nft", "list", "table", "inet", "agos"],
                       capture_output=True, text=True)
    return r.returncode == 0 and "policy drop" in r.stdout


def _last_json(text: str) -> dict:
    for line in reversed((text or "").strip().splitlines()):
        with contextlib.suppress(ValueError):
            v = json.loads(line)
            if isinstance(v, dict):
                return v
    return {}


@dataclass
class Runner:
    worker: oc.Worker
    base: Path                                   # host state: tool/, tasks/<task_id>/, logs/
    execute: Callable[[list[str], int], subprocess.CompletedProcess] = run_confined
    proxy: Callable = proxy_session
    python_in_sandbox: str = "python3"
    chown: bool = field(default_factory=lambda: os.geteuid() == 0)
    cgroup: bool = field(default_factory=cgroup_available)
    reap: Callable[[str | None], None] = reap_unit
    quota: Callable[[Path, int], str] | None = None  # quota_mount on the runner host (the CLI turns it on)

    @property
    def ledger(self) -> Ledger:
        return self.worker.ledger

    def _unit(self, task_id: str, step: str) -> str | None:
        return f"agos-oss-{task_id}-{step}" if self.cgroup else None

    # ---------------------------------------------------------------- layout
    def _prepare(self, task_id: str, disk_mb: int = 0) -> tuple[Path, Path, Path]:
        base = Path(self.base)
        base.mkdir(parents=True, exist_ok=True)
        os.chmod(base, 0o711)  # traversable, not listable, by the sandbox uid
        tool = base / "tool"
        tool.mkdir(exist_ok=True)
        os.chmod(tool, 0o755)
        # the sandbox runs a root-owned, read-only copy: it cannot change the code that judges its own result
        shutil.copyfile(ROOT / "app" / "oss_mirror.py", tool / "oss_mirror.py")
        os.chmod(tool / "oss_mirror.py", 0o644)
        logs = base / "logs"
        logs.mkdir(exist_ok=True)
        os.chmod(logs, 0o700)
        tasks = base / "tasks"
        tasks.mkdir(exist_ok=True)
        os.chmod(tasks, 0o711)
        work = tasks / task_id
        if work.exists():
            raise RunFailed("task directory already exists")
        work.mkdir(mode=0o700)
        if self.quota:
            self.quota(work, disk_mb)
            os.chmod(work, 0o700)
        if self.chown:
            os.chown(work, UNPRIV_UID, UNPRIV_UID)
        return tool / "oss_mirror.py", work, logs

    def plan(self, task: dict, tool: str = "<tool>/oss_mirror.py", work: str = "<work>") -> list[dict]:
        py = [self.python_in_sandbox, "-I", "-S", tool]
        proxy = f"http://{PROXY_HOST}:{PROXY_PORT}"
        steps = [{"step": "mirror", "network": True,
                  "cmd": py + ["mirror", task["source"], "bundle", "--workroot", work, "--proxy", proxy]},
                 {"step": "verify", "network": False, "cmd": py + ["verify", "bundle", "--workroot", work]}]
        if task["mode"] == "import":
            steps.append({"step": "restore", "network": False,
                          "cmd": py + ["restore", "bundle", "checkout", "--workroot", work]})
        return steps

    # ---------------------------------------------------------------- run
    def run(self, envelope: dict) -> dict:
        task = self.worker.admit(envelope)  # refusal: receipted by the worker, raised, nothing runs
        sha = oc.task_sha256(task)
        tid = task["task_id"]
        lim = task["limits"]
        common = {"task_sha256": sha, "task_id": tid, "mode": task["mode"]}
        if not TASK_ID.match(str(tid)):
            self.ledger.add("execution", "oss_runner.end", False, input=common, output={"error": "bad-task-id"})
            raise RunFailed("bad-task-id")
        enforced = {"enforced": list(ENFORCED) + (["cpus"] if self.cgroup else []),
                    "not_enforced": [] if self.cgroup else ["cpus"],
                    "cgroup": "systemd-scope" if self.cgroup else None,
                    "disk": "per-task loop-ext4" if self.quota else "per-file only",
                    "identity": f"uid={UNPRIV_UID} caps=none no_new_privs", "netns": NS}
        if task["mode"] == "dry-run":
            steps = self.plan(task)
            out = {"result": "planned", "steps": [{"step": s["step"], "network": s["network"],
                                                   "argv": sandbox_argv(s["cmd"], lim, home="<work>",
                                                                        unit=self._unit(tid, s["step"]))}
                                                  for s in steps]}
            self.ledger.add("execution", "oss_runner.dry_run", True, input=common, output=out,
                            facts={"allow_hosts": task["allow_hosts"], **enforced})
            return {"ok": True, **common, **out}

        self.ledger.add("execution", "oss_runner.start", True, input=common,
                        facts={"allow_hosts": task["allow_hosts"], "limits": lim, **enforced})
        t0 = time.monotonic()
        results: dict = {}
        ok = False
        error = None
        proxy_log = None
        try:
            tool, work, logs = self._prepare(tid, int(lim["disk_mb"]))
            proxy_log = logs / f"{tid}.proxy.jsonl"
            deadline = t0 + int(lim["wall_seconds"])
            for step in self.plan(task, str(tool), str(work)):
                remaining = int(deadline - time.monotonic())
                if remaining <= 0:
                    raise RunFailed("wall-clock limit reached")
                argv = sandbox_argv(step["cmd"], lim, home=str(work), unit=self._unit(tid, step["step"]))
                unit = self._unit(tid, step["step"])
                try:
                    if step["network"]:
                        with self.proxy(task["allow_hosts"], proxy_log):
                            cp = self.execute(argv, remaining)
                    else:
                        cp = self.execute(argv, remaining)  # no proxy listening: the namespace has no way out
                finally:
                    self.reap(unit)
                full = _last_json(cp.stdout)
                # the receipt keeps the verdict, not the inventory: the full record is in the bundle itself
                res = {k: full[k] for k in ("digest", "head", "refs", "lfs", "submodules", "gaps", "matches", "ok")
                       if k in full}
                if isinstance(full.get("commit"), dict) and "head" not in res:
                    res["head"] = full["commit"].get("head")
                self.ledger.add("execution", f"oss_runner.{step['step']}", cp.returncode == 0, input=common,
                                output={"rc": cp.returncode, "result": res,
                                        "stderr_sha256": _sha((cp.stderr or "").encode()),
                                        "stderr_tail": (cp.stderr or "")[-400:]})
                results[step["step"]] = {"rc": cp.returncode, **res}
                if cp.returncode != 0:
                    raise RunFailed(f"{step['step']} failed (rc={cp.returncode})")
            ok = bool(results.get("verify", {}).get("matches")) and not results.get("verify", {}).get("gaps")
            if not ok:
                raise RunFailed("verification did not match")
        except RunFailed as e:
            error = str(e)
        except Exception as e:  # noqa: BLE001  any other failure is still a receipted failure
            error = f"{type(e).__name__}: {e}"[:300]
        digest = results.get("mirror", {}).get("digest")
        proxy_sha = _sha(proxy_log.read_bytes()) if proxy_log and proxy_log.exists() else None
        self.ledger.add("execution", "oss_runner.end", ok, input=common,
                        output={"result": "done" if ok else "failed", "error": error, "bundle_digest": digest,
                                "head": results.get("mirror", {}).get("head"),
                                "seconds": round(time.monotonic() - t0, 2)},
                        facts={"proxy_log_sha256": proxy_sha})
        if not ok:
            raise RunFailed(error or "failed")
        return {"ok": True, **common, "bundle_digest": digest, "steps": results}


# -------------------------------------------------------------------- CLI (the runner host)
def _jsonl_sink(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)

    def sink(rec: dict) -> None:
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, sort_keys=True, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
    return sink


def _stored(path: Path) -> list:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m app.oss_runner",
                                 description="Run one signed OSS task inside the worker namespace.")
    if argv is None:
        argv = sys.argv[1:]
    if argv[:1] == ["release"]:
        return release_main(argv[1:])
    ap.add_argument("envelope", help="JSON file: {task, sig} issued by the controller ('release' to free a task)")
    ap.add_argument("--controller-pub", required=True, help="PEM Ed25519 public key of the controller (pinned)")
    ap.add_argument("--state", required=True, help="runner state dir (tool/, tasks/, logs/, nonces.db, ledger)")
    ap.add_argument("--egress", choices=("netns-proxy", "dns-check-only"), default="netns-proxy")
    ap.add_argument("--allow-no-cgroup", action="store_true",
                    help="run without per-task cgroups (cpus not enforced, setsid escapes the wall-clock kill)")
    ap.add_argument("--no-disk-quota", action="store_true",
                    help="do not give the task its own filesystem (disk bounded per file only)")
    a = ap.parse_args(argv)
    state = Path(a.state)
    if a.egress == "netns-proxy" and not netns_present():
        print("worker namespace agos-w with its nftables table is not present: run deploy/netns/agos-netns.sh up",
              file=sys.stderr)
        return 3
    if a.egress == "netns-proxy" and not cgroup_available() and not a.allow_no_cgroup:
        print("no systemd cgroup v2 on this host: per-task CPU/memory/tasks limits cannot be enforced "
              "(--allow-no-cgroup to accept that explicitly)", file=sys.stderr)
        return 3
    key = load_pem_public_key(Path(a.controller_pub).read_bytes())
    ledger_path = state / "ledger.jsonl"
    ledger = Ledger("oss-runner", _stored(ledger_path), sink=_jsonl_sink(ledger_path))
    worker = oc.Worker(key, egress=a.egress, ledger=ledger, nonces=SqliteNonceStore(state / "nonces.db"))
    quota = None if a.no_disk_quota or a.egress != "netns-proxy" or os.geteuid() != 0 else quota_mount
    runner = Runner(worker, state, quota=quota)
    envelope = json.loads(Path(a.envelope).read_text(encoding="utf-8"))
    try:
        res = runner.run(envelope)
    except oc.TaskRefused as e:
        print(json.dumps({"ok": False, "refused": e.reason}))
        return 4
    except RunFailed as e:
        print(json.dumps({"ok": False, "error": str(e)}))
        return 1
    print(json.dumps(res, ensure_ascii=False))
    return 0


def release_main(argv) -> int:
    ap = argparse.ArgumentParser(prog="python -m app.oss_runner release",
                                 description="Unmount and delete a finished task's filesystem.")
    ap.add_argument("--state", required=True)
    ap.add_argument("--task-id", required=True)
    a = ap.parse_args(argv)
    if not TASK_ID.match(a.task_id):
        print(json.dumps({"ok": False, "error": "bad-task-id"}))
        return 4
    work = Path(a.state) / "tasks" / a.task_id
    try:
        mounted = quota_release(work)
    except RunFailed as e:
        print(json.dumps({"ok": False, "error": str(e)}))
        return 1
    print(json.dumps({"ok": True, "task_id": a.task_id, "was_mounted": mounted}))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
