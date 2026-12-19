"""Toolsmith: static refusal, no host execution, isolated tests, hash-bound owner approval, demotion on any content
change, execution only through the Orchestrator's registry gate, and a real Docker isolation check."""
import json
import os
import subprocess

import pytest
from fastapi.testclient import TestClient

from app import approvals, operations, tool_registry, toolsmith
from app.main import app
from ops_env import H, local_sandbox, run, setup

pytestmark = pytest.mark.usefixtures("manifest_lists_external_tools")  # see tests/conftest.py

SRC = '''import math


def run(args):
    return {"hyp": math.hypot(args.get("a", 0), args.get("b", 0))}
'''
TESTS = '''from tool import run


def test_hypot():
    assert run({"a": 3, "b": 4}) == {"hyp": 5.0}
'''


@pytest.fixture
def env(tmp_path, monkeypatch):
    w, notes = setup(tmp_path, monkeypatch)
    return notes, TestClient(app)


@pytest.mark.parametrize("bad", [
    "import os\n\ndef run(args):\n    return os.environ\n",
    "import subprocess\n\ndef run(args):\n    return 1\n",
    "def run(args):\n    return open('/etc/passwd').read()\n",
    "def run(args):\n    return ().__class__.__mro__\n",
    "def run(args):\n    return eval('1')\n",
    "def helper():\n    return 1\n",  # no run(args)
])
def test_static_check_refuses_and_nothing_runs(env, monkeypatch, bad):
    calls = local_sandbox(monkeypatch)
    op = toolsmith.draft("bad_tool", "x", bad, TESTS)
    assert op["data"]["static"]
    t = run(toolsmith.test(op["id"]))
    assert t["ok"] is False and calls == []  # refused before any execution
    with pytest.raises(toolsmith.ToolsmithError, match="not_tested"):
        toolsmith.request_promotion(op["id"])


def test_no_isolation_means_nothing_runs(env):
    assert toolsmith.isolation() == ""
    op = toolsmith.draft("hyp_tool", "hypotenuse", SRC, TESTS)
    with pytest.raises(toolsmith.ToolsmithError, match="no_isolation"):
        run(toolsmith.test(op["id"]))  # never falls back to the host
    assert operations.get(op["id"])["status"] == "draft"


def test_lifecycle_promotion_needs_owner_and_hash(env, monkeypatch):
    notes, c = env
    calls = local_sandbox(monkeypatch)
    out = run(toolsmith.toolsmith({"name": "hyp_tool", "description": "hypotenuse", "source": SRC, "tests": TESTS}))
    op = toolsmith.promoted() or operations.find("toolsmith", name="hyp_tool")
    op = operations.get(op[0]["id"])
    sha = toolsmith.sha_of("hyp_tool", SRC, TESTS)
    assert sha in out and "بانتظار موافقة المالك" in out and len(calls) == 1
    assert op["status"] == "awaiting_approval" and op["data"]["tested_sha"] == sha
    assert op["data"]["results"]["passed"] == 1 and op["data"]["results"]["isolation"] == "sandbox"
    # not usable before the owner approves
    assert tool_registry.get("gen:hyp_tool") is None and toolsmith.promoted() == []
    req = approvals.get(op["data"]["request_id"])
    assert req["kind"] == "tool.promote" and req["payload"]["sha256"] == sha  # the owner sees the hash + results
    r = c.post(f"/api/admin/requests/{req['id']}/approve", headers=H)
    assert r.status_code == 200, r.text
    op = operations.get(op["id"])
    assert op["status"] == "promoted" and op["data"]["approved_sha"] == sha
    spec = tool_registry.get("gen:hyp_tool")
    assert spec and spec.is_generated and tool_registry.effective(spec).tier == "approval"
    d = tool_registry.describe("gen:hyp_tool")
    assert d["risk"] and d["contract"]
    assert operations.verify(op["id"])[0] is True

    # through the Orchestrator's one gate: an approval-tier tool only files a request, runs nothing
    n = len(calls)
    msg = run(tool_registry.call("gen:hyp_tool", {"a": 6, "b": 8}, {"gen:hyp_tool"}))
    assert "بانتظار موافقة المالك" in msg and len(calls) == n
    call_req = next(x for x in approvals.listing() if x["kind"] == "tool.call" and x["status"] == "pending")
    r = c.post(f"/api/admin/requests/{call_req['id']}/approve", headers=H)
    assert r.status_code == 200 and "10.0" in json.dumps(r.json(), ensure_ascii=False) and len(calls) == n + 1
    # a role without the tool is refused
    assert run(tool_registry.call("gen:hyp_tool", {}, {"web_search"})).startswith("خطأ")

    # tampering with the stored source: execution re-checks the hash, demotes, runs nothing
    operations.update_data(op["id"], {"source": SRC.replace("hypot", "pow")}, note="tamper")
    n = len(calls)
    out = run(toolsmith.execute(spec, {"a": 1, "b": 2}))
    assert out.startswith("خطأ") and len(calls) == n
    assert operations.get(op["id"])["status"] == "draft" and tool_registry.get("gen:hyp_tool") is None


def test_content_change_cancels_pending_approval(env, monkeypatch):
    _, c = env
    local_sandbox(monkeypatch)
    run(toolsmith.toolsmith({"name": "hyp_tool", "description": "h", "source": SRC, "tests": TESTS}))
    op = operations.find("toolsmith", name="hyp_tool")[0]
    req_id = op["data"]["request_id"]
    toolsmith.draft("hyp_tool", "h", SRC + "\n# v2\n", TESTS)  # new content after the approval was asked
    assert operations.get(op["id"])["status"] == "draft"
    assert approvals.get(req_id)["status"] != "pending"
    r = c.post(f"/api/admin/requests/{req_id}/approve", headers=H)
    assert r.status_code in (400, 409) and toolsmith.promoted() == []


def test_approval_refused_when_hash_changed_under_it(env, monkeypatch):
    _, c = env
    local_sandbox(monkeypatch)
    run(toolsmith.toolsmith({"name": "hyp_tool", "description": "h", "source": SRC, "tests": TESTS}))
    op = operations.find("toolsmith", name="hyp_tool")[0]
    operations.update_data(op["id"], {"source": SRC + "\n# tampered\n"}, note="tamper")  # bypassing draft()
    r = c.post(f"/api/admin/requests/{op['data']['request_id']}/approve", headers=H)
    assert r.status_code == 409 and toolsmith.promoted() == []
    assert operations.get(op["id"])["status"] == "draft"


def _docker_ok():
    try:
        return subprocess.run(["docker", "image", "inspect", toolsmith.DEFAULT_IMAGE], capture_output=True,
                              timeout=20).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


@pytest.mark.skipif(not _docker_ok() and os.environ.get("AGOS_REQUIRE_DOCKER_IT") != "1",
                    reason="docker with the agos-toolsmith image not available")
def test_real_docker_isolation(tmp_path, monkeypatch):
    """The real container: no network, read-only root, unprivileged user, none of the host's environment.
    CI sets AGOS_REQUIRE_DOCKER_IT=1: there a missing image or docker fails this test instead of skipping it."""
    setup(tmp_path, monkeypatch)
    monkeypatch.setenv("AGOS_TOOLSMITH_DOCKER", "1")
    monkeypatch.setenv("AGOS_HOST_ONLY_MARKER", "host-secret-value-123")
    assert toolsmith.isolation() == "docker"
    probe = '''import os, socket, json
out = {"uid": os.getuid(), "env": sorted(os.environ), "kek": os.environ.get("AGOS_BYOK_KEK"),
       "marker": os.environ.get("AGOS_HOST_ONLY_MARKER")}
try:
    open("/probe", "w").write("x"); out["write_root"] = True
except OSError:
    out["write_root"] = False
try:
    socket.create_connection(("1.1.1.1", 53), timeout=3); out["net"] = True
except OSError:
    out["net"] = False
out["ifaces"] = sorted(n for _, n in socket.if_nameindex())
out["host_files"] = os.path.exists("/home/user/workspace")
print("PROBE " + json.dumps(out))
'''
    kind, raw = run(toolsmith.isolated(probe, "probe"))
    assert kind == "docker" and raw["exit"] == 0, raw
    p = json.loads(next(x for x in raw["stdout"].splitlines() if x.startswith("PROBE "))[6:])
    assert p["uid"] == 65534 and p["write_root"] is False and p["net"] is False
    assert p["ifaces"] == ["lo"] and p["kek"] is None and p["marker"] is None and p["host_files"] is False
    # and the full lifecycle's test step runs there
    op = toolsmith.draft("hyp_tool", "h", SRC, TESTS)
    t = run(toolsmith.test(op["id"]))
    assert t["ok"] and t["results"]["isolation"] == "docker" and t["results"]["passed"] == 1
