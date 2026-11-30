"""The execution sandbox: run_python/run_shell/write_file/read_file go to the sandbox when configured, every request
is signed, each run has its own workspace, and the sandbox-side path, uid and signature rules hold."""
import asyncio
import json
import os
import sys

import httpx
import pytest

from app import agents, sandbox, tools

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "sandbox_worker"))
import jail  # noqa: E402

SECRET = "test-sandbox-secret"


def run(c):
    return asyncio.run(c)


@pytest.fixture
def box(monkeypatch):
    monkeypatch.setenv("SANDBOX_SECRET", SECRET)
    monkeypatch.setattr(tools, "SANDBOX_TRANSPORT", sandbox.mock_sandbox(SECRET))


def test_run_python_goes_to_the_sandbox(box):
    out = run(tools.run_python("print(6*7)"))
    assert out.startswith("exit=0") and "42" in out


def test_shell_and_files_share_the_run_workspace(box):
    sandbox.WORKSPACE.set("run-abc")
    assert "كُتب data/a.csv" in run(tools.call_tool("write_file", {"path": "data/a.csv", "content": "x,y\n1,2\n"},
                                                    {"write_file"}))
    assert run(tools.read_file("data/a.csv")).strip() == "x,y\n1,2"
    sandbox.WORKSPACE.set("run-other")
    assert "not_found" in run(tools.read_file("data/a.csv"))  # another run's workspace is not visible
    out = run(tools.run_shell("echo hi && exit 3"))
    assert out.startswith("exit=3") and "hi" in out


def test_forged_signature_is_refused(monkeypatch):
    monkeypatch.setenv("SANDBOX_SECRET", "wrong")
    monkeypatch.setattr(tools, "SANDBOX_TRANSPORT", sandbox.mock_sandbox(SECRET))
    assert "sandbox_http_401" in run(tools.run_python("print(1)"))


def test_without_sandbox_shell_tools_are_not_offered(monkeypatch):
    monkeypatch.delenv("SANDBOX_SOCKET", raising=False)
    monkeypatch.delenv("SANDBOX_SECRET", raising=False)
    monkeypatch.setattr(tools, "SANDBOX_TRANSPORT", None)
    coder = agents.ROLES["coder"]
    assert "run_shell" not in agents.system_prompt(coder, can_exec=True).split("الأدوات المتاحة:")[1].split("\n\n")[0]
    assert tools.exec_allowed("run_python", True) and not tools.exec_allowed("run_shell", True)
    assert not tools.exec_allowed("run_python", False)
    assert "غير مفعلة" in run(tools.run_shell("ls"))
    assert "exit=0" in run(tools.run_python("print('local')"))  # the in-process fallback still works


def test_with_sandbox_coder_gets_shell(box):
    assert tools.exec_allowed("run_shell", True) and not tools.exec_allowed("run_shell", False)


def test_workspace_ids_are_safe():
    assert sandbox.workspace_for("a1b2c3") == "run-a1b2c3"
    assert sandbox.workspace_for("../../etc") == "run-etc"
    assert jail.workspace_ok("run-a1b2") and not jail.workspace_ok("../x") and not jail.workspace_ok("a/b")


def test_jail_paths_stay_inside(tmp_path, monkeypatch):
    monkeypatch.setattr(jail, "WORK_ROOT", str(tmp_path))
    (tmp_path / "run-a").mkdir()
    assert jail.safe_path("run-a", "data/x.csv") == str(tmp_path / "run-a" / "data" / "x.csv")
    for bad in ("../run-b/secret", "/etc/passwd", "../../etc/passwd", "a\x00b", ""):
        p = jail.safe_path("run-a", bad)
        assert p is None or p.startswith(str(tmp_path / "run-a")), bad
    os.symlink("/etc", tmp_path / "run-a" / "link")
    assert jail.safe_path("run-a", "link/passwd") is None  # a symlink out of the workspace


def test_jail_uids_differ_per_workspace_and_stay_in_range():
    uids = {jail.uid_for(f"run-{i}") for i in range(200)}
    assert len(uids) > 190 and all(jail.UID_BASE <= u < jail.UID_BASE + jail.UID_SPAN for u in uids)


def test_jail_signature_matches_client():
    body, ts = b'{"workspace":"run-a"}', 1_700_000_000
    assert jail.verify_signature(SECRET, body, ts, sandbox.sign(SECRET, body, ts), now=ts)
    assert not jail.verify_signature(SECRET, body, ts, sandbox.sign(SECRET, body, ts), now=ts + 600)
    assert not jail.verify_signature("", body, ts, sandbox.sign("", body, ts), now=ts)
