"""Migration 004 (hybrid memory) against a real Postgres + pgvector + PostgREST 12.2.3, started by tests/pg_stack.py.

Proves what the in-process backend cannot: the migration applies on top of 001+002, is idempotent and rolls back
without touching public.memories rows; grants are exactly service_role (anon and PUBLIC get nothing); the two RPCs
work through PostgREST; spaces never leak into each other; deleting an item deletes its vectors and edges; and a
full write -> recall cycle through app/memory.py uses the durable backend.
"""
import json
import os

import httpx
import pytest

from app import memory, store
from app import memory_hybrid as mh
from tests import pg_stack

PG_BIN, REST_BIN = pg_stack.binaries()
if not (PG_BIN and REST_BIN):
    if os.environ.get("AGOS_REQUIRE_PG_IT") == "1":
        raise RuntimeError("AGOS_REQUIRE_PG_IT=1 but Postgres/PostgREST binaries were not found")
    pytest.skip("Postgres/PostgREST binaries not available", allow_module_level=True)

SPACE = "hyb_pg_A_0123456789abcdef"
OTHER = "hyb_pg_B_0123456789abcdef"


def _has_pgvector(s) -> bool:
    return s.psql("select count(*) from pg_available_extensions where name = 'vector'") == "1"


@pytest.fixture(scope="module")
def pg(tmp_path_factory):
    s = pg_stack.Stack(str(tmp_path_factory.mktemp("pghyb")))
    s.init()
    if not _has_pgvector(s):
        s.stop()
        if os.environ.get("AGOS_REQUIRE_PG_IT") == "1":
            raise RuntimeError("AGOS_REQUIRE_PG_IT=1 but the pgvector extension is not installed")
        pytest.skip("pgvector not installed")
    s.psql("insert into public.memories (id, space, kind, content, importance) "
           "values ('legacy1', 'legacy_space', 'finding', 'صف قديم قبل 004', 3)")
    s.migrate("004_memory_hybrid.sql")
    s.start_rest()
    yield s
    s.stop()


@pytest.fixture
def use_pg(pg, monkeypatch):
    monkeypatch.setattr(store, "URL", pg.url)
    monkeypatch.setattr(store, "KEY", pg.key)
    pg.psql("delete from public.memories where space <> 'legacy_space'")
    mh.HYBRID._probe.update(at=0.0, ok=False, reason="not checked")
    yield pg
    mh.HYBRID._probe.update(at=0.0, ok=False, reason="not checked")


def _item(i, content, subject=None, kind="finding", nature="user_stated"):
    return memory.normalise({"id": i, "kind": kind, "nature": nature, "subject": subject, "content": content,
                             "evidence": None, "run_id": None, "importance": 3, "created_at": 1.0})


def _count(pg, table, where="true"):
    return int(pg.psql(f"select count(*) from public.{table} where {where}"))


# ------------------------------------------------------------------ migration
def test_migration_is_additive_idempotent_and_reversible(pg):
    assert pg.psql("select status from public.memories where id = 'legacy1'") == "active"  # default, row kept
    pg.migrate("004_memory_hybrid.sql")
    pg.migrate("004_memory_hybrid.sql")
    for t in ("memory_vectors", "memory_entities", "memory_edges"):
        assert pg.psql(f"select relrowsecurity from pg_class where relname = '{t}'") == "t"
    n = _count(pg, "memories")
    pg.migrate("004_memory_hybrid.down.sql")
    assert _count(pg, "memories") == n  # rollback drops only what 004 created
    assert pg.psql("select count(*) from information_schema.tables where table_name like 'memory\\_%'") == "0"
    assert pg.psql("select count(*) from information_schema.columns where table_name = 'memories' "
                   "and column_name in ('status','superseded_by','updated_at')") == "0"
    pg.migrate("004_memory_hybrid.sql")
    pg.psql("notify pgrst, 'reload schema'")
    assert pg.psql("select status from public.memories where id = 'legacy1'") == "active"


def test_rollback_refuses_to_resurrect_superseded_facts_unless_the_owner_accepts(pg):
    pg.psql("insert into public.memories (id, space, kind, content, importance, status, superseded_by) "
            "values ('rb_old', 'rb_space', 'finding', 'قديم', 3, 'superseded', 'rb_new')")
    with pytest.raises(RuntimeError, match="superseded rows"):
        pg.migrate("004_memory_hybrid.down.sql")
    assert _count(pg, "memory_vectors", "false") == 0  # still there: nothing was dropped
    down = open(os.path.join(pg_stack.ROOT, "migrations", "004_memory_hybrid.down.sql")).read()
    pg.psql("set agos.rollback_keep_superseded = 'on';\n" + down)
    assert _count(pg, "memories", "id = 'rb_old'") == 1  # kept, now visible: the owner accepted that
    pg.psql("delete from public.memories where space = 'rb_space'")
    pg.migrate("004_memory_hybrid.sql")
    pg.psql("notify pgrst, 'reload schema'")


def test_grants_are_service_role_only(pg):
    for t in ("memory_vectors", "memory_entities", "memory_edges"):
        priv = pg.psql(f"select string_agg(privilege_type, ',' order by privilege_type) from "
                       f"information_schema.role_table_grants where table_name = '{t}' and grantee = 'service_role'")
        assert priv == "DELETE,INSERT,SELECT,UPDATE"
        assert pg.psql(f"select count(*) from information_schema.role_table_grants where table_name = '{t}' "
                       f"and grantee in ('anon', 'PUBLIC')") == "0"
    for f in ("agos_memory_match(text,text,text,integer)", "agos_memory_neighbors(text,text[],integer)"):
        assert pg.psql(f"select has_function_privilege('service_role', 'public.{f}', 'execute')") == "t"
        assert pg.psql(f"select has_function_privilege('anon', 'public.{f}', 'execute')") == "f"


def test_anon_key_reads_nothing_through_postgrest(use_pg):
    anon = pg_stack._jwt(use_pg.jwt_secret, "anon")
    r = httpx.get(f"{use_pg.url}/rest/v1/memory_vectors", headers={"apikey": anon, "Authorization": f"Bearer {anon}"})
    assert r.status_code in (401, 403)


# ------------------------------------------------------------------ the durable backend
async def test_write_recall_supersede_delete_on_postgres(use_pg):
    pg = use_pg
    sh = memory.space_hash(SPACE)
    await memory.STORE.add(SPACE, [_item("p1", "ميزانية التسويق 5000 ريال", subject="متجر نفحة"),
                                   _item("p2", "The printer needs toner")])
    res = await mh.HYBRID.index(sh, await memory.STORE.list(SPACE))
    assert res["indexed"] == 2, res
    assert mh.HYBRID.status()["backend"] == "postgres" and mh.HYBRID.status()["durable"] is True
    assert _count(pg, "memory_vectors", f"space = '{sh}'") == 2
    assert _count(pg, "memory_edges", f"space = '{sh}' and rel = 'about'") == 1

    items = await memory.STORE.list(SPACE)
    sig = await mh.HYBRID.signals(sh, "ميزانية التسويق في متجر نفحة", items)
    assert "vector" in sig["p1"] and sig["p1"]["graph"]["hops"] == 1 and "p2" not in sig

    # supersede: kept as history in the table, out of listing and out of vector matches
    await memory.STORE.add(SPACE, [_item("p3", "ميزانية التسويق 8000 ريال", subject="متجر نفحة")])
    await mh.HYBRID.index(sh, [_item("p3", "ميزانية التسويق 8000 ريال", subject="متجر نفحة")])
    assert await mh.HYBRID.supersede(sh, ["p1"], "p3")
    assert pg.psql("select status || '|' || superseded_by from public.memories where id = 'p1'") == "superseded|p3"
    assert "p1" not in {i["id"] for i in await memory.STORE.list(SPACE)}
    q = (await mh.embed(["ميزانية التسويق"]))[0]
    assert "p1" not in {i for i, _ in await mh.HYBRID._pg.match(sh, mh.HASH_MODEL, q, 10)}

    # delete: vectors and every edge touching the item go
    await memory.STORE.delete(SPACE, ["p1"])
    assert _count(pg, "memory_vectors", "item_id = 'p1'") == 0
    assert _count(pg, "memory_edges", "item_id = 'p1' or src = 'p1' or dst = 'p1'") == 0
    await memory.STORE.clear(SPACE)
    for t in ("memory_vectors", "memory_entities", "memory_edges", "memories"):
        assert _count(pg, t, f"space = '{sh}'") == 0


async def test_spaces_never_leak_through_the_rpcs(use_pg):
    a, b = memory.space_hash(SPACE), memory.space_hash(OTHER)
    await memory.STORE.add(SPACE, [_item("a1", "ميزانية التسويق 5000", subject="متجر نفحة")])
    await memory.STORE.add(OTHER, [_item("b1", "ميزانية التسويق 7000", subject="متجر نفحة")])
    await mh.HYBRID.index(a, await memory.STORE.list(SPACE))
    await mh.HYBRID.index(b, await memory.STORE.list(OTHER))
    q = (await mh.embed(["ميزانية التسويق"]))[0]
    assert [i for i, _ in await mh.HYBRID._pg.match(a, mh.HASH_MODEL, q, 50)] == ["a1"]
    ent_b = [e["id"] for e in await mh.HYBRID._pg.entities(b)]
    nodes_from_a = {n["node"] for n in await mh.HYBRID._pg.neighbors(a, ent_b, 3)}
    assert not nodes_from_a  # B's entity ids walk nothing in A
    assert {n["node"] for n in await mh.HYBRID._pg.neighbors(b, ent_b, 3)} >= {"b1"}


async def test_neighbors_depth_is_capped_at_three(use_pg):
    pg = use_pg
    sh = memory.space_hash(SPACE)
    await memory.STORE.add(SPACE, [_item("c0", "سلسلة")])
    rows = [{"id": f"g{k}", "space": sh, "src": f"n{k}", "src_kind": "entity", "rel": "next", "dst": f"n{k + 1}",
             "dst_kind": "entity", "item_id": "c0", "run_id": None, "confidence": 1.0, "status": "active"}
            for k in range(6)]
    await mh.HYBRID._pg.put_edges(sh, rows)
    got = {n["node"]: n["hops"] for n in await mh.HYBRID._pg.neighbors(sh, ["n0"], 10)}
    assert max(got.values()) == 3 and "n4" not in got and got["n3"] == 3
    pg.psql(f"delete from public.memory_edges where space = '{sh}'")


async def test_probe_reports_missing_migration_and_recall_stays_lexical(pg, monkeypatch, tmp_path):
    other = pg_stack.Stack(str(tmp_path))
    other.init()  # 001 + 002 only
    other.start_rest()
    try:
        monkeypatch.setattr(store, "URL", other.url)
        monkeypatch.setattr(store, "KEY", other.key)
        mh.HYBRID._probe.update(at=0.0, ok=False, reason="not checked")
        assert await mh.HYBRID.ready() is None
        assert mh.HYBRID.status()["reason"] == "migration_004_not_applied"
        await memory.STORE.add(SPACE, [_item("l1", "ميزانية التسويق 5000 ريال")])
        items = await memory.STORE.list(SPACE)  # no status column: the fallback query
        sig = await mh.HYBRID.signals(memory.space_hash(SPACE), "ميزانية التسويق", items)
        assert sig == {}
        assert [i["id"] for i in memory.recall("ميزانية التسويق", items, signals=sig)] == ["l1"]
    finally:
        other.stop()
        mh.HYBRID._probe.update(at=0.0, ok=False, reason="not checked")


async def test_backfill_indexes_items_stored_before_the_migration(use_pg):
    await memory.STORE.add(SPACE, [_item("bf1", "قرار قديم بإيقاف الإعلانات المدفوعة")])
    assert _count(use_pg, "memory_vectors", "item_id = 'bf1'") == 0
    out = await mh.backfill()
    assert _count(use_pg, "memory_vectors", "item_id = 'bf1'") == 1
    assert "spaces" in out and out["status"]["backend"] == "postgres"
    json.dumps(out)


def test_migration_applies_when_pgvector_lives_in_the_extensions_schema(pg):
    """Production layout (Supabase-style): `vector` installed in schema `extensions`, not `public`. The first
    production attempt failed here (`type "vector" does not exist` inside agos_memory_match, whose search_path was
    pinned to public) and rolled back; this reproduces that layout in a separate database and runs both RPCs."""
    db = "agos_ext_layout"
    pg.psql(f"drop database if exists {db}", db="postgres")
    pg.psql(f"create database {db}", db="postgres")
    try:
        pg.psql("create schema extensions; create extension vector schema extensions;", db=db)
        for m in ("001_baseline.sql", "002_memory_provenance.sql", "004_memory_hybrid.sql", "004_memory_hybrid.sql"):
            pg.psql(file=os.path.join(pg_stack.ROOT, "migrations", m), db=db)
        assert pg.psql("select n.nspname from pg_extension e join pg_namespace n on n.oid = e.extnamespace "
                       "where e.extname = 'vector'", db=db) == "extensions"
        vec = "[" + ",".join(["0"] * 383 + ["1"]) + "]"
        pg.psql("insert into public.memories (id, space, kind, content, importance) values ('x1', 's', 'finding', 'م', 3);"
                f"insert into public.memory_vectors (item_id, space, model, embedding, content_sha) values ('x1', 's', 'm', '{vec}', 'h');"
                "insert into public.memory_edges (id, space, src, src_kind, rel, dst, dst_kind, item_id) "
                "values ('e1', 's', 'a', 'entity', 'about', 'b', 'entity', 'x1')", db=db)
        assert pg.psql(f"select item_id || ':' || round(score::numeric, 3) from "
                       f"public.agos_memory_match('s', 'm', '{vec}', 5)", db=db) == "x1:1.000"
        assert pg.psql("select node from public.agos_memory_neighbors('s', array['a'], 2)", db=db) == "b"
    finally:
        pg.psql(f"drop database if exists {db}", db="postgres")


def test_migration_refuses_clearly_when_pgvector_is_in_an_unexpected_schema(pg):
    db = "agos_odd_layout"
    pg.psql(f"drop database if exists {db}", db="postgres")
    pg.psql(f"create database {db}", db="postgres")
    try:
        pg.psql("create schema odd; create extension vector schema odd;", db=db)
        for m in ("001_baseline.sql", "002_memory_provenance.sql"):
            pg.psql(file=os.path.join(pg_stack.ROOT, "migrations", m), db=db)
        with pytest.raises(RuntimeError, match="installed in schema odd"):
            pg.psql(file=os.path.join(pg_stack.ROOT, "migrations", "004_memory_hybrid.sql"), db=db)
    finally:
        pg.psql(f"drop database if exists {db}", db="postgres")


async def test_an_edit_relinks_the_graph_on_postgres_and_keeps_history(use_pg):
    pg = use_pg
    sh = memory.space_hash(SPACE)
    rel = {"q1": {"relations": [{"s": "متجر نفحة", "st": "project", "r": "يورد_من", "o": "مصنع الشرق",
                                 "ot": "organization"}]}}
    q1 = _item("q1", "نفحة تشتري العبوات من مصنع الشرق", subject="متجر نفحة", kind="project")
    q0 = _item("q0", "نفحة كانت تشتري من مورد محلي", subject="متجر نفحة")
    await memory.STORE.add(SPACE, [q0, q1])
    await mh.HYBRID.index(sh, [q0, q1], rel)
    assert await mh.HYBRID.supersede(sh, ["q0"], "q1")
    east = mh.entity_id(sh, "organization", "مصنع الشرق")
    assert _count(pg, "memory_edges", f"item_id = 'q1' and (src = '{east}' or dst = '{east}')") >= 1
    sha0 = pg.psql("select content_sha from public.memory_vectors where item_id = 'q1'")

    assert await memory.STORE.update(SPACE, "q1", {"content": "نفحة تشتري العبوات من مصنع الغرب"})
    assert _count(pg, "memory_edges", f"src = '{east}' or dst = '{east}'") == 0
    assert _count(pg, "memory_edges", "src = 'q1' and rel = 'supersedes' and dst = 'q0'") == 1
    # the subject is still linked (to each entity of that name: identity is type + name, so topic and project)
    about = pg.psql("select string_agg(distinct e.name, '|') from public.memory_edges g join public.memory_entities e "
                    "on e.id = g.dst where g.src = 'q1' and g.rel = 'about'")
    assert about == "متجر نفحة"
    assert pg.psql("select content_sha from public.memory_vectors where item_id = 'q1'") != sha0
    sig = await mh.HYBRID.signals(sh, "ما علاقة مصنع الشرق؟", await memory.STORE.list(SPACE))
    assert "graph" not in sig.get("q1", {})


async def test_graph_vector_and_conflicts_survive_a_restart(use_pg, monkeypatch):
    """What one process wrote, a new process (fresh store, hybrid layer and embedder) recalls with the same why."""
    sh = memory.space_hash(SPACE)
    rel = {"r1": {"relations": [{"s": "متجر نفحة", "st": "project", "r": "يورد_من", "o": "مصنع الشرق",
                                 "ot": "organization"}]}}
    r1 = _item("r1", "نفحة تشتري العبوات من مصنع الشرق", subject="متجر نفحة", kind="project")
    r2 = _item("r2", "تأخر الشحن ثلاثة أسابيع في الربع الماضي", subject="مصنع الشرق")
    r3 = _item("r3", "ميزانية التسويق 5000 ريال", subject="متجر نفحة")
    await memory.STORE.add(SPACE, [r1, r2, r3])
    await mh.HYBRID.index(sh, [r1, r2, r3], rel)
    r4 = _item("r4", "ميزانية التسويق 7000 ريال", subject="متجر نفحة")
    await memory.STORE.add(SPACE, [r4])
    await mh.HYBRID.index(sh, [r4])
    found = await mh.HYBRID.conflicts(sh, [r4], [r3])
    assert [c for c in found if c["old"] == "r3"]
    goal = "ما مخاطر متجر نفحة؟"
    before = await mh.HYBRID.signals(sh, goal, await memory.STORE.list(SPACE))

    monkeypatch.setattr(mh, "HYBRID", mh.Hybrid())  # the restart: nothing kept in process memory
    monkeypatch.setattr(memory, "STORE", memory.MemoryStore())
    mh.reset_embedder()
    items = await memory.STORE.list(SPACE)
    assert {"r1", "r2", "r3", "r4"} <= {i["id"] for i in items}
    after = await mh.HYBRID.signals(sh, goal, items)
    assert after["r2"]["graph"]["hops"] == before["r2"]["graph"]["hops"] == 2
    assert "vector" in after["r1"]
    assert mh.HYBRID.status()["backend"] == "postgres" and mh.HYBRID.status()["durable"] is True
    g = await mh.HYBRID.graph(sh)
    assert [e for e in g.get("edges", []) if e.get("rel") == "conflicts_with"]
    hit = {i["id"]: i for i in memory.recall(goal, items, signals=after)}
    assert "graph" in hit["r2"]["why"]
