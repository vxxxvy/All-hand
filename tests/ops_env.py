"""Shared setup for the operational-autonomy tests (tests/test_operational_*.py): a temporary vault, operations
journal and requests file; the signed mock browser worker of tests/test_browser_sessions.py; a recorder for the
owner's Telegram notices. Nothing here talks to a real service."""
import asyncio
import json
import os
import subprocess
import sys

import httpx

from app import admin, browser_sessions as bs, operations, telegram, tools, toolsmith
from test_browser_sessions import COOKIE, SECRET, MockWorker  # noqa: F401  (the same signed mock worker)

CODE = "test-admin-code-0123456789"
H = {"x-admin-code": CODE}
KEK = "k" * 48
PUBLIC = "https://agos.example"
REAL_NOTIFY = telegram.notify_event  # before any test replaces it with a recorder


def run(c):
    return asyncio.run(c)


class Notices(list):
    """Stands in for telegram.notify_event: records (text, idem) as the owner would receive them."""

    def __call__(self, text, idem, buttons=None):
        self.append({"text": text, "idem": idem})
        return True


def setup(tmp_path, monkeypatch, *, public=PUBLIC):
    (tmp_path / "v").mkdir(exist_ok=True)
    monkeypatch.setenv("AGOS_VAULT_PATH", str(tmp_path / "v" / "vault.json"))
    monkeypatch.setenv("AGOS_VAULT_AUDIT_PATH", str(tmp_path / "v" / "vault_audit.jsonl"))
    monkeypatch.setenv("AGOS_OPERATIONS_PATH", str(tmp_path / "v" / "operations.sqlite3"))
    monkeypatch.delenv("AGOS_REQUESTS_PATH", raising=False)
    monkeypatch.delenv("AGOS_BROWSER_SESSIONS_DIR", raising=False)
    monkeypatch.setenv("AGOS_BYOK_KEK", KEK)
    monkeypatch.setenv("AGOS_ADMIN_CODE", CODE)
    if public is None:
        monkeypatch.delenv("AGOS_PUBLIC_URL", raising=False)
    else:
        monkeypatch.setenv("AGOS_PUBLIC_URL", public)
    monkeypatch.setenv("BROWSER_WORKER_URL", "http://browser:8000")
    monkeypatch.setenv("BROWSER_WORKER_SECRET", SECRET)
    monkeypatch.setattr(tools, "_resolve_public", lambda h: None if h in ("127.0.0.1", "internal.example")
                        else "93.184.216.34")
    w = MockWorker()
    monkeypatch.setattr(bs, "WORKER_TRANSPORT", httpx.MockTransport(w))
    bs.LOGINS.clear()
    admin._FAILS.clear()
    admin._TOKEN.clear()
    operations.reset()
    notes = Notices()
    monkeypatch.setattr(telegram, "notify_event", notes)
    monkeypatch.setattr(toolsmith, "SANDBOX_TRANSPORT", None)
    monkeypatch.delenv("AGOS_TOOLSMITH_DOCKER", raising=False)
    return w, notes


def local_sandbox(monkeypatch):
    """A stand-in for the sandbox worker's /exec: runs the program in a separate `python -I` process with an empty
    environment (for the lifecycle tests; the isolation itself is tested against real Docker)."""
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        d = json.loads(request.content)
        calls.append(d)
        p = subprocess.run([sys.executable, "-I", "-"], input=d["code"].encode(), capture_output=True, timeout=60,
                           env={}, cwd="/tmp")
        return httpx.Response(200, json={"ok": True, "exit": p.returncode, "stdout": p.stdout.decode(),
                                         "stderr": p.stderr.decode()[-2000:], "timed_out": False, "elapsed_s": 0.1})
    monkeypatch.setattr(toolsmith, "SANDBOX_TRANSPORT", httpx.MockTransport(handler))
    monkeypatch.setenv("SANDBOX_SECRET", "s")
    return calls


def docker_ok() -> bool:
    try:
        p = subprocess.run(["docker", "image", "inspect", os.environ.get("AGOS_TOOLSMITH_IMAGE", toolsmith.DEFAULT_IMAGE)],
                           capture_output=True, timeout=30)
        return p.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False
