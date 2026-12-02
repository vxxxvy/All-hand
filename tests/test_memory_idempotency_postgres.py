"""Migration 005 (memory idempotency) against a real Postgres + pgvector + PostgREST, started by tests/pg_stack.py.

What must hold whatever the network does: one fact is stored once when the same batch is retried, when the client
disconnects mid-save and retries, when concurrent writers store the same fact, and when a run is resumed after a
partial failure (stored but not indexed). Same words from another source or subject stay two facts. After every
save the vector and graph index are read back (verify) and match the stored rows.
"""
import asyncio
import os
import subprocess
import threading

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

SPACE = "idem_pg_A_0123456789abcdef"
OTHER = "idem_pg_B_0123456789abcdef"


@pytest.fixture(scope="module")
def pg(tmp_path_factory):
    s = pg_stack.Stack(str(tmp_path_factory.mktemp("pgidem")))
    s.init()
    if s.psql("select count(*) from pg_available_extensions where name = 'vector'") != "1":
        s.stop()
        if os.environ.get("AGOS_REQUIRE_PG_IT") == "1":
            raise RuntimeError("AGOS_REQUIRE_PG_IT=1 but the pgvector extension is not installed")
        pytest.skip("pgvector not installed")
    s.psql("insert into public.memories (id, space, kind, content, importance) "
           "values ('legacy1', 'legacy_space', 'finding', 'صف قديم قبل 005', 3)")
    s.migrate("004_memory_hybrid.sql")
    s.migrate("005_memory_idempotency.sql")
    s.start_rest()
    _wait_rpc(s, 200)
    yield s
    s.stop()


@pytest.fixture
def use_pg(pg, monkeypatch):
    monkeypatch.setattr(store, "URL", pg.url)
    monkeypatch.setattr(store, "KEY", pg.key)
    pg.psql("delete from public.memories where space <> 'legacy_space'")
    mh.HYBRID._probe.update(at=0.0, ok=False, reason="not checked")
    memory.STORE.idempotent = None
    yield pg
    mh.HYBRID._probe.update(at=0.0, ok=False, reason="not checked")
    memory.STORE.idempotent = None


def _item(i, content, subject=None, kind="finding", nature="user_stated", run_id=None):
    return memory.normalise({"id": i, "kind": kind, "nature": nature, "subject": subject, "content": content,
                             "evidence": None, "run_id": run_id, "importance": 3, "created_at": 1.0})


def _count(pg, table, where="true"):
    return int(pg.psql(f"select count(*) from public.{table} where {where}"))


def _wait_for(fn, timeout):
    import time
    end = time.time() + timeout
    while time.time() < end:
        if fn():
            return
        time.sleep(0.1)
    raise AssertionError("condition never held")


def _wait_rpc(pg, status, timeout=20):
    """Until PostgREST's schema cache knows (200) or forgot (404) agos_memory_add, stable for one second."""
    import time
    end, since = time.time() + timeout, None
    while time.time() < end:
        try:
            ok = httpx.post(f"{pg.url}/rest/v1/rpc/agos_memory_add", json={"p_space": "x", "p_rows": []}, timeout=5,
                            headers={"Authorization": f"Bearer {pg.key}", "apikey": pg.key}).status_code == status
        except httpx.HTTPError:
            ok = False
        since = (since or time.time()) if ok else None
        if since and time.time() - since >= 1.0:
            return
        time.sleep(0.1)
    raise RuntimeError(f"agos_memory_add never answered {status}")


def _mine(pg):
    return f"space = '{memory.space_hash(SPACE)}'"


class ExtractLLM:
    """The extraction model: what it answers, and how many times it was asked."""

    def __init__(self, add, summary="ملخص المهمة: خطة تسويق لمتجر نفحة"):
        self.add, self.summary, self.calls = add, summary, 0

    async def chat_json(self, *a, **k):
        self.calls += 1
        return {"task_summary": self.summary, "add": self.add, "supersede": []}


GOAL = "ميزانيتي للتسويق 5000 ريال لمتجر نفحة، اكتب خطة"
FACT = {"kind": "project", "nature": "user_stated", "subject": "متجر نفحة", "content": "ميزانية التسويق 5000 ريال",
        "evidence": "ميزانيتي للتسويق 5000 ريال", "entities": [{"type": "org", "name": "متجر نفحة"}], "relations": []}


# ------------------------------------------------------------------ migration
def test_migration_is_additive_idempotent_reversible_and_service_role_only(pg):
    pg.migrate("005_memory_idempotency.sql")  # twice: no error, nothing duplicated
    assert pg.psql("select content_key is null from public.memories where id = 'legacy1'") == "t"  # row untouched
    acl = pg.psql("select array_to_string(proacl, ',') from pg_proc where proname = 'agos_memory_add'")
    assert "service_role=X" in acl and "anon" not in acl and not acl.startswith("=X") and ",=X" not in acl
    n = _count(pg, "memories")
    pg.migrate("005_memory_idempotency.down.sql")
    assert _count(pg, "memories") == n
    assert pg.psql("select count(*) from information_schema.columns where table_name = 'memories' "
                   "and column_name = 'content_key'") == "0"
    assert pg.psql("select count(*) from pg_proc where proname in ('agos_memory_add','agos_memory_release_key')") == "0"
    pg.migrate("005_memory_idempotency.sql")
    _wait_rpc(pg, 200)


# ------------------------------------------------------------------ function grants, whatever the defaults
# EXECUTE on 005's functions must not depend on how the server is configured: Postgres grants EXECUTE on new
# functions to PUBLIC by default, and a server may add ALTER DEFAULT PRIVILEGES ... ON FUNCTIONS for named roles or
# carry direct grants from earlier runs. Whatever the starting point, 005 leaves: agos_memory_add executable by
# service_role only; agos_memory_release_key (a trigger function: firing does not check EXECUTE) by no role;
# anon, authenticated and a role with no grant at all (it only has what PUBLIC has) by neither. Checked with
# has_function_privilege (effective: direct + PUBLIC + membership), with the ACL itself, and through PostgREST.
FUNCS = ("public.agos_memory_add(text, jsonb)", "public.agos_memory_release_key()")
ADD, RELEASE = FUNCS
FN_NOBODY = "agos_idem_grants_nobody"
FN_ROLES = ("service_role", "anon", "authenticated", FN_NOBODY)
# (EXECUTE to PUBLIC is a global default: only the schema-less form of ALTER DEFAULT PRIVILEGES can remove it)
FN_RESTORE = ("alter default privileges in schema public revoke all on functions "
              "from service_role, anon, authenticated, public;"
              "alter default privileges grant execute on functions to public;")
FN_DEFAULTS = {
    "builtin": FN_RESTORE,  # Postgres' own default: EXECUTE to PUBLIC
    "wider": "alter default privileges in schema public grant execute on functions "
             "to service_role, anon, authenticated;",
    "wider+public": "alter default privileges in schema public grant execute on functions "
                    "to service_role, anon, authenticated, public;",
    "none": "alter default privileges in schema public revoke all on functions "
            "from service_role, anon, authenticated, public;"
            "alter default privileges revoke execute on functions from public;",
}
DIRECT = ("grant execute on function {f} to public, service_role, anon, authenticated;"
          "grant execute on function {f} to " + FN_NOBODY + ";")


def _fn_roles(pg):
    pg.psql("do $$ begin if not exists (select 1 from pg_roles where rolname = 'authenticated') then "
            "create role authenticated nologin; end if; "
            f"if not exists (select 1 from pg_roles where rolname = '{FN_NOBODY}') then "
            f"create role {FN_NOBODY} nologin; end if; end $$;")


def _can(pg, role, fn):
    return pg.psql(f"select has_function_privilege('{role}', '{fn}', 'execute')") == "t"


def _fn_grantees(pg, fn):
    """Everyone in the function's ACL except its owner; PUBLIC (grantee 0) as 'PUBLIC'."""
    return pg.psql("select coalesce(string_agg(g, ',' order by g), '') from (select case when a.grantee = 0 "
                   "then 'PUBLIC' else a.grantee::regrole::text end as g from pg_proc p, "
                   "aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) a "
                   f"where p.oid = '{fn}'::regprocedure and a.grantee <> p.proowner) x")


def _rpc_as(pg, role):
    tok = pg_stack._jwt(pg.jwt_secret, role)
    return httpx.post(f"{pg.url}/rest/v1/rpc/agos_memory_add", json={"p_space": "x", "p_rows": []}, timeout=5,
                      headers={"Authorization": f"Bearer {tok}", "apikey": tok})


def _recreate_005(pg, defaults, src=None):
    pg.migrate("005_memory_idempotency.down.sql")
    _wait_rpc(pg, 404)
    pg.psql(defaults)
    pg.psql(file=src) if src else pg.migrate("005_memory_idempotency.sql")
    _wait_rpc(pg, 200)


def _assert_service_role_only(pg):
    assert _fn_grantees(pg, ADD) == "service_role"
    assert _fn_grantees(pg, RELEASE) == ""
    assert _can(pg, "service_role", ADD) and not _can(pg, "service_role", RELEASE)
    for role in ("anon", "authenticated", FN_NOBODY):
        for fn in FUNCS:
            assert not _can(pg, role, fn), (role, fn)
    # PostgREST agrees: anon and authenticated are refused (they do have USAGE on the schema here, as on Supabase,
    # so the refusal comes from the function's privilege), the service key is served
    for role in ("anon", "authenticated"):
        r = _rpc_as(pg, role)
        assert r.status_code in (401, 403) and r.json().get("code") == "42501", (role, r.status_code, r.text)
    assert _rpc_as(pg, "service_role").status_code == 200


@pytest.fixture
def fn_grants(pg):
    _fn_roles(pg)
    pg.psql("grant usage on schema public to anon, authenticated")
    yield pg
    pg.psql(f"revoke all on function {ADD} from anon, authenticated, {FN_NOBODY};"
            f"revoke all on function {RELEASE} from anon, authenticated, {FN_NOBODY};")
    _recreate_005(pg, FN_RESTORE)
    pg.psql("revoke usage on schema public from anon, authenticated")
    assert _fn_grantees(pg, ADD) == "service_role"


@pytest.mark.parametrize("defaults", list(FN_DEFAULTS))
def test_005_function_execute_is_service_role_only_whatever_the_default_privileges(fn_grants, defaults):
    pg = fn_grants
    pg.psql(FN_DEFAULTS[defaults])
    pg.psql("create function public.fn_grants_witness() returns int language sql as 'select 1'")
    try:  # the defaults really are what the case says
        w = "public.fn_grants_witness()"
        if defaults in ("builtin", "wider+public"):
            assert "PUBLIC" in _fn_grantees(pg, w).split(",") and _can(pg, FN_NOBODY, w)
        if "wider" in defaults:
            assert {"anon", "authenticated", "service_role"} <= set(_fn_grantees(pg, w).split(","))
        if defaults == "none":
            assert _fn_grantees(pg, w) == "" and not _can(pg, "anon", w)
    finally:
        pg.psql("drop function public.fn_grants_witness()")
    _recreate_005(pg, FN_DEFAULTS[defaults])
    _assert_service_role_only(pg)


def test_005_rerun_removes_direct_grants_to_every_role(fn_grants):
    """Direct grants (to PUBLIC, service_role, anon, authenticated and an unrelated role) left on the functions
    by hand or by an earlier draft: running 005 again leaves service_role's EXECUTE on agos_memory_add only. The
    unrelated role keeps its own direct grant -- 005 touches only the roles it names -- and that is visible."""
    pg = fn_grants
    for fn in FUNCS:
        pg.psql(DIRECT.format(f=fn))
        assert _can(pg, "anon", fn) and _can(pg, "authenticated", fn) and _can(pg, "service_role", fn)
    pg.migrate("005_memory_idempotency.sql")
    _wait_rpc(pg, 200)
    assert _fn_grantees(pg, ADD) == f"{FN_NOBODY},service_role"  # the unnamed role: reported, not hidden
    pg.psql(f"revoke all on function {ADD} from {FN_NOBODY}; revoke all on function {RELEASE} from {FN_NOBODY};")
    _assert_service_role_only(pg)


def test_without_the_named_role_revokes_wider_defaults_would_leak_execute_to_anon(fn_grants, tmp_path):
    """The control experiment: 005 with its anon / authenticated revokes removed, under default privileges granting
    EXECUTE to anon and authenticated, leaves both able to call agos_memory_add -- the PUBLIC revoke alone does not
    prevent it. So those lines are what make the grants exact."""
    pg = fn_grants
    src = open(os.path.join(pg_stack.ROOT, "migrations", "005_memory_idempotency.sql")).read()
    cut = src
    for role in ("anon", "authenticated"):
        block = (f"  if exists (select 1 from pg_roles where rolname = '{role}') then\n"
                 f"    revoke all on function public.agos_memory_add(text, jsonb) from {role};\n"
                 f"    revoke all on function public.agos_memory_release_key() from {role};\n"
                 "  end if;\n")
        assert cut.count(block) == 1, role
        cut = cut.replace(block, "")
    f = tmp_path / "005_without_named_revokes.sql"
    f.write_text(cut)
    _recreate_005(pg, FN_DEFAULTS["wider"], src=str(f))
    assert _can(pg, "anon", ADD) and _can(pg, "authenticated", ADD)
    assert _rpc_as(pg, "anon").status_code == 200


# ------------------------------------------------------------------ retries, disconnects, concurrency
async def test_the_same_batch_sent_again_and_again_is_stored_once(use_pg):
    pg = use_pg
    batch = [_item("a1", "ميزانية التسويق 5000 ريال", subject="متجر نفحة"), _item("a2", "The printer needs toner")]
    first = await memory.STORE.add(SPACE, [dict(i) for i in batch])
    assert memory.STORE.idempotent is True and all(v["inserted"] for v in first.values())
    for _ in range(4):
        again = await memory.STORE.add(SPACE, [dict(i) for i in batch])
        assert again == {"a1": {"id": "a1", "inserted": False}, "a2": {"id": "a2", "inserted": False}}
    assert _count(pg, "memories", _mine(pg)) == 2


async def test_same_fact_under_another_id_maps_to_the_stored_row(use_pg):
    pg = use_pg
    await memory.STORE.add(SPACE, [_item("b1", "ميزانية التسويق 5000 ريال", subject="متجر نفحة")])
    # another run, other wording of the whitespace/diacritics: the same fact
    got = await memory.STORE.add(SPACE, [_item("b2", "  ميزانيةُ التسويق   5000 ريال ", subject="متجر نفحة")])
    assert got == {"b2": {"id": "b1", "inserted": False}}
    assert _count(pg, "memories", _mine(pg)) == 1


async def test_same_words_from_another_source_or_subject_are_different_facts(use_pg):
    """Text alone never decides: nature and subject are part of the identity."""
    pg = use_pg
    got = await memory.STORE.add(SPACE, [
        _item("c1", "الميزانية 5000 ريال", subject="متجر نفحة", nature="user_stated"),
        _item("c2", "الميزانية 5000 ريال", subject="متجر نفحة", nature="assumption"),
        _item("c3", "الميزانية 5000 ريال", subject="مقهى الواحة", nature="user_stated")])
    assert all(v["inserted"] for v in got.values()) and _count(pg, "memories", _mine(pg)) == 3


async def test_spaces_never_share_identities(use_pg):
    pg = use_pg
    await memory.STORE.add(SPACE, [_item("d1", "حقيقة مشتركة")])
    got = await memory.STORE.add(OTHER, [_item("d2", "حقيقة مشتركة")])
    assert got == {"d2": {"id": "d2", "inserted": True}}
    with pytest.raises(memory.MemoryUnavailable, match="taken outside this space"):  # an id from another space
        await memory.STORE.add(OTHER, [_item("d1", "نص آخر تمامًا")])
    assert pg.psql("select space from public.memories where id = 'd1'") == memory.space_hash(SPACE)


def test_concurrent_writers_of_the_same_fact_store_one_row(use_pg):
    pg = use_pg
    results, errors = [], []

    def writer(n):
        try:
            results.append(asyncio.run(memory.STORE.add(SPACE, [_item(f"w{n}", "موعد الإطلاق 1 يناير",
                                                                      subject="متجر نفحة", run_id=f"run{n}")])))
        except Exception as e:  # noqa: BLE001
            errors.append(e)
    ts = [threading.Thread(target=writer, args=(n,)) for n in range(12)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(60)
    assert not errors, errors
    ids = {v["id"] for r in results for v in r.values()}
    assert len(results) == 12 and len(ids) == 1  # everyone got the same row
    assert sum(v["inserted"] for r in results for v in r.values()) == 1
    assert _count(pg, "memories", _mine(pg)) == 1


async def test_disconnect_during_save_then_retry_stores_once(use_pg, monkeypatch):
    """The client gives up while the database is still committing (the write is blocked behind a lock): the save
    completes server-side or not at all, and the retry finds it instead of storing it again."""
    pg = use_pg
    lock = subprocess.Popen([pg._pg("psql"), "-X", "-h", "127.0.0.1", "-p", str(pg.pg_port), "-U", "agos_admin", "-d", "agos", "-qAt",
                             "-c", "begin; lock table public.memories in exclusive mode; select pg_sleep(4); commit;"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        _wait_for(lambda: pg.psql("select count(*) from pg_locks l join pg_class c on c.oid = l.relation "
                                    "where c.relname = 'memories' and l.mode = 'ExclusiveLock' and l.granted") == "1", 10)
        real = httpx.AsyncClient
        monkeypatch.setattr(memory.httpx, "AsyncClient", lambda **k: real(**{**k, "timeout": 1.0}))
        with pytest.raises(httpx.TimeoutException):
            await memory.STORE.add(SPACE, [_item("e1", "عدد الموظفين 7", subject="متجر نفحة")])
        monkeypatch.setattr(memory.httpx, "AsyncClient", real)
    finally:
        assert lock.wait(20) == 0, lock.stderr.read()
    got = await memory.STORE.add(SPACE, [_item("e1", "عدد الموظفين 7", subject="متجر نفحة")])
    _wait_for(lambda: _count(pg, "memories", _mine(pg)) == 1, 10)
    assert got["e1"]["id"] == "e1"
    assert _count(pg, "memories", _mine(pg)) == 1


# ------------------------------------------------------------------ runs: resume after partial failure
async def test_a_resumed_run_does_not_extract_again_and_repairs_the_index(use_pg, monkeypatch):
    pg = use_pg
    llm = ExtractLLM([FACT])
    real = mh.PostgrestBackend.put_edges

    async def broken(self, space, edges):
        raise httpx.ConnectError("db gone")
    monkeypatch.setattr(mh.PostgrestBackend, "put_edges", broken)
    res = await memory.extract_and_save(llm, SPACE, "run-1", GOAL, "الخطة...", [])
    assert len(res["saved"]) == 2 and res["resumed"] is False
    assert res["graph"]["verified"]["ok"] is False  # stored, not fully indexed: not reported as indexed
    stored = _count(pg, "memories", _mine(pg))
    assert stored == 2

    monkeypatch.setattr(mh.PostgrestBackend, "put_edges", real)
    llm2 = ExtractLLM([{**FACT, "content": "الميزانية المخصصة للتسويق خمسة آلاف"}], summary="صياغة أخرى للملخص")
    res2 = await memory.extract_and_save(llm2, SPACE, "run-1", GOAL, "الخطة...", [])
    assert res2["resumed"] is True and llm2.calls == 0  # the model is not asked again
    assert {i["id"] for i in res2["saved"]} == {i["id"] for i in res["saved"]}
    assert _count(pg, "memories", _mine(pg)) == stored
    assert res2["graph"]["verified"]["ok"] is True, res2["graph"]


async def test_the_same_fact_from_a_later_run_is_reaffirmed_not_duplicated(use_pg):
    pg = use_pg
    r1 = await memory.extract_and_save(ExtractLLM([FACT]), SPACE, "run-1", GOAL, "...", [])
    existing = await memory.STORE.list(SPACE)
    r2 = await memory.extract_and_save(ExtractLLM([FACT], summary="ملخص آخر"), SPACE, "run-2", GOAL, "...", existing)
    fact_id = next(i["id"] for i in r1["saved"] if i["kind"] == "project")
    assert [x["id"] for x in r2["reaffirmed"]] == [fact_id]
    assert _count(pg, "memories", _mine(pg) + " and kind = 'project'") == 1
    assert _count(pg, "memories", _mine(pg) + " and kind = 'task'") == 2  # two runs, two summaries


async def test_concurrent_runs_with_the_same_fact_store_it_once(use_pg):
    pg = use_pg
    runs = await asyncio.gather(*(memory.extract_and_save(ExtractLLM([FACT], summary=f"ملخص {n}"), SPACE, f"run-{n}",
                                                          GOAL, "...", []) for n in range(6)))
    assert _count(pg, "memories", _mine(pg) + " and kind = 'project'") == 1
    assert sum(1 for r in runs for i in r["saved"] if i["kind"] == "project") == 1
    assert sum(len(r["reaffirmed"]) for r in runs) == 5


async def test_one_extraction_never_stores_the_same_wording_twice(use_pg):
    """Production 2026-11-25 (run 6e07e45b): the task summary and a decision had identical text."""
    pg = use_pg
    same = "اعتماد الخطة الأولى للإطلاق"
    res = await memory.extract_and_save(ExtractLLM([{"kind": "decision", "nature": "user_stated", "subject": None,
                                                     "content": same, "evidence": same}], summary=same),
                                        SPACE, "run-1", "قررت " + same, "...", [])
    assert [(i["kind"], i["nature"]) for i in res["saved"]] == [("decision", "user_stated")]
    assert _count(pg, "memories", _mine(pg)) == 1


# ------------------------------------------------------------------ edits and lifecycle
async def test_edit_updates_identity_and_refuses_to_duplicate_another_item(use_pg):
    pg = use_pg
    await memory.STORE.add(SPACE, [_item("f1", "المورد الرئيسي شركة الريف", nature="user_confirmed"),
                                   _item("f2", "المورد البديل شركة السهل", nature="user_confirmed")])
    with pytest.raises(memory.MemoryDuplicate):
        await memory.STORE.update(SPACE, "f2", {"content": "المورد الرئيسي شركة الريف", "nature": "user_confirmed"})
    assert pg.psql("select content from public.memories where id = 'f2'") == "المورد البديل شركة السهل"
    item = await memory.STORE.update(SPACE, "f2", {"content": "المورد البديل شركة الجبل", "nature": "user_confirmed"})
    assert item["content"] == "المورد البديل شركة الجبل"
    key = memory.identity(_item("x", "المورد البديل شركة الجبل", nature="user_confirmed"))
    assert pg.psql("select content_key from public.memories where id = 'f2'") == key
    sha = pg.psql(f"select content_sha from public.memory_vectors where item_id = 'f2'")
    assert sha == mh._sha(mh.item_text(item))  # the vector follows the edit


async def test_a_superseded_fact_releases_its_identity(use_pg):
    pg = use_pg
    sh = memory.space_hash(SPACE)
    await memory.STORE.add(SPACE, [_item("g1", "السعر 20 ريال", subject="منتج أ")])
    await memory.STORE.add(SPACE, [_item("g2", "السعر 25 ريال", subject="منتج أ")])
    assert await mh.HYBRID.supersede(sh, ["g1"], "g2")
    assert pg.psql("select status || '|' || coalesce(content_key, 'null') from public.memories where id = 'g1'") == \
        "superseded|null"
    got = await memory.STORE.add(SPACE, [_item("g3", "السعر 20 ريال", subject="منتج أ")])  # the old price again
    assert got == {"g3": {"id": "g3", "inserted": True}}


# ------------------------------------------------------------------ graph / vector consistency
async def test_graph_and_vectors_match_the_stored_rows(use_pg):
    pg = use_pg
    sh = memory.space_hash(SPACE)
    res = await memory.extract_and_save(ExtractLLM([FACT]), SPACE, "run-1", GOAL, "...", [])
    ver = res["graph"]["verified"]
    assert ver["ok"] is True and ver["vectors"] == ver["items"] == 2, ver
    assert _count(pg, "memory_vectors", f"space = '{sh}'") == _count(pg, "memories", _mine(pg))
    # every entity endpoint of an item's edges exists; no vector without its row
    assert _count(pg, "memory_edges e", f"e.space = '{sh}' and ((e.src_kind = 'entity' and not exists (select 1 from "
                  "public.memory_entities x where x.id = e.src)) or (e.dst_kind = 'entity' and not exists (select 1 "
                  "from public.memory_entities x where x.id = e.dst)))") == 0
    assert _count(pg, "memory_vectors v", "not exists (select 1 from public.memories m where m.id = v.item_id)") == 0
    # a vector of stale text is detected and repaired by backfill
    pg.psql(f"update public.memory_vectors set content_sha = 'stale' where space = '{sh}'")
    assert (await mh.HYBRID.verify(sh, await memory.STORE.list(SPACE)))["ok"] is False
    out = await mh.backfill(sh)
    r = out["result"][sh[:12]]
    assert r["before"]["ok"] is False and r["after"]["ok"] is True, r


# ------------------------------------------------------------------ without 005
async def test_without_005_a_retry_still_cannot_duplicate(use_pg):
    pg = use_pg
    pg.migrate("005_memory_idempotency.down.sql")
    try:
        _wait_rpc(pg, 404)
        batch = [_item("h1", "حقيقة قبل 005")]
        assert await memory.STORE.add(SPACE, [dict(i) for i in batch]) == {"h1": {"id": "h1", "inserted": True}}
        assert memory.STORE.idempotent is False
        assert await memory.STORE.add(SPACE, [dict(i) for i in batch]) == {"h1": {"id": "h1", "inserted": False}}
        assert _count(pg, "memories", _mine(pg)) == 1
    finally:
        pg.migrate("005_memory_idempotency.sql")
        _wait_rpc(pg, 200)
        memory.STORE.idempotent = None
