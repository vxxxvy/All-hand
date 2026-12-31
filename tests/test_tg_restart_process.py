"""P1-1 with real processes: the app runs under uvicorn in a child process and is killed with SIGKILL (no shutdown
hook, nothing flushed), then a new process is started on the same data directory. Telegram is a local fake server.

Proves, without any in-process shortcut: a pairing code, a pending /secret prompt and the dedupe token of an update
all survive kill -9; the value sent after the restart goes to the vault (not a task, not the state file), and a
redelivered update is not processed again by the new process.
"""
import asyncio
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
    LIVE: list = []  # every started fake; tests/conftest.py closes them after each test (no server outlives its test)

    def __init__(self, slow: str | None = None, delay: float = 0.0):
        """`slow`: a sendMessage whose text contains it is answered only after `delay` seconds (a slow Telegram).
        `hold`: a threading.Event. If set before the stall, the stall lasts until the test sets the event, capped at
        `delay` seconds. `hold_expired` records whether the cap ran out first, so the stall's length does not depend on
        how fast the machine is."""
        self.calls: list = []
        self.slow, self.delay = slow, delay  # may be set after the start
        self.hold: threading.Event | None = None
        self.hold_expired = False
        calls, fake = self.calls, self
        ids = iter(range(100, 10 ** 6))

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
                if fake.slow and method == "sendMessage" and fake.slow in (body.get("text") or ""):
                    if fake.hold is not None:
                        if not fake.hold.wait(fake.delay):
                            fake.hold_expired = True
                    else:
                        time.sleep(fake.delay)
                if method == "getMe":
                    res = {"id": 1, "username": "agos_owner_bot"}
                elif method == "getWebhookInfo":
                    res = {"url": "https://agos.example/api/telegram/webhook", "pending_update_count": 0}
                else:
                    res = {"message_id": next(ids)} if method == "sendMessage" else True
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
        self.srv.daemon_threads = True
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True, name=f"fake-telegram:{self.port}")
        self.thread.start()
        FakeTelegram.LIVE.append(self)

    def close(self) -> None:
        if self.hold is not None:
            self.hold.set()  # a failed test must not leave a request stalled
        if self in FakeTelegram.LIVE:
            FakeTelegram.LIVE.remove(self)
            self.srv.shutdown()
            self.srv.server_close()
            self.thread.join(5)

    def texts(self) -> str:
        return " ".join(b.get("text", "") for m, b in self.calls if m == "sendMessage")


LAUNCH = ("import os, sys, uvicorn\n"
          "from app import telegram\n"
          "telegram.API = sys.argv[1]\n"
          "from app.main import app\n"
          "if os.environ.get('AGOS_TEST_STUB_LLM'):\n"  # tests only: a model that fails at once (no network)
          "    from app import main\n"
          "    main.store.ephemeral_allowed = lambda: True\n"  # tests only: no run store here (F4: labelled ephemeral)
          "    class L:\n"
          "        usage = type('U', (), {'as_dict': lambda s: {}, 'last_error': None})()\n"
          "        async def chat(self, *a, **k):\n"
          "            raise RuntimeError('stub model')\n"
          "        chat_json = chat_long = chat\n"
          "        async def close(self):\n"
          "            pass\n"
          "    real = main.launch\n"
          "    async def launch(*a, **k):\n"
          "        k['llm_factory'] = lambda c: L()\n"
          "        return await real(*a, **k)\n"
          "    main.launch = launch\n"
          "    telegram._cfg = lambda lk: type('C', (), {'provider': 'platform', 'owner': True,\n"
          "                                              'public': lambda s: {'provider': 'stub'}})()\n"
          "uvicorn.run(app, host='127.0.0.1', port=int(sys.argv[2]), log_level='warning')\n")


class App:
    LIVE: list = []  # started app processes; tests/conftest.py kills any still alive after its test

    def __init__(self, env: dict, tg: FakeTelegram):
        self.env, self.tg, self.proc, self.port = env, tg, None, None

    def start(self, may_die: bool = False):
        """`may_die`: an armed crash point may be reached by the startup recovery, before /health answers."""
        self.port = _port()
        self.proc = subprocess.Popen([sys.executable, "-c", LAUNCH, f"http://127.0.0.1:{self.tg.port}", str(self.port)],
                                     cwd=ROOT, env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        App.LIVE.append(self)
        end = time.time() + 30
        while time.time() < end:
            try:
                if httpx.get(self.url + "/health", timeout=1).status_code == 200:
                    return self
            except httpx.HTTPError:
                pass
            if self.proc.poll() is not None:
                if may_die and self.proc.returncode == -signal.SIGKILL:
                    return self
                raise RuntimeError(self.proc.stderr.read().decode()[-2000:])
            time.sleep(0.1)
        raise RuntimeError("app did not start")

    def died_by_itself(self, timeout=15):
        """AGOS_CRASH_AT: the process sent itself SIGKILL at the armed point."""
        self.proc.wait(timeout)
        assert self.proc.returncode == -signal.SIGKILL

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


LEASE = "2"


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
              "AGOS_APPROVALS_PATH": str(tmp_path / "a" / "approvals.json"), "PYTHONPATH": ROOT,
              "AGOS_TG_LEASE": LEASE,  # short leases: a dead process's work is taken over within seconds
              "AGOS_POLICY_STATE_DIR": str(tmp_path / "policy_state")})
    policy_init(e)
    return e


def policy_init(e: dict) -> None:
    """Audit 22, H-2, and directive 5 §1.2: production does not infer a fresh install from missing files; the owner
    declares it once, with --force (in production «uninitialised» is what a deleted folder looks like). Every fixture
    that runs the app in production mode calls this (pg_env in test_tg_state_postgres.py too)."""
    assert e.get("AGOS_POLICY_STATE_DIR"), "production needs AGOS_POLICY_STATE_DIR outside the vault folder"
    r = subprocess.run([sys.executable, "-m", "app.cli", "policy", "init", "--force"], env=e, cwd=ROOT,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr



def _state_snapshot(db: str) -> bytes:
    """A consistent view of the state database for a leak check, never a glob-then-open of live files.

    A connection holds a read transaction for the whole scan. While it is open SQLite neither deletes the -wal (only
    the last connection's close does) nor resets it past this reader's mark, so a concurrent checkpoint can only copy
    frames into the main file. Whatever the checkpoint has or has not moved yet, the secret's bytes are then in the raw
    main file, in the raw -wal, or in the page-by-page backup of the committed state. All three are returned. A
    missing main database raises, and a vanished -wal is never taken to mean "no secret"."""
    import sqlite3
    if not os.path.exists(db):
        raise FileNotFoundError(db)
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, isolation_level=None)
    try:
        con.execute("BEGIN")
        con.execute("SELECT count(*) FROM sqlite_master").fetchone()  # takes the WAL read lock
        raw = b""
        for p in (db, db + "-wal"):
            if os.path.exists(p):  # -wal exists while this reader is open if the database is in WAL mode
                with open(p, "rb") as f:
                    raw += f.read()
        dst = sqlite3.connect(":memory:")
        try:
            con.backup(dst)
            image = dst.serialize()
        finally:
            dst.close()
        con.execute("COMMIT")
    finally:
        con.close()
    return raw + image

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
    secret = vault.read("TELEGRAM_WEBHOOK_SECRET", "owner", "test")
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
    assert _wait(lambda: vault.read("SUPPLIER_PORTAL_KEY", "owner", "test") == value)  # stored in the vault, not started as a task
    assert "استلمتُ المهمة" not in tg.texts()
    state = _state_snapshot(os.path.join(os.path.dirname(env["AGOS_VAULT_PATH"]), "telegram_state.sqlite3"))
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
    assert httpx.get(d.url + "/health", timeout=5).json() == {"status": "ok"}
    h = httpx.get(d.url + "/api/admin/health", headers={"X-Admin-Code": CODE}, timeout=5).json()
    assert h["telegram_state"]["backend"] == "sqlite" and h["telegram_state"]["reason"] == "no_database_configured"
    d.kill9()
    tg.close()


# ------------------------------------------------------------------ kill -9 at the armed loss windows (AGOS_CRASH_AT)
def _linked_app(env, tg, monkeypatch):
    """Token + pairing in a first process, then killed: returns the webhook secret."""
    a = App(env, tg).start()
    adm = {"x-admin-code": CODE}
    assert httpx.put(a.url + "/api/admin/telegram/token", json={"token": TOKEN}, headers=adm, timeout=10).status_code == 200
    code = httpx.post(a.url + "/api/admin/telegram/pair", json={}, headers={**adm, "x-client-key": OWNER_KEY},
                      timeout=10).json()["code"]
    for k in ("AGOS_VAULT_PATH", "AGOS_BYOK_KEK"):
        monkeypatch.setenv(k, env[k])
    from app import vault
    secret = vault.read("TELEGRAM_WEBHOOK_SECRET", "owner", "test")
    assert a.update(secret, 1, "/start " + code).status_code == 200
    assert _wait(lambda: "تم الربط" in tg.texts())
    # Telegram has the reply, but the process may not have written `sent`/`done` yet. Killed before that, the next
    # process would recover update 1 and send the pairing reply again (at-least-once by design, app/tg_state.py),
    # which the tests below would count as their own. Under load this happened: wait until the store is settled.
    assert _wait(lambda: _settled(env), 20), "the linking process did not settle its inbox and outbox"
    a.kill9()
    return secret


def _settled(env) -> bool:
    """Every update done and every outbox message sent, on the store the app uses (SQLite here, Postgres in
    tests/test_tg_state_postgres.py)."""
    if env.get("SUPABASE_URL"):
        k = env["SUPABASE_SERVICE_KEY"]
        r = httpx.get(env["SUPABASE_URL"].rstrip("/") + "/rest/v1/telegram_state",
                      params={"select": "kind,status", "kind": "in.(update,outbox)"},
                      headers={"apikey": k, "Authorization": f"Bearer {k}"}, timeout=5)
        r.raise_for_status()
        rows = r.json()
    else:
        rows = [{"kind": kd, "status": x["status"]} for kd in ("update", "outbox") for x in _state(env, kd)]
    return all(x["status"] == ("done" if x["kind"] == "update" else "sent") for x in rows)


def _state(env, kind):
    import sqlite3
    path = os.path.join(os.path.dirname(env["AGOS_VAULT_PATH"]), "telegram_state.sqlite3")
    with sqlite3.connect(path) as c:
        c.row_factory = sqlite3.Row
        return [dict(r) for r in c.execute("select * from telegram_state where kind = ?", (kind,))]


def _crashing(env, point):
    return {**env, "AGOS_CRASH_AT": point, "AGOS_TEST_STUB_LLM": "1"}


def test_kill9_right_after_the_update_is_stored_it_is_processed_by_the_next_process(env, monkeypatch):
    tg = FakeTelegram()
    secret = _linked_app(env, tg, monkeypatch)
    b = App(_crashing(env, "inbox.after_receive"), tg).start()
    with pytest.raises(httpx.HTTPError):  # killed before answering Telegram
        b.update(secret, 2, "/status")
    b.died_by_itself()
    assert [r["status"] for r in _state(env, "update") if r["key"].endswith(":2")] == ["received"]
    c = App({**env, "AGOS_TEST_STUB_LLM": "1"}, tg).start()  # nobody resends anything
    assert _wait(lambda: "AGOS يعمل" in tg.texts())
    assert c.update(secret, 2, "/status").status_code == 200  # Telegram's own redelivery (no 200 was seen)
    _wait(lambda: False, 1.0)
    assert tg.texts().count("AGOS يعمل") == 1
    c.kill9()
    assert [r["status"] for r in _state(env, "update") if r["key"].endswith(":2")] == ["done"]
    tg.close()


def test_kill9_after_the_watch_is_registered_starts_the_task_once(env, monkeypatch):
    tg = FakeTelegram()
    secret = _linked_app(env, tg, monkeypatch)
    b = App(_crashing(env, "launch.after_register"), tg).start()
    assert b.update(secret, 2, "اكتب رسالة ترحيب").status_code == 200  # acked, then killed while launching
    b.died_by_itself()
    assert [w["status"] for w in _state(env, "watch")] == ["registered"]
    c = App({**env, "AGOS_TEST_STUB_LLM": "1"}, tg).start()
    assert _wait(lambda: "استلمتُ المهمة" in tg.texts())
    assert _wait(lambda: "انتهت المهمة" in tg.texts(), 20)  # the stub model fails it at once; the result is delivered
    _wait(lambda: False, 1.0)
    c.kill9()
    w = _state(env, "watch")
    assert len(w) == 1 and w[0]["status"] == "delivered"
    assert tg.texts().count("استلمتُ المهمة") == 1 and tg.texts().count("انتهت المهمة") == 1
    d = App({**env, "AGOS_TEST_STUB_LLM": "1"}, tg).start()
    assert d.update(secret, 2, "اكتب رسالة ترحيب").status_code == 200  # redelivered to a third process
    _wait(lambda: False, 1.5)
    d.kill9()
    assert len(_state(env, "watch")) == 1 and tg.texts().count("استلمتُ المهمة") == 1
    tg.close()


def test_kill9_after_telegram_accepted_a_reply_resends_it_once_and_never_marks_unsent_as_sent(env, monkeypatch):
    tg = FakeTelegram()
    secret = _linked_app(env, tg, monkeypatch)
    b = App(_crashing(env, "outbox.after_send"), tg).start()
    assert b.update(secret, 2, "/status").status_code == 200
    b.died_by_itself()
    assert tg.texts().count("AGOS يعمل") == 1
    # Telegram got it, the process died before saving "sent": the row is still "sending", never "sent"
    assert sorted(r["status"] for r in _state(env, "outbox")).count("sending") == 1
    c = App({**env, "AGOS_TEST_STUB_LLM": "1"}, tg).start()
    assert _wait(lambda: tg.texts().count("AGOS يعمل") == 2)  # at least once: the one documented duplicate
    _wait(lambda: False, 1.0)
    c.kill9()
    assert {r["status"] for r in _state(env, "outbox")} == {"sent"}
    d = App({**env, "AGOS_TEST_STUB_LLM": "1"}, tg).start()
    _wait(lambda: False, 1.5)
    d.kill9()
    assert tg.texts().count("AGOS يعمل") == 2  # bounded
    tg.close()


def test_kill9_before_a_reply_is_sent_sends_it_once_after_restart(env, monkeypatch):
    tg = FakeTelegram()
    secret = _linked_app(env, tg, monkeypatch)
    b = App(_crashing(env, "outbox.before_send"), tg).start()
    assert b.update(secret, 2, "/status").status_code == 200
    b.died_by_itself()
    assert "AGOS يعمل" not in tg.texts()
    c = App({**env, "AGOS_TEST_STUB_LLM": "1"}, tg).start()
    assert _wait(lambda: "AGOS يعمل" in tg.texts())
    _wait(lambda: False, 1.0)
    c.kill9()
    assert tg.texts().count("AGOS يعمل") == 1 and {r["status"] for r in _state(env, "outbox")} == {"sent"}
    tg.close()


# ------------------------------------------------------------------ the real main.launch: claim -> first save -> executing
def _watch(env):
    [w] = _state(env, "watch")
    return w, json.loads(w["payload"])


@pytest.mark.parametrize("point", ["launch.after_claim", "launch.after_first_save"])
def test_kill9_after_the_claim_before_executing_runs_the_same_task_once_after_restart(env, monkeypatch, point):
    tg = FakeTelegram()
    secret = _linked_app(env, tg, monkeypatch)
    b = App(_crashing(env, point), tg).start()  # the real main.launch (only the model is a stub)
    assert b.update(secret, 2, "اكتب رسالة ترحيب").status_code == 200
    b.died_by_itself()
    w, p = _watch(env)
    assert w["status"] == "running" and not p.get("executing") and "انتهت المهمة" not in tg.texts()
    rid = w["run_id"]
    c = App({**env, "AGOS_TEST_STUB_LLM": "1"}, tg).start()
    assert _wait(lambda: "انتهت المهمة" in tg.texts(), 20)
    _wait(lambda: False, 1.0)
    c.kill9()
    w, p = _watch(env)
    assert w["run_id"] == rid and w["status"] == "delivered" and p["relaunches"] == 1 and p["executing"]
    t = tg.texts()
    assert t.count(f"انتهت المهمة {rid}") == 1 and t.count("استلمتُ المهمة") == 1 and t.count("بالمعرّف نفسه") == 1
    d = App({**env, "AGOS_TEST_STUB_LLM": "1"}, tg).start()  # once more: nothing is started or sent again
    assert d.update(secret, 2, "اكتب رسالة ترحيب").status_code == 200
    _wait(lambda: False, 1.5)
    d.kill9()
    assert tg.texts().count(f"انتهت المهمة {rid}") == 1 and len(_state(env, "watch")) == 1


def test_kill9_after_executing_began_is_not_run_twice_and_the_notice_does_not_claim_a_record(env, monkeypatch):
    tg = FakeTelegram()
    secret = _linked_app(env, tg, monkeypatch)
    b = App(_crashing(env, "launch.after_executing"), tg).start()
    assert b.update(secret, 2, "اكتب رسالة ترحيب").status_code == 200
    b.died_by_itself()
    c = App({**env, "AGOS_TEST_STUB_LLM": "1"}, tg).start()
    assert _wait(lambda: "لم يُحفظ لها سجل" in tg.texts(), 20)
    _wait(lambda: False, 1.5)
    c.kill9()
    w, p = _watch(env)
    assert w["status"] == "interrupted_notified" and not p.get("relaunches")
    assert "انتهت المهمة" not in tg.texts() and "العمل المنجز محفوظ" not in tg.texts()


# ------------------------------------------------------------------ two live processes: no lease is taken from a live one
def test_a_second_live_process_recovering_does_not_take_inbox_or_outbox_leases_of_the_first(env, monkeypatch):
    """Process A holds the inbox lease (processing /help) and the outbox lease (sending its reply, which a slow
    Telegram does not answer until the test releases it). Process B starts on the same store and runs its startup
    recovery, then its state loop for 5 s (2.5 lease lengths), while A is still stalled. B must take neither lease:
    the reply is sent once, by A.

    The stall used to be a fixed 9 s. Under load (CI, two suites at once), starting B took 4-7.5 s, so the check
    fell after the stall ended. A had then finished legitimately ('done'), and the test failed although nothing was
    wrong. The stall now ends only when the test releases it (capped at 25 s, below the client's 30 s timeout), and
    the test asserts that the stall was still in effect at the check."""
    from app.telegram import HELP
    marker = HELP.splitlines()[0][:30]
    tg = FakeTelegram()
    secret = _linked_app(env, tg, monkeypatch)
    n0 = tg.texts().count(marker)  # the pairing reply holds the same help text
    tg.hold = threading.Event()
    tg.slow, tg.delay = "/help — ", 25.0
    a = App(env, tg).start()
    assert a.update(secret, 2, "/help").status_code == 200
    assert _wait(lambda: tg.texts().count(marker) == n0 + 1, 10)  # A is inside the send (Telegram stalls)
    [u] = [r for r in _state(env, "update") if r["status"] == "processing"]
    [o] = [r for r in _state(env, "outbox") if r["status"] == "sending"]
    holder_a = json.loads(u["payload"])["holder"]
    assert json.loads(o["payload"])["holder"] == holder_a
    b = App(env, tg).start()  # the second instance: its recovery and state loop run during the stall
    _wait(lambda: False, 5.0)
    assert tg.texts().count(marker) == n0 + 1  # B sent nothing
    [u2] = [r for r in _state(env, "update") if r["key"] == u["key"]]
    [o2] = [r for r in _state(env, "outbox") if r["key"] == o["key"]]
    assert u2["status"] == "processing" and json.loads(u2["payload"])["holder"] == holder_a and u2["attempts"] == 1
    assert o2["status"] == "sending" and json.loads(o2["payload"])["holder"] == holder_a and o2["attempts"] == 1
    assert not tg.hold_expired, "the stall ended before the check: the check proves nothing"
    tg.hold.set()  # Telegram answers A now
    assert _wait(lambda: [r["status"] for r in _state(env, "outbox") if r["key"] == o["key"]] == ["sent"], 15)
    assert _wait(lambda: [r["status"] for r in _state(env, "update") if r["key"] == u["key"]] == ["done"], 10)
    _wait(lambda: False, 2 * float(LEASE) + 1)  # well past a lease length: still nothing more
    a.kill9()
    b.kill9()
    assert tg.texts().count(marker) == n0 + 1
    [u3] = [r for r in _state(env, "update") if r["key"] == u["key"]]
    assert u3["attempts"] == 1  # processed once, by A


# ------------------------------------------------------------------ kill -9 between two parts of a long message
@pytest.mark.parametrize("nth", [1, 2])
def test_kill9_after_a_part_was_accepted_before_it_was_recorded_repeats_only_that_part(env, monkeypatch, nth):
    """A 3-part message. The process is SIGKILLed after Telegram accepted part `nth` and before parts_done recorded
    it. The next process (same store) resumes: part `nth` is sent at most twice, earlier parts once (recorded
    before the crash), later parts once; the message ends "sent" with parts_done = 2."""
    from app import tg_state
    from app.telegram import MSG_LIMIT
    tg = FakeTelegram()
    _linked_app(env, tg, monkeypatch)
    parts = ["\u0623" * MSG_LIMIT, "\u0628" * MSG_LIMIT, "\u062a" * 50]
    monkeypatch.setenv("AGOS_TG_STATE_PATH", os.path.join(os.path.dirname(env["AGOS_VAULT_PATH"]), "telegram_state.sqlite3"))
    tg_state.reset()  # the app's own store (the same file the child processes use)
    assert asyncio.run(tg_state.enqueue("long-msg", "", 555, None, "sendMessage",
                                        {"text": "".join(parts), "buttons": None}))
    tg_state.reset()
    b = App({**env, "AGOS_CRASH_AT": f"outbox.after_part#{nth}"}, tg).start(may_die=True)  # recovery sends it
    b.died_by_itself(20)
    sent = lambda: [bd.get("text") for m, bd in tg.calls if m == "sendMessage"]  # noqa: E731
    assert sent().count(parts[nth - 1]) == 1 and parts[nth] not in sent()  # killed right after part nth
    [o] = [r for r in _state(env, "outbox") if r["key"] == "out:long-msg"]
    assert o["status"] == "sending" and json.loads(o["payload"]).get("parts_done", 0) == nth - 1
    c = App(env, tg).start()  # same store; takes the message once the dead sender's lease has expired
    assert _wait(lambda: [r["status"] for r in _state(env, "outbox") if r["key"] == "out:long-msg"] == ["sent"], 20)
    c.kill9()
    s = sent()
    counts = [s.count(p) for p in parts]
    expect = [1, 1, 1]
    expect[nth - 1] = 2  # only the part accepted-but-not-recorded is repeated, once
    assert counts == expect
    [o] = [r for r in _state(env, "outbox") if r["key"] == "out:long-msg"]
    assert json.loads(o["payload"])["parts_done"] == 2
    tg_state.reset()


# ------------------------------------------------------------------ the leak check itself is checked
def _wal_db(tmp_path, value: bytes | None):
    import sqlite3
    db = str(tmp_path / "telegram_state.sqlite3")
    w = sqlite3.connect(db, isolation_level=None)
    w.execute("PRAGMA journal_mode=WAL")
    w.execute("PRAGMA wal_autocheckpoint=0")  # frames stay in the -wal until the test checkpoints
    w.execute("CREATE TABLE kv (k TEXT PRIMARY KEY, v BLOB)")
    for n in range(200):
        w.execute("INSERT INTO kv VALUES (?, ?)", (f"k{n}", os.urandom(64)))
    if value is not None:
        w.execute("INSERT INTO kv VALUES ('canary', ?)", (value,))
    return db, w


def _checkpointing(db, stop):
    import sqlite3
    c = sqlite3.connect(db, isolation_level=None)
    try:
        while not stop.is_set():
            for mode in ("PASSIVE", "FULL", "RESTART", "TRUNCATE"):
                try:
                    c.execute(f"PRAGMA wal_checkpoint({mode})").fetchone()
                except sqlite3.OperationalError:
                    pass
    finally:
        c.close()


def test_snapshot_finds_a_value_while_a_checkpoint_runs(tmp_path):
    import threading
    canary = b"canary-" + os.urandom(12).hex().encode()
    db, w = _wal_db(tmp_path, canary)
    assert os.path.getsize(db + "-wal") > 0  # the value starts in the -wal only
    stop = threading.Event()
    t = threading.Thread(target=_checkpointing, args=(db, stop), daemon=True)
    t.start()
    try:
        for _ in range(60):
            assert canary in _state_snapshot(db)  # wherever the checkpoint has moved it, it is seen
    finally:
        stop.set()
        t.join(5)
        w.close()
    assert canary in _state_snapshot(db)  # after the last close removed the -wal: now in the main file


def test_snapshot_has_no_value_that_was_never_written(tmp_path):
    import threading
    db, w = _wal_db(tmp_path, None)
    stop = threading.Event()
    t = threading.Thread(target=_checkpointing, args=(db, stop), daemon=True)
    t.start()
    try:
        for _ in range(20):
            assert b"canary-" not in _state_snapshot(db)
    finally:
        stop.set()
        t.join(5)
        w.close()


def test_snapshot_refuses_a_missing_database(tmp_path):
    with pytest.raises(FileNotFoundError):
        _state_snapshot(str(tmp_path / "nope.sqlite3"))


def test_snapshot_still_sees_a_deleted_value_left_in_stale_wal_frames(tmp_path):
    canary = b"canary-" + os.urandom(12).hex().encode()
    db, w = _wal_db(tmp_path, canary)
    w.execute("PRAGMA secure_delete=ON")  # the committed pages are zeroed: only stale -wal frames keep the bytes
    w.execute("DELETE FROM kv WHERE k = 'canary'")
    try:
        assert canary in _state_snapshot(db)  # the leak check stays as strict as "not in the database or its WAL"
    finally:
        w.close()
