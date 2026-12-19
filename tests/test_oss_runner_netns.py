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
