"""End to end on a real kernel: a signed task runs a real mirror of a public repository inside the worker namespace.

Same prerequisites as tests/test_netns_egress.py (CI job `egress-netns`: root via sudo, nftables, internet).
AGOS_REQUIRE_NETNS=1 turns a missing prerequisite into a failure, never a skip. The runner CLI runs as root (it has
to: ip netns exec); everything it starts for the task runs as uid 65534 with no capabilities.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app import oss_controller as oc
from app.receipts import Ledger

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "deploy/netns/agos-netns.sh"
REQUIRED = os.environ.get("AGOS_REQUIRE_NETNS") == "1"
STATE = Path("/tmp/agos-oss-runner-it")
LIM = {"cpus": 2, "memory_mb": 2048, "pids": 256, "disk_mb": 2048, "wall_seconds": 600}


def _problem():
    if not sys.platform.startswith("linux"):
        return "not linux"
    for b in ("ip", "nft", "setpriv", "prlimit", "git", "sudo"):
        if not shutil.which(b) and not Path(f"/usr/sbin/{b}").exists():
            return f"missing {b}"
    if subprocess.run(["sudo", "-n", "true"], capture_output=True).returncode != 0:
        return "no passwordless sudo"
    return None


_p = _problem()
if _p and REQUIRED:
    raise RuntimeError(f"AGOS_REQUIRE_NETNS=1 but {_p}")
pytestmark = pytest.mark.skipif(_p is not None or not (REQUIRED or os.environ.get("AGOS_NETNS_IT") == "1"),
                                reason=f"needs root+nftables (set AGOS_REQUIRE_NETNS=1): {_p}")


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    subprocess.run(["sudo", "-n", str(SCRIPT), "up"], check=True)
    subprocess.run(["sudo", "-n", "rm", "-rf", str(STATE)], check=True)
    d = tmp_path_factory.mktemp("ctl")
    key = Ed25519PrivateKey.generate()  # ephemeral controller key, never stored in the repository
    pub = d / "controller.pub"
    pub.write_bytes(key.public_key().public_bytes(serialization.Encoding.PEM,
                                                  serialization.PublicFormat.SubjectPublicKeyInfo))
    yield {"ctl": oc.Controller(key), "pub": pub, "dir": d}
    subprocess.run(["sudo", "-n", "sh", "-c", f"for m in {STATE}/tasks/*/ /tmp/agos-quota-it/*/; do "
                    "mountpoint -q \"$m\" && umount \"$m\"; done; true"], check=False)
    subprocess.run(["sudo", "-n", str(SCRIPT), "down"], check=False)


def cli(env, envelope, name, timeout=900):
    f = env["dir"] / f"{name}.json"
    f.write_text(json.dumps(envelope))
    cp = subprocess.run(["sudo", "-n", sys.executable, "-m", "app.oss_runner", str(f), "--controller-pub",
                         str(env["pub"]), "--state", str(STATE)], cwd=ROOT, capture_output=True, text=True,
                        timeout=timeout)
    print(cp.stdout, cp.stderr)
    return cp


def task(env, n, **kw):
    a = dict(task_id=f"it{n}", mode="mirror", source="https://github.com/octocat/test-repo1.git",
             image="agos-oss-worker:1@sha256:" + "5" * 64, allow_hosts=["github.com"], limits=dict(LIM),
             nonce=f"it-nonce-{n:012d}-{os.getpid()}")
    a.update(kw)
    return env["ctl"].issue(**a)


def sudo_read(path: Path) -> str:
    return subprocess.run(["sudo", "-n", "cat", str(path)], capture_output=True, text=True, check=True).stdout


def ledger():
    return Ledger("oss-runner", [json.loads(x) for x in sudo_read(STATE / "ledger.jsonl").splitlines() if x])


def test_signed_mirror_task_runs_end_to_end_inside_the_namespace(env):
    envelope = task(env, 1)
    cp = cli(env, envelope, "t1")
    assert cp.returncode == 0, cp.stderr
    res = json.loads(cp.stdout.strip().splitlines()[-1])
    assert res["ok"] and len(res["bundle_digest"]) == 64
    assert res["steps"]["verify"]["matches"] is True
    led = ledger()
    assert led.verify() == (True, None)
    assert [r["tool"] for r in led.all()][-5:] == ["oss_worker.admit", "oss_runner.start", "oss_runner.mirror",
                                                    "oss_runner.verify", "oss_runner.end"]
    # the bundle was written by the sandbox identity, not by root
    owner = subprocess.run(["sudo", "-n", "stat", "-c", "%u", str(STATE / "tasks/it1/bundle/repo.git")],
                           capture_output=True, text=True, check=True).stdout.strip()
    assert owner == "65534"
    evidence = json.loads(sudo_read(STATE / "tasks/it1/bundle/agos-mirror.json"))
    assert evidence["policy"]["egress_guard"] == "proxy-enforced"
    decisions = [json.loads(x) for x in sudo_read(STATE / "logs/it1.proxy.jsonl").splitlines() if x.startswith("{")]
    assert decisions and all(d.get("host") == "github.com" for d in decisions if d.get("decision") == "allow")


def test_the_same_envelope_is_refused_after_a_restart(env):
    envelope = task(env, 2)
    assert cli(env, envelope, "t2a").returncode == 0
    cp = cli(env, envelope, "t2b")  # a new runner process: the nonce store is on disk
    assert cp.returncode == 4 and json.loads(cp.stdout.strip().splitlines()[-1])["refused"] == "replay"


def test_source_outside_the_allowlist_never_reaches_the_network(env):
    cp = cli(env, task(env, 3, source="https://gitlab.com/gitlab-org/gitlab-test.git"), "t3")
    assert cp.returncode == 4 and "source-host-not-allowlisted" in cp.stdout


def test_proxy_is_gone_after_the_task(env):
    r = subprocess.run(["sudo", "-n", "ip", "netns", "exec", "agos-w", "python3", "-c",
                        "import socket;s=socket.socket();s.settimeout(2);s.connect(('10.203.0.1',3128))"],
                       capture_output=True, text=True)
    assert r.returncode != 0  # nothing listens between tasks: the namespace has no way out at all


# ---- per-task cgroups (systemd scope): the limits are real, and nothing of a step outlives it ----------------

from app import oss_runner as orun  # noqa: E402

CG = {"cpus": 2, "memory_mb": 192, "pids": 64, "disk_mb": 256, "wall_seconds": 60}


def sandboxed(cmd, unit, limits=CG):
    return ["sudo", "-n"] + orun.sandbox_argv(cmd, limits, home="/tmp", unit=unit)


def show(unit, *props):
    r = subprocess.run(["systemctl", "show", f"{unit}.scope"] + [f"-p{p}" for p in props], capture_output=True, text=True)
    return dict(line.split("=", 1) for line in r.stdout.splitlines() if "=" in line)


def test_cgroups_are_available_on_the_runner(env):
    assert orun.cgroup_available(), "the CI runner must provide systemd + cgroup v2 (the runner host must too)"


def test_the_step_scope_carries_the_signed_limits(env):
    unit = f"agos-oss-it-probe-{os.getpid()}"
    p = subprocess.Popen(sandboxed(["sleep", "8"], unit))
    try:
        for _ in range(50):
            got = show(unit, "CPUQuotaPerSecUSec", "MemoryMax", "MemorySwapMax", "TasksMax", "ActiveState")
            if got.get("ActiveState") == "active":
                break
            time.sleep(0.1)
        assert got["CPUQuotaPerSecUSec"] == "2s", got
        assert got["MemoryMax"] == str(192 * 1024 * 1024) and got["MemorySwapMax"] == "0", got
        assert got["TasksMax"] == "64", got
    finally:
        subprocess.run(["sudo", "-n", "systemctl", "kill", "--signal=SIGKILL", f"{unit}.scope"], capture_output=True)
        p.wait(10)


def test_a_setsid_escape_does_not_survive_the_step(env):
    unit = f"agos-oss-it-escape-{os.getpid()}"
    marker = f"agos-escape-{os.getpid()}"
    # the step exits at once and leaves a daemon behind in its own session: the process-group kill cannot see it
    r = subprocess.run(sandboxed(["sh", "-c", f"setsid python3 -c 'import time; time.sleep(300)' {marker} "
                                  "</dev/null >/dev/null 2>&1 & sleep 1; exit 0"], unit),
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr

    def alive():
        return subprocess.run(["pgrep", "-u", "65534", "-f", marker], capture_output=True).returncode == 0
    assert alive(), "control: the escaped daemon is running before the reap"
    subprocess.run(["sudo", "-n", sys.executable, "-c", f"from app import oss_runner as o; o.reap_unit('{unit}')"],
                   cwd=ROOT, check=True)
    for _ in range(50):
        if not alive():
            break
        time.sleep(0.1)
    assert not alive(), "a process that left the process group survived the step"


def test_memory_is_bounded_for_the_whole_task_not_per_process(env):
    """Four processes of 80 MiB each stay under the per-process rlimit (192 MiB) but not under the task's cgroup."""
    unit = f"agos-oss-it-mem-{os.getpid()}"
    hog = "import time; b = bytearray(80 * 1024 * 1024); b[::4096] = b'x' * len(b[::4096]); time.sleep(4); print('ok')"
    r = subprocess.run(sandboxed(["sh", "-c", " ".join([f"python3 -c \"{hog}\" &"] * 4) + " wait"], unit),
                       capture_output=True, text=True, timeout=60)
    subprocess.run(["sudo", "-n", "systemctl", "stop", f"{unit}.scope"], capture_output=True)
    assert r.stdout.count("ok") < 4, ("320 MiB fitted in a 192 MiB task", r.returncode, r.stderr[-300:])
    # control: one process of 80 MiB fits
    r1 = subprocess.run(sandboxed(["python3", "-c", hog], unit + "-one"), capture_output=True, text=True, timeout=60)
    assert r1.stdout.strip() == "ok", (r1.returncode, r1.stderr[-300:])


# ---- per-task disk: its own filesystem, full means full, nothing in it can be executed -------------------------

def test_the_end_to_end_task_ran_on_its_own_filesystem_and_is_released(env):
    m = subprocess.run(["findmnt", "-n", "-o", "FSTYPE,OPTIONS", str(STATE / "tasks/it1")], capture_output=True,
                       text=True)
    assert m.returncode == 0, "tasks/it1 is not a mount point"
    fstype, opts = m.stdout.split()
    assert fstype == "ext4" and {"nosuid", "nodev", "noexec"} <= set(opts.split(",")), m.stdout
    start = [r for r in ledger().all() if r["tool"] == "oss_runner.start"][0]
    assert start["facts"]["disk"] == "per-task loop-ext4" and start["facts"]["cgroup"] == "systemd-scope"
    cp = subprocess.run(["sudo", "-n", sys.executable, "-m", "app.oss_runner", "release", "--state", str(STATE),
                         "--task-id", "it1"], cwd=ROOT, capture_output=True, text=True)
    assert cp.returncode == 0 and json.loads(cp.stdout)["was_mounted"] is True, cp.stderr
    assert subprocess.run(["sudo", "-n", "test", "-e", str(STATE / "tasks/it1")]).returncode != 0
    assert subprocess.run(["sudo", "-n", "test", "-e", str(STATE / "tasks/it1.img")]).returncode != 0


def test_a_task_cannot_write_past_its_disk_or_execute_what_it_wrote(env):
    base = Path("/tmp/agos-quota-it")
    code = (f"from pathlib import Path; from app import oss_runner as o; w = Path('{base}/q1'); "
            f"w.parent.mkdir(exist_ok=True); w.mkdir(); print(o.quota_mount(w, 32))")
    subprocess.run(["sudo", "-n", "rm", "-rf", str(base)], check=True)
    cp = subprocess.run(["sudo", "-n", sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True)
    assert cp.stdout.strip() == "loop-ext4", cp.stderr
    try:
        lim = dict(CG, disk_mb=1024)  # the per-file rlimit is far above: only the filesystem can stop it
        dd = subprocess.run(sandboxed(["dd", "if=/dev/zero", f"of={base}/q1/fill", "bs=1M", "count=64"],
                                      f"agos-oss-it-dd-{os.getpid()}", lim), capture_output=True, text=True)
        assert dd.returncode != 0 and "No space left" in dd.stderr, dd.stderr
        size = subprocess.run(["sudo", "-n", "stat", "-c", "%s", f"{base}/q1/fill"], capture_output=True,
                              text=True).stdout
        assert int(size) < 32 * 1024 * 1024
        ex = subprocess.run(sandboxed(["sh", "-c", f"cp /bin/true {base}/q1/t && chmod +x {base}/q1/t && {base}/q1/t"],
                                      f"agos-oss-it-exec-{os.getpid()}", lim), capture_output=True, text=True)
        assert ex.returncode != 0 and "denied" in ex.stderr.lower(), (ex.returncode, ex.stderr)
    finally:
        rel = ("from pathlib import Path; from app import oss_runner as o; "
               f"print(o.quota_release(Path('{base}/q1')))")
        subprocess.run(["sudo", "-n", sys.executable, "-c", rel], cwd=ROOT, check=True)
