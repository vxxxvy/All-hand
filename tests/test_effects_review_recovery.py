"""The owner's review request (effect.review) is never lost between the ledger's review mark and the request (PR #499).

The mark is set in the ledger's atomic decision (app/effects.begin); the request is filed after it, in the requests
store. Before, only the call that set the mark (`first`) filed the request: a process killed in between, or a full
queue, left a slot held forever with nothing for the owner to see. Now every conflicting, unknown or held call of the
slot, and a sweep at start-up, finds the slot's request or files it; one per slot (the request id is recorded on the
mark, and the store returns the slot's existing request under a cross-process lock).

Separate OS processes, on SQLite and on real Postgres + PostgREST. `world` is a file every executed action is
appended to: what really reached the outside world.
"""
from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
import time

import pytest

from app import admin, approvals, effects, receipts, store, tool_contract as tc, tool_registry as reg
from tests import pg_stack

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PAY = reg.ToolSpec("mcp:pay.transfer", "pay", {"type": "object", "properties": {
    "payee": {"type": "string"}, "amount": {"type": "number"}}}, "mcp:ext", "auto", "money", server="ext",
    remote_name="transfer")
X = {"payee": "IBAN-1", "amount": 100}   # done before the stop
Y = {"payee": "IBAN-1", "amount": 900}   # the resumed call of slot 1 with another amount: replay_conflict
Z = {"payee": "IBAN-9", "amount": 50}    # a call of slot 2 of the same tool and task: held

CHILD = r"""
import asyncio, json, os, signal, sys
import app.boot  # the services' start-up (app/ports.py), as in the deployed process
from app import approvals, effects, receipts, tool_contract as tc, tool_registry as reg
chain, task, skip, args, world, mode = sys.argv[1], sys.argv[2], int(sys.argv[3]), json.loads(sys.argv[4]), sys.argv[5], sys.argv[6]
spec = reg.ToolSpec("mcp:pay.transfer", "pay", {"type": "object", "properties": {
    "payee": {"type": "string"}, "amount": {"type": "number"}}}, "mcp:ext", "auto", "money", server="ext",
    remote_name="transfer")
async def runner(spec, a):
    with open(world, "a") as f:
        f.write(json.dumps({"pid": os.getpid(), "args": a}) + "\n")
    return "paid %s" % a["amount"]
if mode == "kill":  # the ledger's decision (with the review mark) is committed; die before the request is filed
    async def die(*a, **k):
        os.kill(os.getpid(), signal.SIGKILL)
    tc.ensure_effect_review = die
elif mode == "fail":  # the requests store fails at that moment
    def broken(*a, **k):
        raise OSError("disk full")
    approvals.create = broken
async def go():
    effects.start(chain)
    approvals.RUN_ID.set("run-%d" % os.getpid())
    receipts.LEDGER.set(receipts.run_ledger(approvals.RUN_ID.get()))  # a run records into its durable ledger (F2)
    receipts.TASK.set(task)
    for _ in range(skip):
        effects.next_slot(task, spec.name)
    out = await tc.run(spec, args, runner)
    # the usage log is shared by all processes: this process's own row (by its run id), not just the last line
    mine = [u for u in tc.usage(limit=200) if u.get("run_id") == "run-%d" % os.getpid()]
    print(json.dumps({"out": out, "status": mine[0]["status"]}), flush=True)
asyncio.run(go())
"""


def _child(env, chain, args, world, skip=0, mode="normal", task="t1"):
    return subprocess.Popen([sys.executable, "-c", CHILD, chain, task, str(skip), json.dumps(args), world, mode],
                            cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def _run(env, chain, args, world, skip=0, mode="normal"):
    p = _child(env, chain, args, world, skip, mode)
    out, err = p.communicate(timeout=90)
    if mode == "kill":
        assert p.returncode == -signal.SIGKILL, err.decode()[-2000:]
        return None
    assert p.returncode == 0, err.decode()[-3000:]
    return json.loads(out.decode().strip().splitlines()[-1])


def _world(path):
    try:
        with open(path) as f:
            return [json.loads(x)["args"] for x in f if x.strip()]
    except FileNotFoundError:
        return []


def _first(chain, world):
    async def go():
        effects.start(chain)
        approvals.RUN_ID.set(f"{chain}-{os.getpid()}-{time.time_ns()}")  # the per-run call cap is per process
        receipts.TASK.set("t1")

        async def runner(spec, a):
            with open(world, "a") as f:
                f.write(json.dumps({"pid": os.getpid(), "args": a}) + "\n")
            return f"paid {a['amount']}"
        return await tc.run(PAY, X, runner)
    assert asyncio.run(go()) == "paid 100"


def _rows(chain):
    async def go():
        return await (await effects.backend()).chain(chain)
    rows = asyncio.run(go())
    for r in rows:
        if isinstance(r.get("review"), str):
            r["review"] = json.loads(r["review"])
    return sorted(rows, key=lambda r: str(r["created_at"]))


def _reviews(ledger: str | None = None, status: str = ""):
    return [r for r in approvals.listing(status) if r["kind"] == "effect.review"
            and (ledger is None or r["payload"]["ledger"] == ledger)]


# ------------------------------------------------------------------ the two backends
PG_BIN, REST_BIN = pg_stack.binaries()
HAVE_PG = bool(PG_BIN and REST_BIN)


@pytest.fixture(scope="module")
def pg():
    if not HAVE_PG:
        if os.environ.get("AGOS_REQUIRE_PG_IT") == "1":
            raise RuntimeError("AGOS_REQUIRE_PG_IT=1 but Postgres/PostgREST binaries were not found")
        yield None
        return
    import tempfile
    s = pg_stack.Stack(tempfile.mkdtemp(prefix="pgrec"))
    s.init()
    s.migrate("006_run_effects.sql")
    s.start_rest()
    s.wait_status("run_effects", 200)
    yield s
    s.stop()


@pytest.fixture(params=["sqlite", "postgres"])
def w(request, pg, tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    env = {**os.environ, "AGOS_VAULT_PATH": str(data / "vault.json"), "AGOS_EFFECTS_PATH": str(data / "fx.sqlite3"),
           "AGOS_BYOK_KEK": "k" * 48, "PYTHONPATH": ROOT, "SUPABASE_URL": "", "SUPABASE_SERVICE_KEY": ""}
    env.pop("AGOS_REQUESTS_PATH", None)
    if request.param == "postgres":
        if pg is None:
            pytest.skip("Postgres/PostgREST binaries not available")
        pg.psql("delete from public.run_effects")
        monkeypatch.setattr(store, "URL", pg.url)
        monkeypatch.setattr(store, "KEY", pg.key)
        env.update(SUPABASE_URL=pg.url, SUPABASE_SERVICE_KEY=pg.key)
    else:
        monkeypatch.setattr(store, "URL", "")
        monkeypatch.setattr(store, "KEY", "")
    for k in ("AGOS_VAULT_PATH", "AGOS_EFFECTS_PATH", "AGOS_BYOK_KEK"):
        monkeypatch.setenv(k, env[k])
    monkeypatch.delenv("AGOS_REQUESTS_PATH", raising=False)
    effects.reset()
    effects._MAC.clear()
    effects.STATE["backend"] = None
    yield env, str(tmp_path / "world.jsonl"), request.param
    effects.reset()
    effects._MAC.clear()
    effects.STATE["backend"] = None


def _killed_after_the_mark(env, world, chain):
    """X ran; the resumed conflicting call's process is SIGKILLed after the mark is committed, before the request."""
    _first(chain, world)
    _run(env, chain, Y, world, mode="kill")
    rows = _rows(chain)
    assert len(rows) == 1 and rows[0]["review"]["kind"] == "replay_conflict" and not rows[0]["review"].get("req")
    assert _reviews() == [] and _world(world) == [X]
    return rows[0]["key"][:16]


# ------------------------------------------------------------------ tests
def test_killed_between_the_mark_and_the_request_the_resume_files_exactly_one(w):
    env, world, _ = w
    ledger = _killed_after_the_mark(env, world, "chainK")
    r = _run(env, "chainK", Y, world)  # the resume after the crash: not `first`, still files the request
    assert r["status"] == "replay_conflict" and "أُحيل إلى مراجعة المالك (req_" in r["out"]
    [req] = _reviews(ledger)
    assert req["status"] == "pending" and req["payload"]["material"] == ["amount"] and req["payload"]["known"] is True
    assert req["payload"]["previous_result"] == "paid 100"
    assert _rows("chainK")[0]["review"]["req"] == req["id"]  # recorded on the slot
    # resumed again, and the next slot: held, still one request, nothing reached the world
    assert _run(env, "chainK", Y, world)["status"] == "replay_conflict"
    assert _run(env, "chainK", Z, world, skip=1)["status"] == "held"
    assert len(_reviews(ledger)) == 1 and len(_reviews()) == 1 and _world(world) == [X]
    # the owner approves the review: recorded, nothing executed; the slot stays held
    out = asyncio.run(admin.execute_request(req["id"], "owner"))
    assert out["status"] == "done" and out["result"] == {"reviewed": True, "executed": False}
    assert _run(env, "chainK", Y, world)["status"] == "replay_conflict"
    assert _run(env, "chainK", Z, world, skip=1)["status"] == "held"
    assert len(_reviews(ledger)) == 1 and _world(world) == [X]  # decided, not filed again


def test_killed_then_only_the_next_slot_is_called_the_held_call_files_the_review(w):
    env, world, _ = w
    ledger = _killed_after_the_mark(env, world, "chainH")
    r = _run(env, "chainH", Z, world, skip=1)
    assert r["status"] == "held"
    [req] = _reviews(ledger)
    assert req["payload"]["kind"] == "replay_conflict" and req["payload"]["material"] == ["amount"]
    assert _world(world) == [X]


def test_killed_then_the_startup_sweep_files_it_and_a_resume_does_not_file_another(w):
    env, world, _ = w
    ledger = _killed_after_the_mark(env, world, "chainW")
    assert asyncio.run(tc.reconcile_effect_reviews()) == 1
    [req] = _reviews(ledger)
    assert req["payload"]["material"] == ["amount"] and _rows("chainW")[0]["review"]["req"] == req["id"]
    assert asyncio.run(tc.reconcile_effect_reviews()) == 0  # nothing left unfiled
    assert _run(env, "chainW", Y, world)["status"] == "replay_conflict"
    assert len(_reviews(ledger)) == 1 and _world(world) == [X]


def test_the_requests_store_failing_after_the_mark_is_recovered_by_the_next_call(w):
    env, world, _ = w
    _first("chainF", world)
    r = _run(env, "chainF", Y, world, mode="fail")
    assert r["status"] == "replay_conflict" and "يحتاج مراجعة المالك" in r["out"] and _reviews() == []
    assert _run(env, "chainF", Y, world)["status"] == "replay_conflict"
    assert len(_reviews()) == 1 and _world(world) == [X]


def test_concurrent_recovery_by_resumes_next_slots_and_the_sweep_files_one_request(w):
    env, world, _ = w
    ledger = _killed_after_the_mark(env, world, "chainC")
    ps = [_child(env, "chainC", Y if i % 2 == 0 else {**Z, "amount": 50 + i}, world, skip=i % 2) for i in range(8)]
    swept = asyncio.run(tc.reconcile_effect_reviews())
    for p in ps:
        out, err = p.communicate(timeout=90)
        assert p.returncode == 0, err.decode()[-2000:]
        assert json.loads(out.decode().strip().splitlines()[-1])["status"] in ("replay_conflict", "held")
    assert swept in (0, 1)
    assert len(_reviews(ledger)) == 1 and len(_reviews()) == 1 and _world(world) == [X]
    assert _rows("chainC")[0]["review"]["req"] == _reviews(ledger)[0]["id"]


def _fill_queue():
    for i in range(approvals.MAX_PENDING):
        approvals.create("effect.review", f"filler {i}", {"tool": "mcp:other", "kind": "in_doubt",
                                                           "ledger": f"f{i:015d}"}, run_id=f"fill{i}")
    assert len(approvals.listing("pending")) == approvals.MAX_PENDING


@pytest.mark.parametrize("by", ["resume", "sweep"])
def test_a_full_queue_then_room_files_the_review_later(w, by):
    env, world, _ = w
    _first("chainQ", world)
    _fill_queue()
    r = _run(env, "chainQ", Y, world)
    assert r["status"] == "replay_conflict" and "يحتاج مراجعة المالك" in r["out"]  # not filed: the queue is full
    ledger = _rows("chainQ")[0]["key"][:16]
    assert _reviews(ledger) == [] and not _rows("chainQ")[0]["review"].get("req")
    assert _run(env, "chainQ", Z, world, skip=1)["status"] == "held"  # the mark holds the slot meanwhile
    assert asyncio.run(tc.reconcile_effect_reviews()) == 0  # still full
    approvals.reject(approvals.listing("pending")[-1]["id"], "owner", "room")
    if by == "resume":
        assert _run(env, "chainQ", Y, world)["status"] == "replay_conflict"
    else:
        assert asyncio.run(tc.reconcile_effect_reviews()) == 1
    [req] = _reviews(ledger)
    assert req["status"] == "pending" and req["payload"]["material"] == ["amount"]
    assert _rows("chainQ")[0]["review"]["req"] == req["id"] and _world(world) == [X]
    assert _run(env, "chainQ", Z, world, skip=1)["status"] == "held" and len(_reviews(ledger)) == 1


CREATE = r"""
import json, sys
import app.boot  # the services' start-up (app/ports.py), as in the deployed process
from app import approvals
r = approvals.create("effect.review", "x", {"tool": "mcp:pay.transfer", "kind": "replay_conflict",
                                            "ledger": sys.argv[1]}, run_id="r")
print(json.dumps({"id": r["id"], "dup": bool(r.get("duplicate"))}), flush=True)
"""


def test_filing_is_serialized_across_processes_so_concurrent_filers_make_one_request(tmp_path, monkeypatch):
    """The requests file is load-change-saved under an flock: hold it from here, start four processes filing the
    same slot's review; none finishes while it is held, and after release there is one request (three duplicates)."""
    import fcntl
    data = tmp_path / "v"
    data.mkdir()
    monkeypatch.setenv("AGOS_VAULT_PATH", str(data / "vault.json"))
    monkeypatch.delenv("AGOS_REQUESTS_PATH", raising=False)
    env = {**os.environ, "AGOS_VAULT_PATH": str(data / "vault.json"), "PYTHONPATH": ROOT}
    env.pop("AGOS_REQUESTS_PATH", None)
    fd = os.open(approvals.path() + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        ps = [subprocess.Popen([sys.executable, "-c", CREATE, "abcdef0123456789"], cwd=ROOT, env=env,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(4)]
        time.sleep(2.0)
        assert all(p.poll() is None for p in ps), "a filer did not wait for the requests lock"
        assert not os.path.exists(approvals.path())
    finally:
        os.close(fd)
    outs = []
    for p in ps:
        out, err = p.communicate(timeout=60)
        assert p.returncode == 0, err.decode()[-2000:]
        outs.append(json.loads(out.decode().strip().splitlines()[-1]))
    assert len({o["id"] for o in outs}) == 1 and sorted(o["dup"] for o in outs) == [False, True, True, True]
    assert len(_reviews("abcdef0123456789")) == 1
