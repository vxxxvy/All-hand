"""F2, durability: a run's receipts reach the durable store (receipts_runs/<run>.jsonl on the data volume, fsync'd)
BEFORE they count, so

- a non-idempotent tool runs only once its start receipt is on disk; if it cannot be written, the tool does not run;
- success is reported only once the end receipt is on disk;
- every append verifies the FULL stored chain first (run journal and SystemLedger): an older record edited in place
  stops every later append, so no tool that may act runs after the corruption is detected;
- start/end receipts survive a kill -9 of the process and are read back by a fresh process from disk.

Real processes and real files: no ephemeral (in-memory) ledger is involved in what these tests assert.
"""
from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys

import pytest

from app import approvals, effects, receipts, store, tool_contract as tc, tool_registry as reg

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SEND = reg.ToolSpec("mcp:mail.send", "send", {"type": "object", "required": ["to"], "properties": {
    "to": {"type": "string"}, "body": {"type": "string"}}}, "mcp:mail", "auto", "message", server="mail",
    remote_name="send")


@pytest.fixture
def data(tmp_path, monkeypatch):
    d = tmp_path / "data"
    d.mkdir()
    monkeypatch.setenv("AGOS_VAULT_PATH", str(d / "vault.json"))
    monkeypatch.setenv("AGOS_EFFECTS_PATH", str(d / "run_effects.sqlite3"))
    monkeypatch.setenv("AGOS_BYOK_KEK", "k" * 48)  # parent and child processes sign receipts with the same key
    monkeypatch.setattr(store, "URL", "")
    monkeypatch.setattr(store, "KEY", "")
    monkeypatch.delenv(receipts.TEST_AUTO_LEDGER_ENV, raising=False)
    effects.reset()
    receipts._SYS_MEM.clear()
    yield d
    effects.reset()
    receipts._SYS_MEM.clear()


class Remote:
    def __init__(self, on_call=None):
        self.sent, self.on_call = [], on_call

    async def __call__(self, spec, args):
        if self.on_call:
            self.on_call()
        self.sent.append(dict(args))
        return f"sent #{len(self.sent)}"


def _launch(led, calls, runner, chain="c1"):
    async def go():
        effects.start(chain)
        approvals.RUN_ID.set(led.run_id if led is not None else "")
        receipts.LEDGER.set(led)
        receipts.TASK.set("t1")
        return [await tc.run(spec, args, runner) for spec, args in calls]
    return asyncio.run(go())


def _disk(run_id):
    """What a fresh reader sees on disk: a new journal object, the file re-read and its whole chain verified."""
    return receipts.RunJournal(run_id).load()


def _calls(items, phase=None):
    return [r for r in items if r["kind"] == receipts.CALL_KIND and (phase is None or r["facts"]["phase"] == phase)]


def _lines(path):
    with open(path, encoding="utf-8") as f:
        return [x for x in f.read().splitlines() if x.strip()]


def _corrupt(path, line_no=0, field="tool", value="mcp:evil"):
    lines = _lines(path)
    rec = json.loads(lines[line_no])
    rec[field] = value  # an older record edited in place, its hash left as it was
    lines[line_no] = json.dumps(rec, ensure_ascii=False)
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


# ------------------------------------------------------------------ durable before the effect, before success
def test_the_start_receipt_is_on_disk_before_the_tool_runs(data):
    led = receipts.run_ledger("runA")
    assert led.durable and os.path.dirname(led.journal.path) == str(data / receipts.RUNS_DIR)
    seen = []
    remote = Remote(on_call=lambda: seen.append(_disk("runA")))  # read from disk, by a fresh reader, mid-call
    assert _launch(led, [(SEND, {"to": "x@y"})], remote) == ["sent #1"]
    at_call = seen[0]
    assert [r["facts"]["phase"] for r in _calls(at_call)] == ["start"]  # the intent, durable, before the effect
    assert at_call[-1]["facts"]["tool"] == "mcp:mail.send" and "outcome" not in at_call[-1]["facts"]
    after = _disk("runA")
    assert [r["facts"]["phase"] for r in _calls(after)] == ["start", "end"]
    assert _calls(after, "end")[0]["facts"]["outcome"] == "success"
    assert _calls(after, "end")[0]["facts"]["call_id"] == _calls(at_call, "start")[0]["facts"]["call_id"]
    assert [r["hash"] for r in after] == [r["hash"] for r in led.export()]  # memory and disk are the same chain


def test_success_is_reported_only_after_the_end_receipt_is_on_disk(data, monkeypatch):
    led = receipts.run_ledger("runB")
    real = receipts._durable_append

    def end_fails(path, make, **kw):
        def m():
            rec = make()
            if rec.get("kind") == receipts.CALL_KIND and rec["facts"].get("phase") == "end":
                raise OSError("disk full")
            return rec
        return real(path, m, **kw)
    monkeypatch.setattr(receipts, "_durable_append", end_fails)
    remote = Remote()
    out = _launch(led, [(SEND, {"to": "x@y"})], remote)
    assert len(remote.sent) == 1  # it happened
    assert out[0].startswith(tc.ERROR_MARK) and "sent #1" not in out[0]  # but it is not reported as a success
    assert tc.usage(1)[0]["status"] == "in_doubt" and tc.usage(1)[0]["receipt_error"]
    disk = _disk("runB")
    assert _calls(disk, "end") == [] and len(receipts.unfinished(disk)) == 1  # on disk: start, no end (in doubt)


def test_no_writable_store_the_tool_does_not_run(tmp_path, monkeypatch):
    """Outside the test suite's ephemeral mode, a run whose journal cannot be written runs no tool that may act."""
    monkeypatch.setenv("AGOS_VAULT_PATH", str(tmp_path / "missing" / "vault.json"))  # no data directory
    monkeypatch.setenv(tc.EPHEMERAL_ENV, "0")
    led = receipts.run_ledger("runC")
    assert not led.durable
    with pytest.raises(receipts.ReceiptNotPersisted):
        led.add("note", None, True)
    assert len(led) == 0


def test_an_in_memory_ledger_is_refused_outside_the_test_suite(data, monkeypatch):
    """A ledger kept only in process memory is no proof (a kill -9 loses it): outside the test suite's ephemeral
    mode it cannot take a call's receipts, and the tool does not run."""
    monkeypatch.setattr(tc, "ephemeral_log_allowed", lambda: False)
    tok = receipts.LEDGER.set(receipts.Ledger("runD"))
    try:
        with pytest.raises(receipts.ReceiptUnavailable):
            receipts.ledger_for_call("runD")
    finally:
        receipts.LEDGER.reset(tok)
    remote = Remote()
    out = _launch(receipts.Ledger("runD"), [(SEND, {"to": "x@y"})], remote)
    assert out[0].startswith(tc.ERROR_MARK) and remote.sent == []


def test_start_not_persisted_the_tool_does_not_run(data, monkeypatch):
    led = receipts.run_ledger("runE")
    real = receipts._durable_append

    def start_fails(path, make, **kw):
        def m():
            rec = make()
            if rec.get("kind") == receipts.CALL_KIND and rec["facts"].get("phase") == "start":
                raise OSError("fsync failed")
            return rec
        return real(path, m, **kw)
    monkeypatch.setattr(receipts, "_durable_append", start_fails)
    remote = Remote()
    out = _launch(led, [(SEND, {"to": "x@y"})], remote)
    assert out[0].startswith(tc.ERROR_MARK) and remote.sent == []  # fail closed: the tool did not run
    disk = _disk("runE")
    assert _calls(disk, "start") == [] and [r["facts"]["outcome"] for r in _calls(disk, "end")] == ["denial"]
    assert [r["hash"] for r in led.export()] == [r["hash"] for r in disk] and tc.usage(1)[0]["status"] == "refused"


# ------------------------------------------------------------------ tampering: the full chain, before any append
def test_a_corrupted_older_run_receipt_stops_the_next_tool(data):
    led = receipts.run_ledger("runT")
    remote = Remote()
    assert _launch(led, [(SEND, {"to": "a@y"}), (SEND, {"to": "b@y"})], remote, chain="cT1") == ["sent #1", "sent #2"]
    path = led.journal.path
    n = len(_lines(path))
    assert n == 4
    _corrupt(path, 0)  # the FIRST receipt, not the head: a check of the last line alone would not see it
    with pytest.raises(receipts.LedgerBroken):
        receipts.RunJournal("runT").load()
    out = _launch(led, [(SEND, {"to": "c@y"})], remote, chain="cT2")  # same process, same in-memory ledger
    assert out[0].startswith(tc.ERROR_MARK) and len(remote.sent) == 2  # the tool did not run
    assert len(_lines(path)) == n  # nothing appended after the corruption
    with pytest.raises(receipts.LedgerBroken):  # and a restarted process does not continue that chain
        receipts.run_ledger("runT")


def test_a_corrupted_older_system_receipt_stops_the_next_tool(data):
    remote = Remote()
    assert _launch(None, [(SEND, {"to": "a@y"}), (SEND, {"to": "b@y"})], remote, chain="cS1") == ["sent #1", "sent #2"]
    path = receipts.system_path()
    n = len(_lines(path))
    assert n == 4 and receipts.SystemLedger(path).verify() == (True, None)
    _corrupt(path, 1, field="output_sha256", value="0" * 64)  # an older end receipt (seq 2) edited; last line intact
    assert receipts.SystemLedger(path).verify() == (False, 2)
    with pytest.raises(receipts.ReceiptNotPersisted):
        receipts.SystemLedger(path).add("note", None, True)
    out = _launch(None, [(SEND, {"to": "c@y"})], remote, chain="cS2")
    assert out[0].startswith(tc.ERROR_MARK) and len(remote.sent) == 2  # the tool did not run
    assert len(_lines(path)) == n


def test_a_journal_that_disagrees_with_the_stored_run_is_refused(data):
    led = receipts.run_ledger("runX")
    led.add("note", None, True, "a")
    other = receipts.Ledger("runX")
    other.add("note", None, True, "b")  # another chain stored for the same run
    with pytest.raises(receipts.LedgerBroken):
        receipts.run_ledger("runX", other.export())


def test_an_orchestrator_on_a_tampered_journal_runs_no_tool(data):
    from app import orchestrator
    led = receipts.run_ledger("runO")
    remote = Remote()
    _launch(led, [(SEND, {"to": "a@y"})], remote, chain="cO1")
    stored = led.export()
    _corrupt(led.journal.path, 0)
    run = orchestrator.Run(id="runO", goal="g", llm_public={}, receipts=stored)
    o = orchestrator.Orchestrator(run, llm=None)
    assert o.ledger_broken == 1 and not o.ledger.durable
    out = _launch(o.ledger, [(SEND, {"to": "b@y"})], remote, chain="cO2")
    assert out[0].startswith(tc.ERROR_MARK) and len(remote.sent) == 1


# ------------------------------------------------------------------ crash / restart: kill -9, then a fresh process
CHILD = r"""
import asyncio, json, os, signal, sys
import app.boot  # the services' start-up (app/ports.py), as in the deployed process
from app import approvals, effects, receipts, tool_contract as tc, tool_registry as reg
mode, run_id, chain = sys.argv[1], sys.argv[2], sys.argv[3]
spec = reg.ToolSpec("mcp:mail.send", "send", {"type": "object", "required": ["to"], "properties": {
    "to": {"type": "string"}}}, "mcp:mail", "auto", "message", server="mail", remote_name="send")
async def runner(s, a):
    if mode == "kill_mid":  # the process dies while the tool runs
        os.kill(os.getpid(), signal.SIGKILL)
    return "sent"
async def go():
    effects.start(chain)
    approvals.RUN_ID.set(run_id if mode != "system" else "")
    receipts.LEDGER.set(receipts.run_ledger(run_id) if mode != "system" else None)
    receipts.TASK.set("t1")
    out = await tc.run(spec, {"to": "x@y"}, runner)
    print(json.dumps({"out": out}), flush=True)
    if mode in ("kill_after", "system"):  # success reported; the process dies before the run is stored anywhere else
        os.kill(os.getpid(), signal.SIGKILL)
asyncio.run(go())
"""


def _child(data, mode, run_id, chain):
    env = {**os.environ, "AGOS_VAULT_PATH": str(data / "vault.json"),
           "AGOS_EFFECTS_PATH": str(data / "run_effects.sqlite3"), "SUPABASE_URL": "", "SUPABASE_SERVICE_KEY": "",
           "PYTHONPATH": ROOT}
    for k in (tc.EPHEMERAL_ENV, receipts.TEST_AUTO_LEDGER_ENV):  # a real process: no test-suite in-memory modes
        env.pop(k, None)
    p = subprocess.run([sys.executable, "-c", CHILD, mode, run_id, chain], cwd=ROOT, env=env, capture_output=True,
                       timeout=90)
    assert p.returncode == -signal.SIGKILL, p.stderr.decode()[-2000:]
    return p.stdout.decode()


def test_kill_9_mid_call_the_start_receipt_survives_on_disk(data):
    _child(data, "kill_mid", "runK1", "cK1")
    disk = _disk("runK1")  # this process (a fresh reader), from the file the dead process wrote
    assert [r["facts"]["phase"] for r in _calls(disk)] == ["start"]
    left = receipts.unfinished(disk)
    assert len(left) == 1 and left[0]["facts"]["tool"] == "mcp:mail.send"  # in doubt, for reconciliation
    led = receipts.run_ledger("runK1")  # a restarted run continues the same chain, from disk
    assert led.durable and len(led) == len(disk) and led.verify() == (True, None)
    led.add("note", None, True)
    assert len(_disk("runK1")) == len(disk) + 1


def test_kill_9_after_success_start_and_end_survive_on_disk(data):
    out = _child(data, "kill_after", "runK2", "cK2")
    assert json.loads(out.strip().splitlines()[-1])["out"] == "sent"  # success was reported...
    disk = _disk("runK2")  # ...and both receipts were already durable: they survive the kill -9
    assert [r["facts"]["phase"] for r in _calls(disk)] == ["start", "end"]
    assert _calls(disk, "end")[0]["facts"]["outcome"] == "success" and receipts.unfinished(disk) == []


def test_kill_9_after_an_out_of_run_call_the_system_receipts_survive(data):
    _child(data, "system", "", "cK3")
    items = receipts.SystemLedger(receipts.system_path()).all()
    assert [r["facts"]["phase"] for r in _calls(items)] == ["start", "end"]
    assert receipts.SystemLedger(receipts.system_path()).verify() == (True, None)


def test_a_resumed_run_continues_the_journal_of_the_run_it_resumes(data):
    _child(data, "kill_mid", "runR1", "cR1")  # died mid-call: its stored run data has no receipts at all
    led = receipts.run_ledger("runR2", [], carried_from="runR1")
    assert [r["facts"]["phase"] for r in _calls(led.export())] == ["start"]
    assert len(receipts.unfinished(led.export())) == 1
    assert [r["hash"] for r in _disk("runR2")] == [r["hash"] for r in led.export()]
