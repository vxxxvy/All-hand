"""F4 readiness probe and run durability against a REAL Postgres + PostgREST 12.2.3 (tests/pg_stack.py), with the
repo's own migrations (001 + 002) applied. Not a mock: the upsert, the read-back, the grants and the filters are
PostgREST's and Postgres' own behaviour.

What this proves (and what it does not): PostgREST is the REST layer Supabase serves under /rest/v1, so app/store.py
runs unchanged here. Hosted Supabase itself (its gateway, its role setup, its quotas) is NOT exercised.

- /ready is 200 only after a real write that reads back; a store that still answers reads but refuses writes
  (grants revoked) is 503, and a new run is refused there (fail closed), nothing is stored.
- The probe row holds exactly the documented keys and values: no owner, user content, key, URL or host.
- Cleanup: every probe writes, reads back and deletes this instance's one id (one row per instance). After N probes no probe row is left; if the
  delete is refused, exactly one row is left (overwritten in place, never accumulating) and readiness is unaffected.
- PROBE_TTL: within the TTL no write reaches the database (counted by a trigger on public.runs, test database only).
- The probe row never appears in an owner's history, in the auto-resumer's list, or through the run API / export.
"""
import asyncio
import json
import os
import re
import time

import pytest
from fastapi.testclient import TestClient

from app import main, store
from tests import pg_stack
from tests.test_f4_durability import A, OWNER, FakeLLM, _launch, _why

PG_BIN, REST_BIN = pg_stack.binaries()
if not (PG_BIN and REST_BIN):
    if os.environ.get("AGOS_REQUIRE_PG_IT") == "1":
        raise RuntimeError("AGOS_REQUIRE_PG_IT=1 but Postgres/PostgREST binaries were not found")
    pytest.skip("Postgres/PostgREST binaries not available (AGOS_IT_PG_BIN / AGOS_IT_POSTGREST_BIN or postgrest on "
                "PATH; see tests/pg_stack.py and scripts/f4_probe_pg_check.sh)", allow_module_level=True)

PROBE_COLS = ["id", "goal", "status", "result", "data", "agents_spawned", "created_at"]  # migrations/001 runs


@pytest.fixture(scope="module")
def pg(tmp_path_factory):
    s = pg_stack.Stack(str(tmp_path_factory.mktemp("f4pg")))
    s.init()  # 001_baseline + 002 + service_role / anon roles, as on Supabase-style setups
    # test database only: a trigger logs every write of the probe row (op + the row as written), so the tests can
    # count writes and see the exact content even though the probe deletes its row
    s.psql("create table public.f4_probe_log (n bigserial primary key, op text not null, row jsonb);"
           "create function public.f4_probe_log_fn() returns trigger language plpgsql security definer as $$ begin "
           f"if coalesce(new.id, old.id) = '{store.PROBE_ID}' then "
           "insert into public.f4_probe_log (op, row) values (tg_op, to_jsonb(coalesce(new, old))); end if; "
           "return null; end $$;"
           "create trigger f4_probe_log after insert or update or delete on public.runs "
           "for each row execute function public.f4_probe_log_fn();")
    s.start_rest()
    yield s
    s.stop()


@pytest.fixture
def use_pg(pg, monkeypatch):
    """The run store on the real database; durable mode (no ephemeral flag); empty runs table and write log."""
    monkeypatch.delenv(store.EPHEMERAL_ENV, raising=False)
    monkeypatch.setattr(store, "URL", pg.url)
    monkeypatch.setattr(store, "KEY", pg.key)
    pg.psql("grant all on public.runs to service_role")
    pg.psql("delete from public.runs; truncate public.f4_probe_log")
    main.RUNS.clear()
    main.TASKS.clear()
    yield pg
    pg.psql("grant all on public.runs to service_role")
    main.RUNS.clear()
    main.TASKS.clear()


def _probe_rows(pg) -> list[dict]:
    return json.loads(pg.psql(f"select coalesce(json_agg(to_jsonb(r)), '[]') from public.runs r "
                              f"where id = '{store.PROBE_ID}'"))


def _log(pg) -> list[tuple[str, dict]]:
    out = json.loads(pg.psql("select coalesce(json_agg(json_build_array(op, row) order by n), '[]') "
                             "from public.f4_probe_log"))
    return [(op, row) for op, row in out]


def _writes(pg) -> list[dict]:
    """Every probe row written (insert or overwrite), in order."""
    return [row for op, row in _log(pg) if op in ("INSERT", "UPDATE")]


def _insert_probe_row(pg, nonce: str = "0" * 32, at: float = 1.0) -> None:
    old = store.probe_row(nonce, at=at)
    pg.psql(f"insert into public.runs (id, goal, status, result, data, agents_spawned) values ("
            f"'{old['id']}', '{old['goal']}', '{old['status']}', '', '{json.dumps(old['data'])}'::jsonb, 0)")


# ---------------------------------------------------------------------------------------- /ready on a real store
def test_ready_200_only_after_a_real_write_read_back(use_pg):
    assert _probe_rows(use_pg) == []
    with TestClient(main.app) as c:
        r = c.get("/ready")
    assert r.status_code == 200 and r.json() == {"status": "ready"}
    assert [op for op, _ in _log(use_pg)] == ["INSERT", "DELETE"]  # a real write, read back, then removed
    assert _probe_rows(use_pg) == []  # nothing left behind
    d = asyncio.run(store.readiness())
    assert d["ready"] and d["probe_ok"] is True and d["probe_error"] == "" and d["backend"] == "supabase"


def test_reads_work_but_writes_are_refused_ready_is_503_and_runs_are_refused(use_pg, monkeypatch):
    """The owner's case on a real database: the service key can still SELECT, but INSERT/UPDATE were revoked."""
    use_pg.psql("revoke insert, update on public.runs from service_role")
    assert asyncio.run(store.ping()) is True  # the read side really answers
    with TestClient(main.app) as c:
        r = c.get("/ready")
    assert r.status_code == 503 and r.json() == {"status": "not_ready"}
    d = asyncio.run(store.readiness())
    assert not d["ready"] and d["probe_ok"] is False
    assert re.fullmatch(r"write http_40[13]", d["probe_error"]), d["probe_error"]  # PostgREST: permission denied
    assert d["reasons"] == [f"run store write probe failed ({d['probe_error']})"]

    started = []
    monkeypatch.setattr(main.Orchestrator, "execute", lambda self: started.append(1))

    async def go():
        run = await _launch()
        t = main.TASKS.get(run.id)
        if t:
            await t
        return run
    run = asyncio.run(go())
    assert not started and run.status == "failed" and run.error == "durable_store_unavailable"
    assert "nothing was executed" in _why(run)
    assert use_pg.psql("select count(*) from public.runs") == "0"  # nothing stored, no probe row either

    use_pg.psql("grant insert, update on public.runs to service_role")  # writes come back
    # review 580-L1: the refused run's FAIL_LIMIT failed saves keep /ready at 503 for SAVE_FAIL_WINDOW although the
    # probe succeeds now; after the window (a drained instance gets no runs) the probe alone decides: ready again
    d = asyncio.run(store.readiness())
    assert not d["ready"] and d["probe_ok"] is True and any("run saves failed" in x for x in d["reasons"])
    monkeypatch.setattr(store, "SAVE_FAIL_WINDOW", 0.0)
    assert asyncio.run(store.readiness())["ready"] and _probe_rows(use_pg) == []


def test_database_down_is_not_ready_and_recovers(use_pg):
    use_pg.stop_pg()
    try:
        d = asyncio.run(store.readiness())
        assert not d["ready"] and d["probe_ok"] is False
    finally:
        use_pg.start_pg()
    end = time.time() + 30
    while time.time() < end and not asyncio.run(store.readiness())["ready"]:
        time.sleep(0.5)  # PostgREST reconnects on its own
    assert asyncio.run(store.readiness())["ready"]


# ---------------------------------------------------------------------------------------- the probe row's content
def test_probe_row_holds_exactly_the_documented_non_sensitive_fields(use_pg):
    assert asyncio.run(store.probe_write()) is True
    rows = _writes(use_pg)  # the row exactly as Postgres stored it (trigger), before the probe deleted it
    assert len(rows) == 1
    row = rows[0]
    assert sorted(row) == sorted(PROBE_COLS)  # every column of public.runs, nothing else exists
    assert re.fullmatch(r"_agos_ready_probe_[0-9a-f]{16}", row["id"]) and row["id"] == store.PROBE_ID  # per instance
    assert row["goal"] == "readiness probe" and row["status"] == "probe"
    assert row["result"] == "" and row["agents_spawned"] == 0 and row["created_at"]
    data = row["data"]
    assert sorted(data) == sorted(store.PROBE_DATA_KEYS) == ["at", "id", "nonce", "status"]
    assert data["id"] == store.PROBE_ID and data["status"] == store.PROBE_STATUS
    assert re.fullmatch(r"[0-9a-f]{32}", data["nonce"]) and abs(data["at"] - time.time()) < 60
    dump = json.dumps(row)
    for secret in (use_pg.key, use_pg.jwt_secret, use_pg.url, "127.0.0.1", str(use_pg.proxy_port), "owner"):
        assert secret not in dump  # no key, JWT secret, URL, host, port or owner


# ---------------------------------------------------------------------------------------- cleanup: one row, ever
def test_n_probes_leave_no_probe_row(use_pg):
    use_pg.psql("insert into public.runs (id, goal, status, data) values ('dddddddddddd', 'g', 'done', '{}')")
    for _ in range(25):
        assert asyncio.run(store.probe_write()) is True  # PROBE_TTL = 0 in tests: every call writes
    nonces = {r["data"]["nonce"] for r in _writes(use_pg)}
    assert len(nonces) == 25  # each probe really wrote (a new nonce each time)
    assert use_pg.psql("select count(*) from public.runs where status = 'probe'") == "0"
    assert use_pg.psql("select id from public.runs") == "dddddddddddd"  # real runs untouched
    assert store.STATE["probe_cleanup_error"] == ""


def test_refused_delete_leaves_exactly_one_row_overwritten_in_place(use_pg):
    """Worst case for cleanup (the key may write but not delete): this instance's one row, overwritten, never accumulating."""
    use_pg.psql("revoke delete on public.runs from service_role")
    for _ in range(25):
        assert asyncio.run(store.readiness())["ready"]  # cleanup is not evidence: still ready
    assert re.fullmatch(r"delete http_40[13]", store.STATE["probe_cleanup_error"])
    assert use_pg.psql(f"select count(*) from public.runs where id = '{store.PROBE_ID}'") == "1"
    assert use_pg.psql("select count(*) from public.runs where status = 'probe'") == "1"
    assert [op for op, _ in _log(use_pg)] == ["INSERT"] + ["UPDATE"] * 24  # overwritten in place
    use_pg.psql("grant delete on public.runs to service_role")
    assert asyncio.run(store.probe_write()) is True and _probe_rows(use_pg) == []  # next probe cleans it up


def test_a_stale_probe_row_from_a_restore_is_overwritten_then_removed(use_pg):
    """A backup taken while a probe row existed restores it as it was; the next probe overwrites and removes it."""
    _insert_probe_row(use_pg)
    assert asyncio.run(store.probe_write()) is True
    assert _probe_rows(use_pg) == []
    assert [op for op, _ in _log(use_pg)] == ["INSERT", "UPDATE", "DELETE"]  # stale insert, overwrite, delete


def test_probe_rows_left_by_gone_instances_are_removed_and_nothing_else(use_pg):
    """Review 580-L2: one probe row per instance id, so crashed or replaced instances leave rows behind. A successful
    probe deletes other instances' probe rows older than PROBE_STALE_AFTER (by id prefix, status and `at`), and
    keeps a recent row of a live instance, run rows and its own row's lifecycle unchanged."""
    import time as _t
    now = _t.time()
    rows = {f"{store.PROBE_PREFIX}_dead000000000001": 1.0,
            f"{store.PROBE_PREFIX}_dead000000000002": now - store.PROBE_STALE_AFTER - 5,
            f"{store.PROBE_PREFIX}_live000000000003": now - 5}
    for rid, at in rows.items():
        d = {"id": rid, "status": "probe", "nonce": "0" * 32, "at": at}
        use_pg.psql(f"insert into public.runs (id, goal, status, result, data, agents_spawned) values "
                    f"('{rid}', 'readiness probe', 'probe', '', '{json.dumps(d)}'::jsonb, 0)")
    use_pg.psql("insert into public.runs (id, goal, status, result, data, agents_spawned) values ('abcabcabcabc', "
                "'g', 'done', '', '{\"id\": \"abcabcabcabc\", \"status\": \"done\", \"at\": 1}'::jsonb, 0)")
    assert asyncio.run(store.probe_write()) is True
    left = sorted(use_pg.psql("select string_agg(id, ',' order by id) from public.runs").split(","))
    assert left == ["_agos_ready_probe_live000000000003", "abcabcabcabc"]
    assert store.STATE["stale_probes_removed"] == 2 and store.STATE["probe_cleanup_error"] == ""


# ---------------------------------------------------------------------------------------- TTL on the real backend
def test_probe_ttl_reuses_the_outcome_without_writing(use_pg, monkeypatch):
    monkeypatch.setattr(store, "PROBE_TTL", 60)
    assert asyncio.run(store.readiness())["ready"]
    assert len(_writes(use_pg)) == 1
    for _ in range(5):
        assert asyncio.run(store.readiness())["ready"]
    assert len(_writes(use_pg)) == 1  # no write reached the database within the TTL
    store.STATE["probe_at"] = time.time() - 61  # the TTL has passed
    assert asyncio.run(store.readiness())["ready"]
    assert len(_writes(use_pg)) == 2  # a new write


def test_probe_ttl_also_holds_a_failure(use_pg, monkeypatch):
    """A failed probe is reused for the TTL too (no write storm against a struggling store), then re-checked."""
    monkeypatch.setattr(store, "PROBE_TTL", 60)
    use_pg.psql("revoke insert, update on public.runs from service_role")
    assert not asyncio.run(store.readiness())["ready"]
    use_pg.psql("grant insert, update on public.runs to service_role")
    assert not asyncio.run(store.readiness())["ready"]  # still the cached failure
    assert _writes(use_pg) == []  # and no write attempt reached the table
    store.STATE["probe_at"] = time.time() - 61
    assert asyncio.run(store.readiness())["ready"]


# ---------------------------------------------------------------------------------------- never a run anywhere
def test_probe_row_is_never_listed_loaded_resumed_or_exported(use_pg):
    _insert_probe_row(use_pg, nonce="1" * 32, at=time.time())  # present (e.g. restored, or a refused delete)

    async def setup():
        base = {"goal": "g", "result": "", "agents_spawned": 0, "created_at": time.time()}
        for rid, st in (("aaaaaaaaaaaa", "done"), ("bbbbbbbbbbbb", "interrupted"), ("cccccccccccc", "paused_quota")):
            assert await store.save({**base, "id": rid, "status": st, "owner": main._owner(A["X-Client-Key"])})
    asyncio.run(setup())
    owner = main._owner(A["X-Client-Key"])

    async def reads():
        return (await store.list_for_owner(owner), await store.list_for_owner(""),
                await store.list_paused(interrupted=True), await store.list_paused(),
                await store.load(store.PROBE_ID), await store.load_checked(store.PROBE_ID))
    mine, empty_owner, paused_all, paused, loaded, checked = asyncio.run(reads())
    assert {r["id"] for r in mine} == {"aaaaaaaaaaaa", "bbbbbbbbbbbb", "cccccccccccc"}
    assert empty_owner == []
    assert {r["id"] for r in paused_all} == {"bbbbbbbbbbbb", "cccccccccccc"}
    assert {r["id"] for r in paused} == {"cccccccccccc"}
    assert loaded is None and checked is None

    with TestClient(main.app) as c:
        listed = c.get("/api/runs", headers=A).json()
        assert store.PROBE_ID not in json.dumps(listed) and len(listed) == 3
        for path in ("", "/export?format=md", "/evidence", "/events"):
            assert c.get(f"/api/runs/{store.PROBE_ID}{path}", headers=A).status_code == 404
        assert c.post("/api/runs", json={"goal": "x", "resume_from": store.PROBE_ID}, headers=A).status_code in (
            404, 422)
    assert len(_probe_rows(use_pg)) == 1 and _probe_rows(use_pg)[0]["status"] == "probe"  # untouched


# ---------------------------------------------------------------------------------------- durable runs, real store
def test_run_is_saved_at_start_and_end_on_the_real_store(use_pg):
    async def go():
        run = await _launch(llm=FakeLLM())
        await main.TASKS[run.id]
        return run
    run = asyncio.run(go())
    assert run.status == "done" and run.saved is True
    stored = json.loads(use_pg.psql(f"select data from public.runs where id = '{run.id}'"))
    assert stored["status"] == "done" and stored["owner"] == OWNER and stored["result"]
    assert asyncio.run(store.load_checked(run.id))["status"] == "done"
