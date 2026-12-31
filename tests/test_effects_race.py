"""The race between a call moving a slot to review and a call taking the next slot (PR #499 review).

Before: effects.begin checked "is any slot of (chain, task, tool) under review?", then registered its own slot, then
(on a conflict) marked the review, in separate statements. A conflicting call (A) and a next-slot call (B) could
interleave: B checks (nothing under review yet), A marks the review, B registers slot 2 and acts. Now the decision is
one atomic step per (chain, task, tool): public.run_effects_begin under a transaction advisory lock on Postgres, one
BEGIN IMMEDIATE write transaction on SQLite.

The tests stop A inside its critical section on purpose and start B, a separate OS process, at that moment. B must
wait, then see A's review and be held: the blocked action never reaches the outside world (`world`: a file every
executed action is appended to). A multi-process stress run checks the order on real Postgres: every action that ran
was registered before the review mark, none after.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
import time

import pytest

from app import approvals, effects, receipts, store, tool_contract as tc, tool_registry as reg
from tests import pg_stack

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PAY = reg.ToolSpec("mcp:pay.transfer", "pay", {"type": "object", "properties": {
    "payee": {"type": "string"}, "amount": {"type": "number"}}}, "mcp:ext", "auto", "money", server="ext",
    remote_name="transfer")
X = {"payee": "IBAN-1", "amount": 100}   # done before the stop
Y = {"payee": "IBAN-1", "amount": 900}   # A: the resumed call of slot 1, another amount -> replay_conflict
Z = {"payee": "IBAN-9", "amount": 50}    # B: a call of slot 2 of the same tool and task -> must be held

CHILD = r"""
import asyncio, json, os, sys
import app.boot  # the services' start-up (app/ports.py), as in the deployed process
from app import approvals, effects, receipts, tool_contract as tc, tool_registry as reg
chain, task, skip, args, world = sys.argv[1], sys.argv[2], int(sys.argv[3]), json.loads(sys.argv[4]), sys.argv[5]
spec = reg.ToolSpec("mcp:pay.transfer", "pay", {"type": "object", "properties": {
    "payee": {"type": "string"}, "amount": {"type": "number"}}}, "mcp:ext", "auto", "money", server="ext",
    remote_name="transfer")
async def runner(spec, a):
    with open(world, "a") as f:
        f.write(json.dumps({"pid": os.getpid(), "args": a}) + "\n")
    return "paid %s" % a["amount"]
async def go():
    effects.start(chain)
    approvals.RUN_ID.set("run-%d" % os.getpid())
    receipts.LEDGER.set(receipts.run_ledger(approvals.RUN_ID.get()))  # a run records into its durable ledger (F2)
    receipts.TASK.set(task)
    for _ in range(skip):  # this launch's earlier calls of the tool: its call is slot skip+1
        effects.next_slot(task, spec.name)
    out = await tc.run(spec, args, runner)
    # the usage log is shared by all processes: this process's own row (by its run id), not just the last line
    mine = [u for u in tc.usage(limit=200) if u.get("run_id") == "run-%d" % os.getpid()]
    print(json.dumps({"out": out, "status": mine[0]["status"]}), flush=True)
asyncio.run(go())
"""


def _child(env, chain, args, world, skip=0, task="t1"):
    return subprocess.Popen([sys.executable, "-c", CHILD, chain, task, str(skip), json.dumps(args), world],
                            cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def _result(p, timeout=60):
    out, err = p.communicate(timeout=timeout)
    assert p.returncode == 0, err.decode()[-3000:]
    return json.loads(out.decode().strip().splitlines()[-1])


def _world(path):
    try:
        with open(path) as f:
            return [json.loads(x) for x in f if x.strip()]
    except FileNotFoundError:
        return []


def _wait(cond, timeout=20.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


def _launch(chain, run_id, args, runner, task="t1"):
    async def go():
        effects.start(chain)
        approvals.RUN_ID.set(f"{run_id}-{chain}")  # the per-run call cap is per process: unique across tests
        receipts.TASK.set(task)
        return await tc.run(PAY, args, runner)
    return asyncio.run(go())


def _runner(path):
    async def run(spec, a):
        with open(path, "a") as f:
            f.write(json.dumps({"pid": os.getpid(), "args": a}) + "\n")
        return f"paid {a['amount']}"
    return run


# ------------------------------------------------------------------ SQLite (no database configured)
@pytest.fixture
def sqlite_world(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("AGOS_VAULT_PATH", str(data / "vault.json"))
    monkeypatch.setenv("AGOS_EFFECTS_PATH", str(data / "run_effects.sqlite3"))
    monkeypatch.delenv("AGOS_REQUESTS_PATH", raising=False)
    # one key for every process: the effects input-MAC and the receipts (keyed since review 581-H2) are signed with it
    monkeypatch.setenv("AGOS_BYOK_KEK", "e" * 48)
    monkeypatch.setattr(store, "URL", "")
    monkeypatch.setattr(store, "KEY", "")
    effects.reset()
    effects._MAC.clear()
    env = {**os.environ, "AGOS_VAULT_PATH": str(data / "vault.json"), "AGOS_EFFECTS_PATH": str(data / "run_effects.sqlite3"),
           "SUPABASE_URL": "", "SUPABASE_SERVICE_KEY": "", "PYTHONPATH": ROOT}
    yield env, str(tmp_path / "world.jsonl")
    effects.BEGIN_HOOK = None
    effects._MAC.clear()


def test_sqlite_a_next_slot_call_started_while_a_conflict_is_being_marked_waits_and_is_held(sqlite_world):
    env, world = sqlite_world
    assert _launch("chainS", "run1", X, _runner(world)) == "paid 100"
    entered, release, seen = threading.Event(), threading.Event(), []

    def hook(decision):  # A is inside its critical section: decided, review mark written, not committed
        seen.append(decision["state"])
        entered.set()
        assert release.wait(30)
    effects.BEGIN_HOOK = hook
    a_out = []
    a = threading.Thread(target=lambda: a_out.append(_launch("chainS", "run2", Y, _runner(world))))
    a.start()
    assert entered.wait(20) and seen == ["conflict"]
    b = _child(env, "chainS", Z, world, skip=1)  # another OS process, slot 2, at this exact moment
    time.sleep(1.5)
    assert b.poll() is None, "B did not wait for A's transaction"
    assert len(_world(world)) == 1  # only X so far
    release.set()
    a.join(30)
    effects.BEGIN_HOOK = None
    r = _result(b)
    assert r["status"] == "held" and "ينتظر مراجعة المالك" in r["out"]
    assert a_out[0].startswith(tc.ERROR_MARK) and "بمدخلات مختلفة" in a_out[0]
    assert sorted(u["status"] for u in tc.usage(limit=3)) == ["held", "ok", "replay_conflict"]
    assert [w["args"] for w in _world(world)] == [X]  # neither Y nor Z reached the outside world


def test_sqlite_concurrent_processes_conflict_and_next_slot_never_act_after_the_mark(sqlite_world):
    env, world = sqlite_world
    _launch("chainT", "run1", X, _runner(world))
    ps = [_child(env, "chainT", Y if i % 2 == 0 else {**Z, "amount": 50 + i}, world, skip=0 if i % 2 == 0 else 1)
          for i in range(8)]
    res = [_result(p) for p in ps]
    _check_order_sqlite(env["AGOS_EFFECTS_PATH"], "chainT", world, res)


def _check_order_sqlite(path, chain, world, res):
    import sqlite3
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    rows = [dict(r) for r in c.execute("select * from run_effects where chain = ?", (chain,))]
    c.close()
    _check_order(rows, world, res)


def _check_order(rows, world, res):
    """Every action that ran was registered before the review mark; after the mark, nothing of the tool runs."""
    marks = [json.loads(r["review"]) if isinstance(r["review"], str) else r["review"] for r in rows if r["review"]]
    assert len(marks) == 1, marks  # slot 1, by the first conflicting call
    at = str(marks[0]["at"])
    ran = [r for r in rows if r["key"] != _slot1(rows)["key"]]  # slot 2 (one key, whatever the process)
    for r in ran:
        assert str(r["created_at"]) < at, (r["created_at"], at)
    acted = _world(world)
    assert len(acted) == 1 + len(ran)  # X, plus one per slot-2 action registered before the mark
    assert all(w["args"] != Y for w in acted)
    statuses = sorted(x["status"] for x in res)
    # in_doubt: two live processes took the same slot-2 key at once; the second sees it "started" by another holder
    # and refers it to the owner instead of acting (the mark is then on slot 2, and slot 1's conflict is held)
    assert statuses.count("ok") == len(ran) and set(statuses) <= {"ok", "replay_conflict", "held", "in_doubt"}


def _slot1(rows):
    return min(rows, key=lambda r: str(r["created_at"]))


# ------------------------------------------------------------------ real Postgres + PostgREST, separate processes
PG_BIN, REST_BIN = pg_stack.binaries()
needs_pg = pytest.mark.skipif(not (PG_BIN and REST_BIN) and os.environ.get("AGOS_REQUIRE_PG_IT") != "1",
                              reason="Postgres/PostgREST binaries not available")


@pytest.fixture(scope="module")
def pg(tmp_path_factory):
    if not (PG_BIN and REST_BIN):
        raise RuntimeError("AGOS_REQUIRE_PG_IT=1 but Postgres/PostgREST binaries were not found")
    s = pg_stack.Stack(str(tmp_path_factory.mktemp("pgrace")))
    s.init()
    s.migrate("006_run_effects.sql")
    s.start_rest()
    s.wait_status("run_effects", 200)
    yield s
    s.stop()


@pytest.fixture
def pg_world(pg, tmp_path, monkeypatch):
    monkeypatch.setattr(store, "URL", pg.url)
    monkeypatch.setattr(store, "KEY", pg.key)
    monkeypatch.setenv("AGOS_VAULT_PATH", str(tmp_path / "vault.json"))
    monkeypatch.setenv("AGOS_EFFECTS_PATH", str(tmp_path / "fx.sqlite3"))
    monkeypatch.setenv("AGOS_BYOK_KEK", "k" * 48)  # every process derives the same ledger hmac key
    monkeypatch.delenv("AGOS_REQUESTS_PATH", raising=False)
    pg.psql("delete from public.run_effects")
    effects.reset()
    effects._MAC.clear()
    env = {**os.environ, "AGOS_VAULT_PATH": str(tmp_path / "vault.json"), "AGOS_EFFECTS_PATH": str(tmp_path / "fx.sqlite3"),
           "AGOS_BYOK_KEK": "k" * 48, "SUPABASE_URL": pg.url, "SUPABASE_SERVICE_KEY": pg.key, "PYTHONPATH": ROOT}
    yield pg, env, str(tmp_path / "world.jsonl")
    effects.reset()
    effects._MAC.clear()


def _holder(pg, sql_first: str) -> subprocess.Popen:
    p = subprocess.Popen([pg._pg("psql"), "-h", "127.0.0.1", "-p", str(pg.pg_port), "-U", "agos_admin", "-d", "agos",
                          "-v", "ON_ERROR_STOP=1", "-q"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True)
    p.stdin.write(sql_first + "\n")
    p.stdin.flush()
    return p


def _advisory(pg, granted: bool) -> int:
    return int(pg.psql(f"select count(*) from pg_locks where locktype = 'advisory' and granted = {str(granted).lower()}"))


LOCK = "select pg_advisory_xact_lock(public.run_effects_lock_key('{c}', 't1', 'mcp:pay.transfer'));"


@needs_pg
def test_postgres_a_next_slot_process_during_the_transition_to_review_waits_and_is_held(pg_world):
    """A is a transaction holding the (chain, task, tool) lock and moving slot 1 to review — stopped right there.
    B, a separate process, calls slot 2 meanwhile: it must wait for A, then be held; nothing reaches the world."""
    pg, env, world = pg_world
    assert _launch("chainP", "run1", X, _runner(world)) == "paid 100"
    a = _holder(pg, "begin; " + LOCK.format(c="chainP"))
    assert _wait(lambda: _advisory(pg, True) == 1)
    b = _child(env, "chainP", Z, world, skip=1)
    assert _wait(lambda: _advisory(pg, False) == 1), "B did not queue behind A's lock"
    time.sleep(0.5)
    assert b.poll() is None and len(_world(world)) == 1
    out, err = a.communicate("update public.run_effects set review = jsonb_build_object('kind', 'replay_conflict', "
                             "'at', clock_timestamp()) where chain = 'chainP'; commit;\n", timeout=30)
    assert a.returncode == 0, err
    r = _result(b)
    assert r["status"] == "held" and [w["args"] for w in _world(world)] == [X]


@needs_pg
def test_postgres_real_conflict_process_then_next_slot_process_queued_behind_it(pg_world):
    """Both real processes: A (the conflicting resume of slot 1) queues first behind a held lock, B (slot 2) second;
    Postgres grants the lock in queue order, so A decides first and B must be held."""
    pg, env, world = pg_world
    _launch("chainQ", "run1", X, _runner(world))
    gate = _holder(pg, "begin; " + LOCK.format(c="chainQ"))
    assert _wait(lambda: _advisory(pg, True) == 1)
    a = _child(env, "chainQ", Y, world)
    assert _wait(lambda: _advisory(pg, False) == 1)
    b = _child(env, "chainQ", Z, world, skip=1)
    assert _wait(lambda: _advisory(pg, False) == 2)
    gate.communicate("commit;\n", timeout=30)
    ra, rb = _result(a), _result(b)
    assert ra["status"] == "replay_conflict" and rb["status"] == "held"
    assert [w["args"] for w in _world(world)] == [X]
    reviews = [r for r in approvals.listing("pending") if r["kind"] == "effect.review"]
    assert len(reviews) == 1 and reviews[0]["payload"]["material"] == ["amount"]


@needs_pg
def test_postgres_stress_processes_never_act_after_the_review_mark(pg_world):
    pg, env, world = pg_world
    _launch("chainR", "run1", X, _runner(world))
    ps = [_child(env, "chainR", Y if i % 2 == 0 else {**Z, "amount": 50 + i}, world, skip=0 if i % 2 == 0 else 1)
          for i in range(10)]
    res = [_result(p) for p in ps]
    rows = json.loads(pg.psql("select coalesce(json_agg(t), '[]') from public.run_effects t where chain = 'chainR'"))
    _check_order(rows, world, res)
    # slot-2 calls share one key: at most one of them acts, whatever the timing
    assert sum(1 for x in res if x["status"] == "ok") <= 1


@needs_pg
def test_postgres_the_begin_function_is_service_role_only(pg_world):
    pg, _, _ = pg_world
    for role in ("anon", "authenticated", "public"):
        if role != "public" and pg.psql(f"select count(*) from pg_roles where rolname = '{role}'") == "0":
            continue
        q = "select has_function_privilege('{r}', 'public.run_effects_begin(jsonb)', 'execute')"
        assert pg.psql(q.format(r=role if role != "public" else "agos_admin")) in ("t", "f")
    assert pg.psql("select has_function_privilege('service_role', 'public.run_effects_begin(jsonb)', 'execute')") == "t"
    assert pg.psql("select has_function_privilege('anon', 'public.run_effects_begin(jsonb)', 'execute')") == "f"
    assert pg.psql("select count(*) from information_schema.routine_privileges where routine_name = "
                   "'run_effects_begin' and grantee = 'PUBLIC'") == "0"
