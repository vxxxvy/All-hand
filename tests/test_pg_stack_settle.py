"""Regression for the flaky Postgres integration test of PR #492 (CI run 46632316118, attempt 1).

`test_migration_grants_service_role_exactly_four_privileges_whatever_the_defaults[wider]` timed out (ReadTimeout,
10 s) on its first request after re-creating migration 003, although `wait_status` had just seen the table answer.
A table answering does not prove that PostgREST has no schema cache reload still pending, and a reload can be held
back for many seconds (a lock, a loaded runner). These tests hold such a reload back on purpose and prove that:
  - the old readiness signal (the table answers 200) is reached while the reload is still pending, i.e. it was
    not enough;
  - `wait_schema_settled` returns only once that reload has been loaded;
  - when it cannot settle, it fails loudly with the database's locks and activity instead of hanging or passing.
"""
import os
import subprocess
import time

import pytest

from tests import pg_stack

PG_BIN, REST_BIN = pg_stack.binaries()
if not (PG_BIN and REST_BIN):
    if os.environ.get("AGOS_REQUIRE_PG_IT") == "1":
        raise RuntimeError("AGOS_REQUIRE_PG_IT=1 but Postgres/PostgREST binaries were not found")
    pytest.skip("Postgres/PostgREST binaries not available", allow_module_level=True)

HOLD_S = 6


@pytest.fixture(scope="module")
def pg(tmp_path_factory):
    s = pg_stack.Stack(str(tmp_path_factory.mktemp("pgsettle")))
    s.init()
    s.migrate("003_telegram_state.sql")
    # Another public table, with a column default: PostgREST's schema cache query reads defaults with pg_get_expr,
    # which takes an AccessShareLock on the table, so a reload waits behind any lock on such a table (seen in
    # pg_stat_activity: "PostgREST 12.2.3", wait Lock:relation, AccessShareLock not granted). A table without a
    # default does not hold it back. The lock is not on the table the test reads, so that one keeps answering.
    s.psql("create table public.settle_lock (id int primary key, at timestamptz not null default now());"
           "grant select on public.settle_lock to service_role")
    s.start_rest()
    s.wait_status("telegram_state", 200)
    yield s
    s.stop()


def _hold_lock(pg, seconds: float) -> subprocess.Popen:
    """Another session holds an exclusive lock on another public table: PostgREST's schema introspection waits
    behind it, while requests on telegram_state are not blocked by it."""
    holder = subprocess.Popen(
        [pg._pg("psql"), "-h", "127.0.0.1", "-p", str(pg.pg_port), "-U", "agos_admin", "-d", "agos", "-c",
         f"begin; lock table public.settle_lock in access exclusive mode; select pg_sleep({seconds}); commit;"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    end = time.time() + 10
    while time.time() < end:
        if pg.psql("select count(*) from pg_locks where relation = 'public.settle_lock'::regclass "
                   "and mode = 'AccessExclusiveLock' and granted") == "1":
            return holder
        time.sleep(0.05)
    holder.kill()
    raise RuntimeError("the lock holder did not get its lock")


def _pending_reload(pg) -> bool:
    tail = pg.rest_log()
    return tail.rfind(pg.RECEIVED) > tail.rfind(pg.LOADED)


def test_settled_waits_for_a_reload_that_a_lock_holds_back_although_the_table_already_answers(pg):
    holder = _hold_lock(pg, HOLD_S)
    try:
        before = len(pg.rest_log())
        pg.psql("notify pgrst, 'reload schema'")  # what a DDL test does, then it waits for the table
        end = time.time() + 5
        while pg.RECEIVED not in pg.rest_log()[before:] and time.time() < end:
            time.sleep(0.05)
        assert pg.RECEIVED in pg.rest_log()[before:], pg.diagnose()
        # The old signal: the table answers. It does, while the reload is still pending (held by the lock).
        assert pg.get("telegram_state").status_code == 200
        assert _pending_reload(pg), pg.diagnose()
        assert holder.poll() is None

        t0 = time.time()
        pg.wait_schema_settled(timeout=HOLD_S + 30)
        took = time.time() - t0
        # It returned only after the lock was released and the reload was loaded, never during it.
        assert holder.poll() is not None or holder.wait(5) == 0
        assert not _pending_reload(pg)
        assert took >= 1.0, f"settled after {took:.2f}s while the lock was still held for seconds"
    finally:
        holder.kill()
        holder.wait()
    # And then the requests a test makes right after are answered at once.
    t0 = time.time()
    assert pg.get("telegram_state").status_code == 200
    assert time.time() - t0 < 2


def test_settled_fails_loudly_with_the_blocking_lock_when_the_reload_cannot_finish(pg):
    holder = _hold_lock(pg, HOLD_S)
    try:
        with pytest.raises(RuntimeError) as e:
            pg.wait_schema_settled(timeout=1.5)
        msg = str(e.value)
        assert "did not finish in 1.5s" in msg
        assert "locks_waiting:" in msg and "settle_lock" in msg  # who is blocked, on what
        assert "rest.log tail:" in msg
    finally:
        holder.kill()
        holder.wait()
    pg.wait_schema_settled(timeout=HOLD_S + 30)  # recovers once the lock is gone


def test_settled_returns_quickly_when_nothing_is_pending(pg):
    pg.wait_schema_settled()
    t0 = time.time()
    pg.wait_schema_settled()
    assert time.time() - t0 < 10
