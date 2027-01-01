"""Crash simulation with real processes: an agent's external action (a guarded tool call to a local fake service) is
interrupted by SIGKILL, and a new process continues the same run chain on the same data volume.

- killed after the service received the request, before the answer was recorded: the new process does NOT send it
  again; it reports the outcome as unknown (in_doubt).
- killed after the answer was recorded: the new process replays the recorded answer; the service sees one request.
- a fresh chain in the new process still acts normally (the guard blocks repeats, not work).
Plus, in process: a run launched by app.main.launch and continued from its stored form shares the chain, so a
resume through the real launch path does not repeat the action.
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

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Service:
    """The outside world: counts the requests it really received. `/hang` answers only after a long time."""
    def __init__(self):
        self.got: list = []
        got = self.got

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("content-length") or 0))
                got.append((self.path, json.loads(body or b"{}")))
                if self.path == "/hang":
                    time.sleep(30)
                out = json.dumps({"id": len(got)}).encode()
                self.send_response(200)
                self.send_header("content-length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, *a):
                pass
        self.port = _port()
        self.srv = ThreadingHTTPServer(("127.0.0.1", self.port), H)
        self.srv.daemon_threads = True
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


CHILD = r"""
import asyncio, json, os, sys, httpx
import app.boot  # the services' start-up (app/ports.py), as in the deployed process
from app import approvals, effects, receipts, tool_contract as tc, tool_registry as reg
url, chain, run_id, path, to = sys.argv[1:6]
spec = reg.ToolSpec("mcp:mail.send", "send", {"type": "object", "properties": {"to": {"type": "string"}}},
                    "mcp:mail", "auto", "message", server="mail", remote_name="send")
async def runner(spec, args):
    async with httpx.AsyncClient(timeout=60) as c:
        r = await c.post(url + path, json=args)
    return "sent " + r.text
async def go():
    effects.start(chain)
    approvals.RUN_ID.set(run_id)
    receipts.LEDGER.set(receipts.run_ledger(approvals.RUN_ID.get()))  # a run records into its durable ledger (F2)
    receipts.TASK.set("t1")
    out = await tc.run(spec, {"to": to}, runner)
    print(json.dumps({"out": out, "status": tc.usage(limit=1)[0]["status"]}), flush=True)
asyncio.run(go())
"""


@pytest.fixture
def world(tmp_path):
    svc = Service()
    env = {**os.environ, "AGOS_VAULT_PATH": str(tmp_path / "data" / "vault.json"),
           "AGOS_EFFECTS_PATH": str(tmp_path / "data" / "run_effects.sqlite3"), "SUPABASE_URL": "",
           "SUPABASE_SERVICE_KEY": "", "PYTHONPATH": ROOT,
           "AGOS_BYOK_KEK": "r" * 48}  # every restarted process signs its receipts with the same key (581-H2)
    (tmp_path / "data").mkdir()
    yield svc, env, tmp_path
    svc.close()


def _child(svc, env, chain, run_id, path, to="a@example.com"):
    return subprocess.Popen([sys.executable, "-c", CHILD, f"http://127.0.0.1:{svc.port}", chain, run_id, path, to],
                            cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def _wait(cond, timeout=20.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


def _finish(p, timeout=60):
    out, err = p.communicate(timeout=timeout)
    assert p.returncode == 0, err.decode()[-2000:]
    return json.loads(out.decode().strip().splitlines()[-1])


def test_killed_mid_call_the_action_is_not_repeated_after_restart(world):
    svc, env, _ = world
    p = _child(svc, env, "chainK", "run1", "/hang")
    assert _wait(lambda: len(svc.got) == 1)  # the outside world has the request; no answer recorded yet
    p.send_signal(signal.SIGKILL)
    p.wait(10)
    assert p.returncode == -signal.SIGKILL
    r = _finish(_child(svc, env, "chainK", "run2", "/ok"))  # the resumed run, new process, same data volume
    assert r["status"] == "in_doubt" and "نتيجته غير معروفة" in r["out"]
    assert len(svc.got) == 1  # not sent a second time
    r = _finish(_child(svc, env, "chainK", "run3", "/ok"))  # and not on a later resume either
    assert r["status"] == "in_doubt" and len(svc.got) == 1


def test_killed_after_the_answer_was_recorded_the_answer_is_replayed(world):
    svc, env, _ = world
    first = _finish(_child(svc, env, "chainR", "run1", "/ok"))
    assert first["status"] == "ok" and first["out"] == 'sent {"id": 1}'
    r = _finish(_child(svc, env, "chainR", "run2", "/ok"))
    assert r["status"] == "replayed" and r["out"] == 'sent {"id": 1}' and len(svc.got) == 1


def test_a_resume_with_another_recipient_is_a_conflict_not_a_replay(world):
    """The resumed process asks for the same slot with another recipient: nothing is sent, the earlier answer is
    not reported as this send, the change of recipient is named, and a later call of the tool is held."""
    svc, env, _ = world
    _finish(_child(svc, env, "chainX", "run1", "/ok"))
    r = _finish(_child(svc, env, "chainX", "run2", "/ok", to="b@example.com"))
    assert r["status"] == "replay_conflict" and len(svc.got) == 1
    assert not r["out"].startswith("sent") and "اختلاف جوهري في: to" in r["out"]
    r = _finish(_child(svc, env, "chainX", "run3", "/ok", to="b@example.com"))  # and not on a later resume either
    assert r["status"] == "replay_conflict" and len(svc.got) == 1


def test_a_new_chain_after_the_restart_still_acts(world):
    svc, env, _ = world
    _finish(_child(svc, env, "chainN1", "run1", "/ok"))
    r = _finish(_child(svc, env, "chainN2", "run9", "/ok"))
    assert r["status"] == "ok" and len(svc.got) == 2


# ---------------------------------------------------------------- the real launch path (in process)
def test_resume_through_launch_shares_the_chain_and_does_not_repeat(monkeypatch, tmp_path):
    from app import main, store, tool_contract as tc, tool_registry as reg
    monkeypatch.setenv("AGOS_VAULT_PATH", str(tmp_path / "v" / "vault.json"))
    (tmp_path / "v").mkdir()
    monkeypatch.setattr(store, "URL", "")
    sent = []
    spec = reg.ToolSpec("mcp:mail.send", "send", {"type": "object", "properties": {"to": {"type": "string"}}},
                        "mcp:mail", "auto", "message", server="mail", remote_name="send")

    async def runner(s, args):
        sent.append(args)
        return f"sent #{len(sent)}"
    seen = []

    class Orch:
        def __init__(self, run, llm, persist=None, prior=None):
            self.run = run

        async def execute(self):
            from app import receipts
            receipts.TASK.set("t1")
            seen.append((self.run.id, self.run.chain, await tc.run(spec, {"to": "x"}, runner)))
            self.run.set_status("done", "scripted")
    monkeypatch.setattr(main, "Orchestrator", Orch)
    monkeypatch.setattr(main, "LLM", lambda cfg: type("L", (), {"close": lambda s: asyncio.sleep(0)})())
    cfg = type("C", (), {"provider": "free", "owner": True, "public": lambda s: {"provider": "free"}})()
    main.RUNS.clear()
    main.TASKS.clear()

    async def go():
        first = await main.launch(main.RunRequest(goal="g"), "o" * 64, cfg)
        await main.TASKS[first.id]
        prior = {**first.full(), "status": "interrupted"}  # its stored form after a restart
        second = await main.launch(main.RunRequest(goal="g", resume_from=first.id), "o" * 64, cfg, prior=prior)
        await main.TASKS[second.id]
        with pytest.raises(main.ContinuationTaken):  # a second continuation of the same stopped run
            await main.launch(main.RunRequest(goal="g", resume_from=first.id), "o" * 64, cfg, prior=prior)
        third = await main.launch(main.RunRequest(goal="g", resume_from=second.id), "o" * 64, cfg,
                                  prior={**second.full(), "status": "interrupted"})
        await main.TASKS[third.id]
        return first, second, third
    try:
        first, second, third = asyncio.run(go())
    finally:
        main.RUNS.clear()
        main.TASKS.clear()
    assert len(sent) == 1
    assert [s[1] for s in seen] == [first.id] * 3  # one chain across all continuations
    assert seen[1][2] == "sent #1" and seen[2][2] == "sent #1"
    assert second.chain == third.chain == first.id
