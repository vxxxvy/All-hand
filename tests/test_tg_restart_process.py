"""P1-1 with real processes: the app runs under uvicorn in a child process and is killed with SIGKILL (no shutdown
hook, nothing flushed), then a new process is started on the same data directory. Telegram is a local fake server.

Proves, without any in-process shortcut: a pairing code, a pending /secret prompt and the dedupe token of an update
all survive kill -9; the value sent after the restart goes to the vault (not a task, not the state file), and a
redelivered update is not processed again by the new process.
"""
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from tests.test_telegram import CODE, OWNER_KEY, TOKEN

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class FakeTelegram:
    def __init__(self):
        self.calls: list = []
        calls = self.calls

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("content-length") or 0)
                raw = self.rfile.read(n) if n else b""
                method = self.path.rsplit("/", 1)[-1]
                try:
                    body = json.loads(raw) if raw and raw[:1] == b"{" else {}
                except ValueError:
                    body = {}
                calls.append((method, body))
                if method == "getMe":
                    res = {"id": 1, "username": "agos_owner_bot"}
                elif method == "getWebhookInfo":
                    res = {"url": "https://agos.example/api/telegram/webhook", "pending_update_count": 0}
                else:
                    res = {"message_id": 99} if method == "sendMessage" else True
                out = json.dumps({"ok": True, "result": res}).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, *a):
                pass
        self.port = _port()
        self.srv = ThreadingHTTPServer(("127.0.0.1", self.port), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def texts(self) -> str:
        return " ".join(b.get("text", "") for m, b in self.calls if m == "sendMessage")


LAUNCH = ("import sys, uvicorn\n"
          "from app import telegram\n"
          "telegram.API = sys.argv[1]\n"
          "from app.main import app\n"
          "uvicorn.run(app, host='127.0.0.1', port=int(sys.argv[2]), log_level='warning')\n")


class App:
    def __init__(self, env: dict, tg: FakeTelegram):
        self.env, self.tg, self.proc, self.port = env, tg, None, None

    def start(self):
        self.port = _port()
        self.proc = subprocess.Popen([sys.executable, "-c", LAUNCH, f"http://127.0.0.1:{self.tg.port}", str(self.port)],
                                     cwd=ROOT, env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        end = time.time() + 30
        while time.time() < end:
            try:
                if httpx.get(self.url + "/health", timeout=1).status_code == 200:
                    return self
            except httpx.HTTPError:
                pass
            if self.proc.poll() is not None:
                raise RuntimeError(self.proc.stderr.read().decode()[-2000:])
            time.sleep(0.1)
        raise RuntimeError("app did not start")

    def kill9(self):
        self.proc.send_signal(signal.SIGKILL)
        self.proc.wait(10)
        assert self.proc.returncode == -signal.SIGKILL

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"

    def update(self, secret, n, text):
        return httpx.post(self.url + "/api/telegram/webhook", headers={"X-Telegram-Bot-Api-Secret-Token": secret},
                          json={"update_id": n, "message": {"message_id": 1000 + n, "text": text,
                                                            "from": {"id": 555, "username": "own"},
                                                            "chat": {"id": 555, "type": "private"}}}, timeout=10)


def _wait(cond, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


@pytest.fixture
def env(tmp_path):
    e = {k: v for k, v in os.environ.items() if not k.startswith(("SUPABASE_", "AGOS_"))}
    e.update({"AGOS_VAULT_PATH": str(tmp_path / "v" / "vault.json"), "AGOS_BYOK_KEK": "k" * 48,
              "AGOS_ADMIN_CODE": CODE, "AGOS_PUBLIC_URL": "https://agos.example",
              "AGOS_APPROVALS_PATH": str(tmp_path / "a" / "approvals.json"), "PYTHONPATH": ROOT})
    return e


def test_state_survives_kill_9_of_the_app_process(env, monkeypatch):
    tg = FakeTelegram()
    a = App(env, tg).start()
    adm = {"x-admin-code": CODE}
    assert httpx.put(a.url + "/api/admin/telegram/token", json={"token": TOKEN}, headers=adm, timeout=10).status_code == 200
    code = httpx.post(a.url + "/api/admin/telegram/pair", json={}, headers={**adm, "x-client-key": OWNER_KEY},
                      timeout=10).json()["code"]
    a.kill9()  # 1) pairing code issued, process killed before it is used

    for k in ("AGOS_VAULT_PATH", "AGOS_BYOK_KEK"):
        monkeypatch.setenv(k, env[k])
    from app import vault
    secret = vault.get("TELEGRAM_WEBHOOK_SECRET")
    b = App(env, tg).start()
    assert b.update(secret, 1, "/start " + code).status_code == 200
    assert _wait(lambda: "تم الربط" in tg.texts())
    assert b.update(secret, 2, "/secret SUPPLIER_PORTAL_KEY").status_code == 200
    assert _wait(lambda: tg.texts().count("SUPPLIER_PORTAL_KEY") >= 1)
    b.kill9()  # 2) the prompt for the secret value is pending, process killed

    c = App(env, tg).start()
    value = "".join(["sup", "plier-", "Zq7", "-portal-", "9931"])  # built at run time (gitleaks reads the source)
    n_before = len(tg.calls)
    assert c.update(secret, 3, value).status_code == 200
    assert _wait(lambda: any(m == "deleteMessage" for m, _ in tg.calls[n_before:]))
    assert _wait(lambda: vault.get("SUPPLIER_PORTAL_KEY") == value)  # stored in the vault, not started as a task
    assert "استلمتُ المهمة" not in tg.texts()
    state = b"".join(open(p, "rb").read() for p in __import__("glob").glob(str(os.path.dirname(env["AGOS_VAULT_PATH"]))
                                                                          + "/telegram_state.sqlite3*"))
    assert value.encode() not in state  # not in the state database or its WAL
    assert c.update(secret, 4, "/status").status_code == 200
    assert _wait(lambda: len([1 for m, _ in tg.calls if m == "sendMessage"]) > 0 and "AGOS" in tg.texts())
    _wait(lambda: False, 0.5)
    n_status = len(tg.calls)
    c.kill9()  # 3) update 4 was processed, process killed; Telegram redelivers it to the new process

    d = App(env, tg).start()
    _wait(lambda: False, 1.0)  # startup recovery has run
    n_after_start = len(tg.calls)
    assert d.update(secret, 4, "/status").status_code == 200
    assert d.update(secret, 3, value).status_code == 200  # the secret value redelivered: not stored or echoed again
    _wait(lambda: False, 1.0)
    assert len(tg.calls) == n_after_start  # nothing processed again
    assert n_after_start >= n_status
    h = httpx.get(d.url + "/health", timeout=5).json()
    assert h["telegram_state"]["backend"] == "sqlite" and h["telegram_state"]["reason"] == "no_database_configured"
    d.kill9()
    tg.srv.shutdown()
