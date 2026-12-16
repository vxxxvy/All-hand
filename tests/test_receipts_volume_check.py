"""The volume probe (scripts/receipts_volume_check.py) runs and passes on a local disk, and fails on tmpfs."""
from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "scripts", "receipts_volume_check.py")


def probe(target, *extra):
    p = subprocess.run([sys.executable, SCRIPT, str(target), "--json", "--procs", "3", "--each", "20", *extra],
                       capture_output=True, text=True, timeout=300, cwd=ROOT)
    return p.returncode, json.loads(p.stdout)


def test_the_probe_passes_on_the_test_volume_and_leaves_nothing(tmp_path):
    code, rep = probe(tmp_path, "--app")
    c = rep["checks"]
    for name in ("fsync", "rename", "flock", "appenders", "app"):
        assert c[name]["status"] == "PASS", (name, c[name])
    assert c["appenders"]["lines"] == 60
    assert code == (1 if "FAIL" in {x["status"] for x in c.values()} else 0)
    assert os.listdir(tmp_path) == []  # only its own temporary directory, removed


@pytest.mark.skipif(not os.path.isdir("/dev/shm") or not os.access("/dev/shm", os.W_OK), reason="no /dev/shm")
def test_the_probe_fails_on_tmpfs(tmp_path):
    d = f"/dev/shm/agos-probe-{os.getpid()}"
    os.makedirs(d, exist_ok=True)
    try:
        code, rep = probe(d)
        if rep["checks"]["filesystem"].get("fstype") != "tmpfs":
            pytest.skip("/dev/shm is not tmpfs here")
        assert code == 1 and rep["checks"]["filesystem"]["status"] == "FAIL" and rep["result"] == "FAIL"
    finally:
        os.rmdir(d)
