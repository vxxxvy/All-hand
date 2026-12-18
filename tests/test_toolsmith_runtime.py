"""agos-toolsmith (toolsmith_runtime/Dockerfile): app/toolsmith.py DEFAULT_IMAGE since the owner decision of
2026-12-18 (it replaced running its Python base image directly). docs/security/TOOLSMITH_RUNTIME.md.

Static checks always run. The container checks need the built image: CI job ``toolsmith-runtime`` builds it as
``agos-toolsmith`` and sets AGOS_REQUIRE_TOOLSMITH_RUNTIME=1 so a missing image or Docker fails instead of skipping.
The base digest is NOT run: its interpreter facts are recorded below (BASE_FACTS) and the image must reproduce them. Every container check goes through app/toolsmith.py's own command line
(``docker_cmd()`` / ``_run_docker``): the same isolation flags the toolsmith uses, only the image differs.
"""
import asyncio
import json
import os
import re
import subprocess
import time
from pathlib import Path

import pytest

from app import toolsmith

ROOT = Path(__file__).resolve().parent.parent
DOCKERFILE = ROOT / "toolsmith_runtime" / "Dockerfile"
IMAGE = os.environ.get("AGOS_TOOLSMITH_RUNTIME_IMAGE", "agos-toolsmith")
REQUIRED = os.environ.get("AGOS_REQUIRE_TOOLSMITH_RUNTIME") == "1"
BASE = re.findall(r"^FROM\s+(\S+)", DOCKERFILE.read_text(), re.M)[0]
# ABI_PROBE run on BASE itself (its linux/amd64 rootfs, digest 5b5fe805..., 2026-12-18): the facts the
# toolsmith ran on before the switch. A base bump must re-record them in a reviewed change.
BASE_FACTS = {"version": "3.12.16 (main, Nov 24 2026, 05:00:06) [GCC 14.2.0]", "info": [3, 12, 16],
              "cache_tag": "cpython-312", "soabi": "cpython-312-x86_64-linux-gnu", "multiarch": "x86_64-linux-gnu",
              "libc": ["glibc", "2.41"],
              "exe_sha256": "0e6475dfda68a9b2d93501449fc47593ca169010e8f4881577b97463fd0c1263"}
BASE_EXTS = ("_ssl", "_hashlib", "_decimal", "_json", "zlib", "_ctypes", "_sqlite3", "_uuid", "_bz2", "_lzma",
             "_struct", "_datetime", "_statistics", "unicodedata", "_csv", "_heapq", "_bisect", "_random", "math")


# ------------------------------------------------------------------ static: what is built and what runs
def test_production_default_is_agos_toolsmith():
    """Owner decision 2026-12-18: the toolsmith runs agos-toolsmith, never the base directly, never pulled."""
    assert toolsmith.DEFAULT_IMAGE == "agos-toolsmith"
    assert BASE.startswith("python:3.12") and BASE.endswith(
        "@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016")  # the digest BASE_FACTS describe
    data = json.loads((ROOT / "security" / "scan-targets.json").read_text())
    py = [t for t in data["registry_images"] if t["ref"].startswith("python:")]
    assert [t["ref"] for t in py] == [BASE] and py[0]["roles"] == ["base"]


def test_dockerfile_same_base_digest_and_snapshot_as_all_hand():
    text = DOCKERFILE.read_text()
    froms = re.findall(r"^FROM\s+(\S+)", text, re.M)
    assert froms == [BASE]  # one stage, the exact digest the toolsmith runs today
    root = (ROOT / "Dockerfile").read_text()
    snap = re.compile(r"deb_pin sources (\S+) (\S+)")
    assert snap.findall(text) == snap.findall(root) == [("trixie", "20261215T210359Z")]
    assert "apt-get -y --no-install-recommends upgrade" in text
    assert "pip uninstall" in text and "USER 65534:65534" in text


def test_image_is_a_scan_target():
    data = json.loads((ROOT / "security" / "scan-targets.json").read_text())
    b = next(b for b in data["built_images"] if b["name"] == "agos-toolsmith")
    assert (b["context"], b["dockerfile"]) == (".", "toolsmith_runtime/Dockerfile")
    py = next(t for t in data["registry_images"] if t["ref"] == BASE)
    assert "toolsmith_runtime/Dockerfile" in py["consumers"]  # the base stays a scan target (role base)


# ------------------------------------------------------------------ container checks
def _have(image: str) -> bool:
    try:
        return subprocess.run(["docker", "image", "inspect", image], capture_output=True, timeout=20).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


needs_image = pytest.mark.skipif(not REQUIRED and not _have(IMAGE),
                                 reason=f"docker image {IMAGE} not built (CI job toolsmith-runtime builds it)")


def _run(image: str, program: str, monkeypatch, timeout_s: int | None = None) -> dict:
    """The program through the toolsmith's own docker command line, on ``image``."""
    monkeypatch.setenv("AGOS_TOOLSMITH_IMAGE", image)
    if timeout_s is not None:
        monkeypatch.setattr(toolsmith, "TIMEOUT_S", timeout_s)
    assert toolsmith.docker_cmd()[-4:] == [image, "python", "-I", "-"]
    assert toolsmith.docker_cmd("n")[-6:] == ["--name", "n", image, "python", "-I", "-"]
    return asyncio.run(toolsmith._run_docker(program))


def _json(raw: dict, tag: str = "OUT ") -> dict:
    assert raw["exit"] == 0, raw
    return json.loads(next(x for x in raw["stdout"].splitlines() if x.startswith(tag))[len(tag):])


ABI_PROBE = r'''import hashlib, json, os, platform, ssl, sys, sysconfig, importlib
exts = {}
for m in ("_ssl", "_hashlib", "_decimal", "_json", "zlib", "_ctypes", "_sqlite3", "_uuid", "_bz2", "_lzma",
          "_struct", "_datetime", "_statistics", "unicodedata", "_csv", "_heapq", "_bisect", "_random", "math"):
    try:
        importlib.import_module(m); exts[m] = "ok"
    except Exception as e:
        exts[m] = type(e).__name__
exe = os.path.realpath(sys.executable)
print("OUT " + json.dumps({
    "version": sys.version, "info": list(sys.version_info[:3]), "cache_tag": sys.implementation.cache_tag,
    "soabi": sysconfig.get_config_var("SOABI"), "multiarch": sysconfig.get_config_var("MULTIARCH"),
    "libc": list(platform.libc_ver()), "exe_sha256": hashlib.sha256(open(exe, "rb").read()).hexdigest(),
    "openssl": ssl.OPENSSL_VERSION, "exts": exts}))
'''


@needs_image
def test_python_312_and_abi_identical_to_the_base_run_before(monkeypatch):
    """Same interpreter bytes, same ABI tags as the base the toolsmith ran before the switch, every C extension still
    loads against the snapshot's libraries."""
    new = _json(_run(IMAGE, ABI_PROBE, monkeypatch))
    assert new["info"][:2] == [3, 12] and new["cache_tag"] == "cpython-312"
    for k, v in BASE_FACTS.items():
        assert new[k] == v, (k, new[k], v)
    assert new["exts"] == {m: "ok" for m in BASE_EXTS}, new["exts"]
    assert "3.5.10" in new["openssl"], new["openssl"]  # the snapshot's OpenSSL (deb_pin require), not the base's


@needs_image
def test_every_allowed_import_and_the_runner_work(monkeypatch):
    mods = sorted(toolsmith.ALLOWED_IMPORTS | {"json", "sys", "types"})
    prog = ("import importlib, json\nbad = {}\nfor m in %r:\n    try:\n        importlib.import_module(m)\n"
            "    except Exception as e:\n        bad[m] = repr(e)\n"
            "try:\n    import pip\n    pip_present = True\nexcept ImportError:\n    pip_present = False\n"
            "print('OUT ' + json.dumps({'bad': bad, 'pip': pip_present}))\n") % (mods,)
    out = _json(_run(IMAGE, prog, monkeypatch))
    assert out == {"bad": {}, "pip": False}
    # the toolsmith's real runner program, with a real tool and its tests
    src = "import math\n\ndef run(args):\n    return {'hyp': math.hypot(args['a'], args['b'])}\n"
    tests = "from tool import run\n\ndef test_hypot():\n    assert run({'a': 3, 'b': 4}) == {'hyp': 5.0}\n"
    nonce = "n" * 16
    raw = _run(IMAGE, toolsmith._program(src, tests, None, nonce), monkeypatch)
    assert raw["exit"] == 0 and toolsmith._result(raw["stdout"], nonce) == {"passed": 1, "failed": 0, "errors": []}
    raw = _run(IMAGE, toolsmith._program(src, None, {"a": 6, "b": 8}, nonce), monkeypatch)
    assert toolsmith._result(raw["stdout"], nonce) == {"output": {"hyp": 10.0}}


ISOLATION_PROBE = r'''import json, os, socket
out = {"uid": os.getuid(), "gid": os.getgid(), "env": sorted(os.environ)}
try:
    open("/probe", "w").write("x"); out["write_root"] = True
except OSError:
    out["write_root"] = False
try:
    socket.create_connection(("1.1.1.1", 53), timeout=3); out["net"] = True
except OSError:
    out["net"] = False
try:
    socket.getaddrinfo("example.com", 443); out["dns"] = True
except OSError:
    out["dns"] = False
out["ifaces"] = sorted(n for _, n in socket.if_nameindex())
def cg(name):
    try:
        return open("/sys/fs/cgroup/" + name).read().strip()
    except OSError as e:
        return "ERR " + type(e).__name__
out["cg"] = {k: cg(k) for k in ("memory.max", "memory.swap.max", "pids.max", "cpu.max")}
caps = [l.split()[1] for l in open("/proc/self/status") if l.startswith(("CapEff", "CapBnd", "CapPrm"))]
out["caps"] = caps
out["nnp"] = [l.split()[1] for l in open("/proc/self/status") if l.startswith("NoNewPrivs")][0]
mounts = {l.split()[1]: l.split()[3] for l in open("/proc/self/mounts")}
out["root_opts"] = mounts.get("/", ""); out["tmp_opts"] = mounts.get("/tmp", "")
print("OUT " + json.dumps(out))
'''


@needs_image
def test_network_and_resource_limits(monkeypatch):
    p = _json(_run(IMAGE, ISOLATION_PROBE, monkeypatch))
    assert (p["uid"], p["gid"]) == (65534, 65534)
    assert p["write_root"] is False and p["net"] is False and p["dns"] is False and p["ifaces"] == ["lo"]
    assert p["cg"] == {"memory.max": str(256 * 1024 * 1024), "memory.swap.max": "0", "pids.max": "64",
                       "cpu.max": "100000 100000"}, p["cg"]
    assert set(p["caps"]) == {"0000000000000000"} and p["nnp"] == "1"
    assert p["root_opts"].split(",")[0] == "ro"
    assert {"rw", "nosuid", "noexec"} <= set(p["tmp_opts"].split(",")), p["tmp_opts"]
    assert not any(k.startswith("AGOS_") for k in p["env"])


@needs_image
def test_memory_limit_kills_and_pids_limit_holds(monkeypatch):
    raw = _run(IMAGE, "b = b'x' * (400 << 20)\nprint('OUT survived')\n", monkeypatch)
    assert raw["exit"] == 137 and "OUT survived" not in raw["stdout"], raw  # OOM-killed at 256m, no swap
    prog = ("import json, threading, time\nn = 0\nts = []\ntry:\n    for _ in range(200):\n"
            "        t = threading.Thread(target=time.sleep, args=(5,), daemon=True); t.start(); ts.append(t); n += 1\n"
            "except RuntimeError as e:\n    err = str(e)\nelse:\n    err = ''\n"
            "print('OUT ' + json.dumps({'n': n, 'err': err}))\n")
    out = _json(_run(IMAGE, prog, monkeypatch))
    assert out["n"] < 64 and out["err"], out
    raw = _run(IMAGE, "open('/tmp/f', 'wb').write(b'x' * (20 << 20))\n", monkeypatch)
    assert raw["exit"] != 0 and "No space left" in raw["stderr"], raw  # /tmp is 16m


def _running(image: str) -> list[str]:
    r = subprocess.run(["docker", "ps", "-q", "--no-trunc", "--filter", f"ancestor={image}"], capture_output=True,
                       text=True, timeout=30)
    return r.stdout.split()


@needs_image
def test_timeout_reports_and_leaves_no_container(monkeypatch):
    """A tool that never ends: the toolsmith reports a timeout AND the container is gone afterwards (a timed-out
    tool must not keep burning a CPU)."""
    assert _running(IMAGE) == []
    t0 = time.monotonic()
    raw = _run(IMAGE, "while True:\n    pass\n", monkeypatch, timeout_s=5)
    assert raw["timed_out"] is True and raw["exit"] == -1 and time.monotonic() - t0 < 30
    deadline = time.monotonic() + 20  # docker rm -f has returned already; this only tolerates daemon lag
    while _running(IMAGE) and time.monotonic() < deadline:
        time.sleep(1)
    assert _running(IMAGE) == [], "a timed-out tool container is still running"
    left = subprocess.run(["docker", "ps", "-aq", "--filter", f"ancestor={IMAGE}"], capture_output=True, text=True,
                          timeout=30).stdout.split()
    assert left == [], "a toolsmith container was left behind (--rm)"
