"""Migration 006 (run_effects) and the run-continuity guarantees against a real Postgres + PostgREST 12.2.3
(tests/pg_stack.py): grants, idempotent and reversible migration, one winner for concurrent ledger rows, one winner
for concurrent continuation claims."""
from __future__ import annotations

import asyncio
import json
import os
import time

import pytest

from app import effects, store
from tests import pg_stack

PG_BIN, REST_BIN = pg_stack.binaries()
if not (PG_BIN and REST_BIN):
    if os.environ.get("AGOS_REQUIRE_PG_IT") == "1":
        raise RuntimeError("AGOS_REQUIRE_PG_IT=1 but Postgres/PostgREST binaries were not found")
    pytest.skip("Postgres/PostgREST binaries not available", allow_module_level=True)


@pytest.fixture(scope="module")
def pg(tmp_path_factory):
    s = pg_stack.Stack(str(tmp_path_factory.mktemp("pgfx")))
    s.init()
    s.migrate("006_run_effects.sql")
    s.start_rest()
    s.wait_status("run_effects", 200)
    yield s
    s.stop()


@pytest.fixture
def use_pg(pg, monkeypatch, tmp_path):
    monkeypatch.setattr(store, "URL", pg.url)
    monkeypatch.setattr(store, "KEY", pg.key)
    monkeypatch.setenv("AGOS_EFFECTS_PATH", str(tmp_path / "fx.sqlite3"))
    pg.psql("delete from public.run_effects")
    effects.reset()
    yield pg
    effects.reset()


class Spec:
    def __init__(self, name="mcp:mail.send", side_effect="write_external"):
        self.name, self.side_effect = name, side_effect


def _grants(pg, role):
    return pg.psql("select coalesce(string_agg(privilege_type, ',' order by privilege_type), '') from "
                   f"information_schema.role_table_grants where table_name = 'run_effects' and grantee = '{role}'")


def test_migration_006_grants_idempotent_down_up(pg):
    assert pg.psql("select relrowsecurity from pg_class where relname = 'run_effects'") == "t"
    assert _grants(pg, "service_role") == "DELETE,INSERT,SELECT,UPDATE"
    assert _grants(pg, "anon") == "" and _grants(pg, "authenticated") == "" and _grants(pg, "PUBLIC") == ""
    pg.psql("insert into public.runs (id, goal, status, data) values ('fx-mig', 'g', 'done', '{}')")
    pg.psql("insert into public.run_effects (key, chain, run_id, tool, side_effect, status) "
            "values ('k-mig', 'c', 'r', 't', 'message', 'done')")
    pg.migrate("006_run_effects.sql")  # twice: no error, data kept
    assert pg.psql("select count(*) from public.run_effects where key = 'k-mig'") == "1"
    with pytest.raises(Exception):  # the status vocabulary is enforced by the database
        pg.psql("insert into public.run_effects (key, chain, run_id, tool, side_effect, status) "
                "values ('k-bad', 'c', 'r', 't', 'message', 'maybe')")
    pg.migrate("006_run_effects.down.sql")
    assert pg.psql("select to_regclass('public.run_effects') is null") == "t"
    assert pg.psql("select count(*) from pg_proc where proname in ('run_effects_begin', 'run_effects_lock_key')") == "0"
    assert pg.psql("select count(*) from public.runs where id = 'fx-mig'") == "1"  # other tables untouched
    pg.migrate("006_run_effects.sql")
    assert _grants(pg, "service_role") == "DELETE,INSERT,SELECT,UPDATE"
    pg.psql("delete from public.runs where id = 'fx-mig'")
    pg.wait_status("run_effects", 200)


def test_anon_cannot_read_the_ledger(use_pg):
    import httpx
    anon = pg_stack._jwt(use_pg.jwt_secret, "anon")
    r = httpx.get(f"{use_pg.url}/rest/v1/run_effects", headers={"apikey": anon, "Authorization": f"Bearer {anon}"})
    assert r.status_code in (401, 403)


def test_postgres_backend_is_used_and_reported(use_pg):
    async def go():
        effects.CHAIN.set("chainA")
        return await effects.begin(Spec(), "sha1", "runA", "t1", 1)
    assert asyncio.run(go())["state"] == "run"
    assert effects.health()["backend"] == "postgres"
    assert use_pg.psql("select status from public.run_effects") == "started"


def test_concurrent_begins_have_exactly_one_runner(use_pg):
    """Ten processes' worth of the same action at once: one runs it, none of the others does."""
    async def go():
        effects.CHAIN.set("chainB")
        return await asyncio.gather(*[effects.begin(Spec(), "sha", f"run{i}", "t1", 1) for i in range(10)])
    states = [r["state"] for r in asyncio.run(go())]
    assert states.count("run") == 1 and states.count("done") == 0, states
    assert use_pg.psql("select count(*) from public.run_effects") == "1"


def test_replay_after_done_and_unknown_after_foreign_start(use_pg, monkeypatch):
    async def go():
        effects.CHAIN.set("chainC")
        a = await effects.begin(Spec(), "s1", "r1", "t1", 1)
        await effects.finish(a["key"], "ok", "أُرسلت الرسالة 42")
        b = await effects.begin(Spec(), "s1", "r2", "t1", 1)  # resumed agent, same input: replay
        c = await effects.begin(Spec(), "s1", "r2", "t1", 2)
        monkeypatch.setattr(effects, "HOLDER", "another-process")
        d = await effects.begin(Spec(), "s1", "r3", "t1", 2)  # c's process "died" mid-call
        return a, b, c, d
    a, b, c, d = asyncio.run(go())
    assert a["state"] == "run" and c["state"] == "run"
    assert b["state"] == "done" and b["result"] == "أُرسلت الرسالة 42"
    assert d["state"] == "in_doubt" and d["first"] is True
    rows = json.loads(use_pg.psql("select json_agg(status order by created_at, status) from public.run_effects"))
    assert sorted(rows) == ["done", "unknown"]


def _put_run(pg, rid, data):
    pg.psql(f"insert into public.runs (id, goal, status, data) values ('{rid}', 'g', '{data['status']}', "
            f"'{json.dumps(data)}'::jsonb) on conflict (id) do update set data = excluded.data")


def test_concurrent_continuation_claims_have_one_winner(use_pg):
    rid = "fxprior00001"
    _put_run(use_pg, rid, {"id": rid, "status": "interrupted", "owner": "o", "created_at": time.time()})

    async def go():
        return await asyncio.gather(*[store.claim_continuation(rid, f"fxnew{i:07d}") for i in range(8)])
    wins = asyncio.run(go())
    assert wins.count(True) == 1, wins
    data = json.loads(use_pg.psql(f"select data from public.runs where id = '{rid}'"))
    assert data["resumed_by"] == f"fxnew{wins.index(True):07d}"
    assert data["transitions"][-1]["reason"] == f"continued by {data['resumed_by']}"
    # the winner relaunched under the same id (Telegram relaunch after a restart) keeps its claim; others still lose
    assert asyncio.run(store.claim_continuation(rid, data["resumed_by"])) is True
    assert asyncio.run(store.claim_continuation(rid, "fxlate000000")) is False
    use_pg.psql(f"delete from public.runs where id = '{rid}'")


def test_claim_fails_closed_when_the_store_is_unreachable(monkeypatch):
    monkeypatch.setattr(store, "URL", "http://127.0.0.1:9")
    monkeypatch.setattr(store, "KEY", "k")
    assert asyncio.run(store.claim_continuation("fxprior00002", "fxnew0000002")) is False


def test_ledger_fails_closed_when_the_database_is_unreachable(monkeypatch, tmp_path):
    monkeypatch.setattr(store, "URL", "http://127.0.0.1:9")
    monkeypatch.setattr(store, "KEY", "k")
    monkeypatch.setenv("AGOS_EFFECTS_PATH", str(tmp_path / "fx.sqlite3"))
    effects.reset()

    async def go():
        effects.CHAIN.set("chainD")
        return await effects.begin(Spec(), "s", "r", "t", 1)
    with pytest.raises(effects.LedgerUnavailable):
        asyncio.run(go())
    assert not (tmp_path / "fx.sqlite3").exists()  # no silent switch to a local file the other process cannot see
    effects.reset()


def test_list_paused_returns_interrupted_and_running_rows_with_their_heartbeat(use_pg):
    now = time.time()
    _put_run(use_pg, "fxintr000001", {"id": "fxintr000001", "status": "interrupted", "heartbeat_at": now - 500,
                                      "source": "web", "created_at": now - 900})
    _put_run(use_pg, "fxrunn000001", {"id": "fxrunn000001", "status": "running", "heartbeat_at": now - 400,
                                      "source": "telegram", "created_at": now - 800})
    _put_run(use_pg, "fxdone000001", {"id": "fxdone000001", "status": "done", "created_at": now - 700})
    try:
        assert {r["id"] for r in asyncio.run(store.list_paused())} & {"fxintr000001", "fxrunn000001"} == set()
        rows = {r["id"]: r for r in asyncio.run(store.list_paused(interrupted=True))}
        assert "fxdone000001" not in rows
        assert rows["fxintr000001"]["heartbeat_at"] == pytest.approx(now - 500)
        assert rows["fxrunn000001"]["source"] == "telegram" and rows["fxrunn000001"]["status"] == "running"
    finally:
        use_pg.psql("delete from public.runs where id like 'fx%'")


def test_migration_006_adds_the_review_columns_to_an_earlier_draft_table(pg):
    """A database that ran 006 before in_fields/review existed gets them by re-running it; its rows are kept."""
    pg.migrate("006_run_effects.down.sql")
    pg.psql("create table public.run_effects (key text primary key, chain text not null, run_id text not null, task text,"
            " tool text not null, side_effect text not null, status text not null, holder text not null default '',"
            " in_sha text, result text, attempts int not null default 1, created_at timestamptz not null default now(),"
            " updated_at timestamptz not null default now())")
    pg.psql("insert into public.run_effects (key, chain, run_id, tool, side_effect, status) "
            "values ('k-old', 'c', 'r', 't', 'message', 'done')")
    pg.migrate("006_run_effects.sql")
    cols = pg.psql("select string_agg(column_name || ':' || data_type, ',' order by column_name) from "
                   "information_schema.columns where table_name = 'run_effects' and column_name in ('in_fields', 'review')")
    assert cols == "in_fields:jsonb,review:jsonb"
    assert pg.psql("select count(*) from public.run_effects where key = 'k-old'") == "1"
    assert pg.psql("select count(*) from pg_indexes where indexname = 'run_effects_review'") == "1"
    pg.psql("delete from public.run_effects")
    pg.wait_status("run_effects", 200)


def test_concurrent_conflicting_resumes_mark_the_review_once_and_never_run(use_pg):
    """Ten resumed launches race on a slot already done, with another input: none runs, exactly one marks the
    review (so one owner request), and a later slot of that tool and task is held — on the real database."""
    async def go():
        effects.CHAIN.set("chainQ")
        a = await effects.begin(Spec(), "s-old", "r1", "t1", 1, args={"to": "a@x", "amount": 100})
        await effects.finish(a["key"], "ok", "paid 100 to a@x")
        outs = await asyncio.gather(*[effects.begin(Spec(), "s-new", f"r{i}", "t1", 1, args={"to": "a@x", "amount": 900})
                                      for i in range(2, 12)])
        held = await effects.begin(Spec(), "s-new", "r12", "t1", 2, args={"to": "a@x", "amount": 900})
        return outs, held
    outs, held = asyncio.run(go())
    assert {o["state"] for o in outs} == {"conflict"}
    assert sum(o["first"] for o in outs) == 1, [o["first"] for o in outs]
    assert all(o["diff"]["material"] == ["amount"] for o in outs)
    assert held["state"] == "held"
    row = json.loads(use_pg.psql("select row_to_json(t) from public.run_effects t where chain = 'chainQ'"))
    assert row["status"] == "done" and row["result"] == "paid 100 to a@x"  # the recorded action is untouched
    assert row["review"]["kind"] == "replay_conflict" and row["review"]["run_id"] in {f"r{i}" for i in range(2, 12)}
    assert set(row["in_fields"]) == {"to", "amount", effects.KEY_FIELD}
    assert use_pg.psql("select count(*) from public.run_effects where chain = 'chainQ'") == "1"  # held adds no row
