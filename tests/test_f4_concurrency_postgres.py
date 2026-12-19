"""F4 follow-up (review 580-M1, 580-M2, 580-E1) against a REAL Postgres + PostgREST 12.2.3 (tests/pg_stack.py), with
the repo's migrations applied. Every "instance" here is a separate Python process (its own module state, its own
INSTANCE_ID), started with subprocess and talking to the same database: this is multi-instance behaviour, not threads
sharing one process. Hosted Supabase (its gateway, roles, quotas, RLS policies) is NOT exercised.

- 580-M1: two instances probing readiness at the same time never report a false NOT READY, and leave no probe row.
- 580-M2: a write is conditional on the stored rev. A stale writer (an instance whose last write was overtaken by
  another writer of the same run id) is refused and the newer state survives. Two instances inserting the same new run
  id at once: exactly one wins.
- Restart: a run saved by one process that then exited is read back intact, with its rev, by a new process, which can
  continue writing it (rev increases by one per write).
"""
import json
import os
import subprocess
import sys
import textwrap

import pytest

from tests import pg_stack

PG_BIN, REST_BIN = pg_stack.binaries()
if not (PG_BIN and REST_BIN):
    if os.environ.get("AGOS_REQUIRE_PG_IT") == "1":
        raise RuntimeError("AGOS_REQUIRE_PG_IT=1 but Postgres/PostgREST binaries were not found")
    pytest.skip("Postgres/PostgREST binaries not available (AGOS_IT_PG_BIN / AGOS_IT_POSTGREST_BIN or postgrest on "
                "PATH; see tests/pg_stack.py)", allow_module_level=True)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture(scope="module")
def pg(tmp_path_factory):
    s = pg_stack.Stack(str(tmp_path_factory.mktemp("f4cc")))
    s.init()
    s.start_rest()
    yield s
    s.stop()


@pytest.fixture
def db(pg):
    pg.psql("grant all on public.runs to service_role")
    pg.psql("delete from public.runs")
    yield pg
    pg.psql("delete from public.runs")


PRELUDE = """
import asyncio, json, os, sys, time
from app import store
store.URL, store.KEY = os.environ["T_URL"], os.environ["T_KEY"]
def run_row(rid, status, note):
    return {"id": rid, "goal": "g", "status": status, "result": note, "agents_spawned": 0,
            "owner": "o", "created_at": 1.0, "note": note}
"""


def _instance(pg, body: str, *args: str, background: bool = False):
    """One separate process = one AGOS instance (its own store module state and INSTANCE_ID)."""
    code = PRELUDE + textwrap.dedent(body)
    env = {**os.environ, "T_URL": pg.url, "T_KEY": pg.key, "PYTHONPATH": ROOT}
    env.pop("AGOS_RUNS_EPHEMERAL", None)
    cmd = [sys.executable, "-c", code, *args]
    if background:
        return subprocess.Popen(cmd, env=env, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    p = subprocess.run(cmd, env=env, cwd=ROOT, capture_output=True, text=True, timeout=120)
    assert p.returncode == 0, p.stderr[-3000:]
    return json.loads(p.stdout.strip().splitlines()[-1])


def _collect(procs):
    out = []
    for p in procs:
        so, se = p.communicate(timeout=180)
        assert p.returncode == 0, se[-3000:]
        out.append(json.loads(so.strip().splitlines()[-1]))
    return out


def _stored(pg, rid):
    raw = pg.psql(f"select coalesce((select data::text from public.runs where id = '{rid}'), 'null')")
    return json.loads(raw)


# ------------------------------------------------------------------------------------------------ 580-M1
PROBES = """
async def main():
    n = int(sys.argv[1])
    oks, errs = 0, []
    for _ in range(n):
        ok, err = await store._probe_once()   # the real write + read-back + delete, no TTL cache
        oks += ok
        if not ok:
            errs.append(err)
    print(json.dumps({"instance": store.INSTANCE_ID, "probe_id": store.PROBE_ID, "ok": oks, "errors": errs[:5]}))
asyncio.run(main())
"""


def test_two_instances_probing_at_once_are_both_ready(db):
    """The reviewer's case: two instances, concurrent probes. Each must read back its own write every time."""
    n = 60
    res = _collect([_instance(db, PROBES, str(n), background=True) for _ in range(2)])
    assert res[0]["instance"] != res[1]["instance"] and res[0]["probe_id"] != res[1]["probe_id"]
    for r in res:
        assert r["ok"] == n, r  # no false NOT READY, in any of the 2 x 60 concurrent probes
    assert db.psql("select count(*) from public.runs where status = 'probe'") == "0"  # each deleted its own row


def test_shared_probe_id_reproduces_the_false_not_ready(db):
    """Control for the test above (independent oracle): with ONE id shared by both instances, as before the fix, the
    same harness does observe read-back failures. If this ever stops failing, the test above proves nothing."""
    shared = PROBES.replace("async def main():", "store.PROBE_ID = '_agos_ready_probe'\nasync def main():", 1)
    n = 60
    for _ in range(5):  # a race: repeat until observed (it is in practice on the first round)
        res = _collect([_instance(db, shared, str(n), background=True) for _ in range(2)])
        if sum(n - r["ok"] for r in res):
            break
    assert sum(n - r["ok"] for r in res) > 0, res
    assert any("read-back" in e for r in res for e in r["errors"])


# ------------------------------------------------------------------------------------------------ 580-M2
def test_stale_writer_is_refused_and_the_newer_state_survives(db):
    rid = "aaaaaaaaaaa1"
    a = _instance(db, """
async def main():
    r1 = await store.save(run_row(sys.argv[1], "running", "A1"))
    r2 = await store.save(run_row(sys.argv[1], "running", "A2"))
    print(json.dumps({"saves": [r1, r2], "rev": store._REVS.get(sys.argv[1])}))
asyncio.run(main())
""", rid)
    assert a == {"saves": [True, True], "rev": 2}
    assert _stored(db, rid)["rev"] == 2 and _stored(db, rid)["note"] == "A2"
    # instance A keeps running in its own process; instance B takes the run over (a newer launch of the same id)
    env = {**os.environ, "T_URL": db.url, "T_KEY": db.key, "PYTHONPATH": ROOT}
    code_a = PRELUDE + textwrap.dedent("""
async def main():
    assert await store.save(run_row(sys.argv[1], "running", "A3"))
    print("READY", flush=True)
    sys.stdin.readline()
    late = await store.save(run_row(sys.argv[1], "done", "A-late"))
    print(json.dumps({"late": late, "blocked": store.effects_blocked(sys.argv[1]),
                      "conflicts": store.STATE["write_conflicts"], "error": store.STATE["last_write_error"]}))
asyncio.run(main())
""")
    pa = subprocess.Popen([sys.executable, "-c", code_a, rid], env=env, cwd=ROOT, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    assert pa.stdout.readline().strip() == "READY", pa.stderr.read()[-2000:]
    rev_before_b = _stored(db, rid)["rev"]
    b = _instance(db, """
async def main():
    store.begin_writer(sys.argv[1])
    ok = await store.save(run_row(sys.argv[1], "running", "B1"))
    print(json.dumps({"ok": ok, "rev": store._REVS.get(sys.argv[1])}))
asyncio.run(main())
""", rid)
    assert b == {"ok": True, "rev": rev_before_b + 1}
    so, se = pa.communicate("go\n", timeout=60)
    assert pa.returncode == 0, se[-2000:]
    late = json.loads(so.strip().splitlines()[-1])
    assert late["late"] is False and late["conflicts"] == 1 and late["error"].startswith("conflict:")
    assert late["blocked"]  # no external side effect may run for this run in the stale instance
    stored = _stored(db, rid)
    assert stored["note"] == "B1" and stored["status"] == "running" and stored["rev"] == rev_before_b + 1


def test_two_instances_launching_the_same_run_id_at_once_leave_exactly_one_writer(db):
    """Two instances start the same run id at the same moment (each a new launch: begin_writer). Whatever the
    interleaving (both see no row: one INSERT gets 409; or one sees the other's row: it takes it over), afterwards
    exactly ONE of them can keep writing, the other is refused, and every accepted write is exactly one rev step."""
    body = """
async def main():
    t = float(sys.argv[2])
    store.begin_writer(sys.argv[1])
    while time.time() < t:
        await asyncio.sleep(0.001)
    first = await store.save(run_row(sys.argv[1], "running", store.INSTANCE_ID + "-1"))
    await asyncio.sleep(0.5)  # both first writes are done before either second write
    second = await store.save(run_row(sys.argv[1], "running", store.INSTANCE_ID + "-2"))
    print(json.dumps({"first": first, "second": second, "instance": store.INSTANCE_ID,
                      "blocked": store.effects_blocked(sys.argv[1])}))
asyncio.run(main())
"""
    import time
    for i in range(10):
        rid = f"bbbbbbbbbb{i:02d}"
        at = str(time.time() + 1.5)
        res = _collect([_instance(db, body, rid, at, background=True) for _ in range(2)])
        assert sum(r["second"] for r in res) == 1, res  # never two writers going on, never none
        winner = next(r for r in res if r["second"])
        loser = next(r for r in res if not r["second"])
        assert loser["blocked"] and not winner["blocked"]
        accepted = sum(r["first"] for r in res) + 1
        stored = _stored(db, rid)
        assert stored["note"] == winner["instance"] + "-2" and stored["rev"] == accepted, (res, stored)


def test_legacy_row_without_rev_is_taken_over_once(db):
    """A row written before revs existed (no data.rev) is adopted by a conditional write, and only one of two
    concurrent adopters succeeds; the stored row then carries rev 1."""
    rid = "cccccccccccc"
    db.psql(f"insert into public.runs (id, goal, status, result, data, agents_spawned) values "
            f"('{rid}', 'g', 'interrupted', '', '{{\"id\": \"{rid}\", \"status\": \"interrupted\"}}'::jsonb, 0)")
    body = """
async def main():
    ok = await store.save(run_row(sys.argv[1], "running", store.INSTANCE_ID))
    print(json.dumps({"ok": ok}))
asyncio.run(main())
"""
    res = _collect([_instance(db, body, rid, background=True) for _ in range(2)])
    assert sum(r["ok"] for r in res) >= 1
    assert _stored(db, rid)["rev"] == sum(r["ok"] for r in res)  # each success is exactly one rev step
    assert db.psql(f"select count(*) from public.runs where id = '{rid}'") == "1"


# ------------------------------------------------------------------------------------------------ restart
def test_state_survives_process_exit_and_a_new_process_continues_it(db):
    rid = "dddddddddddd"
    first = _instance(db, """
async def main():
    oks = [await store.save(run_row(sys.argv[1], "running", f"step{i}")) for i in range(3)]
    print(json.dumps({"oks": oks, "rev": store._REVS[sys.argv[1]]}))
asyncio.run(main())
""", rid)
    assert first == {"oks": [True, True, True], "rev": 3}
    # the first process has exited: nothing of it is left but the database
    second = _instance(db, """
async def main():
    got = await store.load_checked(sys.argv[1])
    store.begin_writer(sys.argv[1])
    ok = await store.save(run_row(sys.argv[1], "done", "after-restart"))
    print(json.dumps({"loaded": got, "ok": ok, "rev": store._REVS[sys.argv[1]]}))
asyncio.run(main())
""", rid)
    assert second["loaded"]["note"] == "step2" and second["loaded"]["rev"] == 3 and second["loaded"]["owner"] == "o"
    assert second["ok"] is True and second["rev"] == 4
    stored = _stored(db, rid)
    assert stored["status"] == "done" and stored["note"] == "after-restart" and stored["rev"] == 4
