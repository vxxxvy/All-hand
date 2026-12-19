"""Kernel-level egress enforcement (deploy/netns/agos-netns.sh + app/egress_proxy.py), docs/environment/NETNS_NFTABLES.md.

Runs only where it can be real: root via sudo, iproute2, nftables and internet (the CI job `egress-netns` on an
ephemeral GitHub runner). AGOS_REQUIRE_NETNS=1 turns a missing prerequisite into a FAILURE, never a skip. Every
probe runs inside the worker namespace as uid 65534 with no capabilities and no_new_privs, the way an untrusted OSS
build would run. Each denial has a positive control next to it, so a namespace with no network at all cannot pass.
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "deploy/netns/agos-netns.sh"
NS = "agos-w"
PROXY = "10.203.0.1:3128"
REQUIRED = os.environ.get("AGOS_REQUIRE_NETNS") == "1"


def _prereq_problem() -> str | None:
    if not sys.platform.startswith("linux"):
        return "not linux"
    for b in ("ip", "nft", "setpriv", "curl", "git", "sudo"):
        if not shutil.which(b) and not Path(f"/usr/sbin/{b}").exists():
            return f"missing {b}"
    if subprocess.run(["sudo", "-n", "true"], capture_output=True).returncode != 0:
        return "no passwordless sudo"
    return None


_problem = _prereq_problem()
if _problem and REQUIRED:
    raise RuntimeError(f"AGOS_REQUIRE_NETNS=1 but {_problem}: the egress enforcement cannot be proven here")
pytestmark = pytest.mark.skipif(_problem is not None or not (REQUIRED or os.environ.get("AGOS_NETNS_IT") == "1"),
                                reason=f"kernel egress tests need root+nftables (set AGOS_REQUIRE_NETNS=1): {_problem}")

UNPRIV = ["setpriv", "--reuid=65534", "--regid=65534", "--clear-groups", "--inh-caps=-all",
          "--bounding-set=-all", "--no-new-privs", "--"]

PROBE = r"""
import socket, sys
fam = socket.AF_INET6 if ":" in sys.argv[1] else socket.AF_INET
kind = sys.argv[3] if len(sys.argv) > 3 else "tcp"
try:
    s = socket.socket(fam, socket.SOCK_DGRAM if kind == "udp" else socket.SOCK_STREAM)
    s.settimeout(3)
    if kind == "udp":
        q = b"\x12\x34\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00\x06github\x03com\x00\x00\x01\x00\x01"
        s.sendto(q, (sys.argv[1], int(sys.argv[2])))
        s.recvfrom(512)
    else:
        s.connect((sys.argv[1], int(sys.argv[2])))
    print("OPEN")
except Exception as e:
    print("BLOCKED", type(e).__name__)
"""


def in_ns(cmd, unpriv=True, timeout=60, env=None):
    full = ["sudo", "-n", "ip", "netns", "exec", NS] + (UNPRIV if unpriv else []) + \
        (["env", "-i", "PATH=/usr/bin:/bin", "HOME=/tmp"] + [f"{k}={v}" for k, v in (env or {}).items()]) + cmd
    # cwd=/tmp: uid 65534 cannot enter the runner workspace; a command failing on that would be a false "blocked"
    return subprocess.run(full, capture_output=True, text=True, timeout=timeout, cwd="/tmp")


def probe(host, port, kind="tcp", unpriv=True):
    out = in_ns(["python3", "-c", PROBE, host, str(port), kind], unpriv=unpriv).stdout.strip()
    assert out.startswith(("OPEN", "BLOCKED")), out
    return out.split()[0]


def curl_via_proxy(url, extra=()):
    return in_ns(["curl", "-sS", "-o", "/dev/null", "-w", "%{http_code}", "--max-time", "20",
                  "--proxy", f"http://{PROXY}", *extra, url])


@pytest.fixture(scope="module")
def netns(tmp_path_factory):
    subprocess.run(["sudo", "-n", str(SCRIPT), "up"], check=True)
    cfg = tmp_path_factory.mktemp("proxy") / "allow.json"
    cfg.write_text(json.dumps({"allow_hosts": ["github.com", "codeload.github.com"]}))
    log = open(cfg.parent / "decisions.jsonl", "w")
    state = {"cfg": cfg, "log": log, "proc": None}

    def start():
        state["proc"] = subprocess.Popen([sys.executable, "-m", "app.egress_proxy", "--config", str(cfg),
                                          "--listen", PROXY], cwd=ROOT, stdout=log, stderr=subprocess.STDOUT)
        for _ in range(50):
            if probe("10.203.0.1", 3128) == "OPEN":
                return
            time.sleep(0.2)
        raise RuntimeError("proxy did not come up")

    def stop():
        if state["proc"] and state["proc"].poll() is None:
            state["proc"].send_signal(signal.SIGTERM)
            state["proc"].wait(10)

    state["start"], state["stop"] = start, stop
    start()
    shown = subprocess.run(["sudo", "-n", str(SCRIPT), "show"], capture_output=True, text=True)
    print(shown.stdout)
    yield state
    stop()
    log.close()
    print((cfg.parent / "decisions.jsonl").read_text())
    subprocess.run(["sudo", "-n", str(SCRIPT), "down"], check=False)


# ---- positive controls --------------------------------------------------------------------------------

def test_control_proxy_port_is_reachable(netns):
    assert probe("10.203.0.1", 3128) == "OPEN"


def test_control_allowlisted_https_through_the_proxy_works(netns):
    r = curl_via_proxy("https://github.com/")
    assert r.returncode == 0 and r.stdout in {"200", "301", "302"}, (r.stdout, r.stderr)


def test_control_git_clone_through_the_proxy_works(netns):
    r = in_ns(["git", "-c", f"http.proxy=http://{PROXY}", "clone", "--depth=1", "-q",
               "https://github.com/octocat/Hello-World.git", "/tmp/agos-hw"], timeout=120)
    assert r.returncode == 0, r.stderr
    in_ns(["rm", "-rf", "/tmp/agos-hw"])


# ---- the proxy refuses what is not allowlisted (from inside the namespace) ------------------------------

def test_non_allowlisted_host_via_proxy_is_refused(netns):
    r = curl_via_proxy("https://example.com/")
    assert r.returncode != 0 and r.stdout in {"000", "403"}, (r.stdout, r.stderr)


def test_sni_mismatch_via_proxy_is_refused(netns):
    # curl sends SNI = URL host; --connect-to makes the CONNECT authority github.com while SNI is example.com
    r = curl_via_proxy("https://example.com/", extra=("--connect-to", "example.com:443:github.com:443"))
    assert r.returncode != 0, (r.stdout, r.stderr)


def test_ip_literal_via_proxy_is_refused(netns):
    r = curl_via_proxy("https://140.82.121.4/", extra=("-k",))
    assert r.returncode != 0


# ---- direct paths around the proxy: all dropped by the kernel ------------------------------------------

@pytest.mark.parametrize("host,port", [
    ("1.1.1.1", 443), ("140.82.121.4", 443), ("8.8.8.8", 53), ("140.82.121.4", 22), ("140.82.121.4", 9418),
    ("169.254.169.254", 80), ("168.63.129.16", 80), ("10.203.0.1", 22), ("10.203.0.1", 53), ("127.0.0.53", 53),
])
def test_direct_tcp_is_blocked(netns, host, port):
    assert probe(host, port) == "BLOCKED"


@pytest.mark.parametrize("host", ["8.8.8.8", "1.1.1.1", "10.203.0.1", "127.0.0.53"])
def test_direct_dns_over_udp_is_blocked(netns, host):
    assert probe(host, 53, "udp") == "BLOCKED"


@pytest.mark.parametrize("host", ["2606:4700:4700::1111", "2001:4860:4860::8888", "fd00:ec2::254", "::1"])
def test_ipv6_is_blocked(netns, host):
    assert probe(host, 443) == "BLOCKED"


def test_root_inside_the_namespace_is_blocked_too(netns):
    """nftables drops by policy whatever the uid: even a root process in the namespace has no way out."""
    assert probe("1.1.1.1", 443, unpriv=False) == "BLOCKED"


def test_no_name_resolution_inside_the_namespace(netns):
    r = in_ns(["python3", "-c", "import socket; socket.getaddrinfo('github.com', 443)"], timeout=30)
    assert r.returncode != 0


def test_curl_without_proxy_fails(netns):
    r = in_ns(["curl", "-sS", "--max-time", "8", "--noproxy", "*", "https://github.com/"])
    assert r.returncode != 0


def test_git_alternative_channels_fail(netns):
    for url in ("git://github.com/octocat/Hello-World.git", "ssh://git@github.com/octocat/Hello-World.git",
                "https://gitlab.com/gitlab-org/gitlab-test.git"):
        r = in_ns(["git", "-c", f"http.proxy=http://{PROXY}", "-c", "core.sshCommand=ssh -o BatchMode=yes "
                   "-o ConnectTimeout=5 -o StrictHostKeyChecking=no", "ls-remote", url], timeout=60)
        assert r.returncode != 0, url
        assert "Invalid path" not in r.stderr, r.stderr  # failed for the network, not for the cwd
        assert "publickey" not in r.stderr, "ssh reached github.com: the namespace leaked"


def test_submodule_pointing_outside_the_allowlist_fails(netns):
    script = (
        "set -e; cd /tmp; rm -rf sup; git init -q sup; cd sup; "
        "git -c user.email=t@t -c user.name=t commit -q --allow-empty -m init; "
        "git config -f .gitmodules submodule.x.path x; "
        "git config -f .gitmodules submodule.x.url https://gitlab.com/gitlab-org/gitlab-test.git; "
        "git update-index --add --cacheinfo 160000,1111111111111111111111111111111111111111,x; "
        f"git -c http.proxy=http://{PROXY} submodule update --init x"
    )
    r = in_ns(["sh", "-c", script], timeout=90)
    assert r.returncode != 0
    assert "gitlab.com" in (r.stderr + r.stdout)


def test_unprivileged_worker_cannot_change_the_rules(netns):
    r = in_ns(["nft", "flush", "ruleset"])
    assert r.returncode != 0
    assert probe("1.1.1.1", 443) == "BLOCKED"


# ---- fail closed when the proxy is down ----------------------------------------------------------------

def test_proxy_down_means_no_egress(netns):
    netns["stop"]()
    try:
        assert probe("10.203.0.1", 3128) == "BLOCKED"
        r = curl_via_proxy("https://github.com/")
        assert r.returncode != 0
        assert probe("1.1.1.1", 443) == "BLOCKED"
    finally:
        netns["start"]()
    assert curl_via_proxy("https://github.com/").returncode == 0
