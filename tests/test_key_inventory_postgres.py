"""PR #504 review round 2, HIGH 2: the key inventory and migration read Postgres (through PostgREST) completely,
or fail closed. Real Postgres + PostgREST 12.2.3 (tests/pg_stack.py) with db-max-rows set BELOW the page size the
code asks for, so every response is capped by the server exactly as a production gateway may do.

Each path (Telegram state, effects ledger) is tested on its own:
- more rows than max-rows, the only legacy row sorted last (on the last page, never the first);
- the inventory finds it, the migration reaches it and re-seals it (Telegram), and every key is read exactly once
  (compared with the database's own list);
- a corrupted read (a row dropped from a page, a page skipped with consistent headers, a missing Content-Range, an
  early empty page, a duplicated row): the inventory reports incomplete_read as a blocker, --close-check --attest
  writes no certificate, and the migration writes nothing.
The receipt (`read`) records rows, pages and the largest page actually served.
"""
import asyncio
import json
import os
import urllib.parse

import pytest

from app import effects, key_migration, store, tg_state
from app import key_authority as ka
from tests import pg_stack
from tests.test_key_authority import _legacy, _window, kms  # noqa: F401 (kms is a fixture)

PG_BIN, REST_BIN = pg_stack.binaries()
if not (PG_BIN and REST_BIN):
    if os.environ.get("AGOS_REQUIRE_PG_IT") == "1":
        raise RuntimeError("AGOS_REQUIRE_PG_IT=1 but Postgres/PostgREST binaries were not found")
    pytest.skip("Postgres/PostgREST binaries not available", allow_module_level=True)

MAX_ROWS = 50   # PostgREST db-max-rows
N_FILL = 236    # filler rows; + 1 legacy row = 237 rows = 5 pages of at most 50
LEGACY_TG = "zz:pending:legacy"     # sorts after every filler key: last page
LEGACY_FX = "zz-effect-legacy"


@pytest.fixture(scope="module")
def pg(tmp_path_factory):
    s = pg_stack.Stack(str(tmp_path_factory.mktemp("pgkeys")), max_rows=MAX_ROWS)
    s.init()
    s.migrate("003_telegram_state.sql")
    s.migrate("006_run_effects.sql")
    s.migrate("007_key_inventory_snapshot.sql")
    s.start_rest()
    yield s
    s.stop()


@pytest.fixture
def db(pg, kms, monkeypatch):  # noqa: F811
    _window(monkeypatch, True)
    monkeypatch.setattr(store, "URL", pg.url)
    monkeypatch.setattr(store, "KEY", pg.key)
    pg.psql("delete from public.telegram_state; delete from public.run_effects")
    pg.fault = None
    tg_state.reset()
    effects.reset()
    os.remove(ka.closure_path())  # before a migration: nothing attested
    yield pg
    pg.fault = None
    tg_state.reset()
    effects.reset()


def _sq(v: str) -> str:
    return "'" + v.replace("'", "''") + "'"


def _legacy_tg_token(key: str, obj) -> str:
    import base64
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    n = os.urandom(12)
    ct = AESGCM(_legacy(tg_state.KEY_INFO)).encrypt(n, json.dumps(obj).encode(), key.encode())
    return "v1:" + base64.b64encode(n + ct).decode()


def _fill_tg(pg) -> None:
    pg.psql("insert into public.telegram_state (key, kind, status, rev) select 'upd:bot1:' || lpad(i::text, 6, '0'), "
            f"'update', 'done', 'r' from generate_series(1, {N_FILL - 3}) i")
    for i in range(3):  # a few rows sealed under the current key, spread over the pages
        k = f"pending:{i}:cur"
        pg.psql(f"insert into public.telegram_state (key, kind, status, rev, sealed) values ({_sq(k)}, 'pending', "
                f"'open', 'r', {_sq(tg_state.seal({'a': i}, k))})")
    pg.psql(f"insert into public.telegram_state (key, kind, status, rev, sealed) values ({_sq(LEGACY_TG)}, "
            f"'pending', 'open', 'rev-legacy', {_sq(_legacy_tg_token(LEGACY_TG, {'answers': 'kept'}))})")
    assert pg.psql("select count(*) from public.telegram_state") == str(N_FILL + 1)


def _fill_fx(pg) -> None:
    cur = effects._key_id(ka.domain_key(effects.MAC_INFO))
    old = effects._key_id(_legacy(effects.MAC_INFO))
    pg.psql("insert into public.run_effects (key, chain, run_id, tool, side_effect, status, in_fields) select "
            "'fx-' || lpad(i::text, 6, '0'), 'c', 'r', 't', 'external', 'done', "
            f"jsonb_build_object('__key', {_sq(cur)}) from generate_series(1, {N_FILL}) i")
    pg.psql("insert into public.run_effects (key, chain, run_id, tool, side_effect, status, in_fields) values "
            f"({_sq(LEGACY_FX)}, 'c', 'r', 't', 'external', 'done', jsonb_build_object('__key', {_sq(old)}))")
    assert pg.psql("select count(*) from public.run_effects") == str(N_FILL + 1)


def _db_keys(pg, table) -> list[str]:
    return json.loads(pg.psql(f"select coalesce(json_agg(key order by key), '[]') from public.{table}"))


def _db_fingerprint(pg, table) -> str:
    return json.loads(pg.psql(f"select public.agos_scan_fingerprint('{table}')"))["digest"]


def test_max_rows_really_caps_a_single_request(db):
    """Precondition, not assumed: the server returns at most MAX_ROWS rows whatever limit is asked (the old code's
    limit=100000 would have read 50 of 237 rows and not noticed)."""
    _fill_tg(db)
    r = db.get("telegram_state", "select=key&limit=100000")
    assert r.status_code == 200 and len(r.json()) == MAX_ROWS


# ------------------------------------------------------------------ Telegram state
def test_tg_inventory_reads_every_page_and_finds_the_legacy_row_on_the_last(db):
    _fill_tg(db)
    rows, read = asyncio.run(tg_state.PostgRESTBackend(db.url, db.key).scan("key"))
    keys = [r["key"] for r in rows]
    assert sorted(keys) == _db_keys(db, "telegram_state") and len(set(keys)) == len(keys) == N_FILL + 1
    assert keys[-1] == LEGACY_TG  # the last page
    assert {k: read[k] for k in ("rows", "pages", "largest_page", "requested_page", "complete", "consistent")} == {
        "rows": N_FILL + 1, "pages": 5, "largest_page": MAX_ROWS, "requested_page": tg_state.SCAN_PAGE,
        "complete": True, "consistent": True}
    assert read["fingerprint"] == _db_fingerprint(db, "telegram_state")
    inv = key_migration.inventory()
    p = inv["tg_state"]["postgres"]
    assert p["legacy_active"] == 1 and p["current"] == 3 and p["read"]["rows"] == N_FILL + 1
    assert any("tg_state.postgres: 1 active legacy" in b for b in inv["blocking"])
    print("RECEIPT tg_state inventory:", json.dumps({"max_rows": MAX_ROWS, "read": p["read"],
                                                      "legacy_active": p["legacy_active"]}))


def test_tg_migration_reaches_the_last_page_and_reseals(db, monkeypatch):
    _fill_tg(db)
    before = db.psql(f"select sealed from public.telegram_state where key = {_sq(LEGACY_TG)}")
    res = asyncio.run(tg_state.migrate_keys())
    assert res["store"] == "postgres" and res["resealed"] == 1 and res["raced"] == 0 and "error" not in res
    assert res["read"]["rows"] == N_FILL + 1 and res["read"]["pages"] == 5
    after = db.psql(f"select sealed || '|' || rev from public.telegram_state where key = {_sq(LEGACY_TG)}")
    assert after.split("|")[0] != before and after.split("|")[1] == "rev-legacy"  # re-sealed, rev kept
    assert asyncio.run(tg_state.migrate_keys())["resealed"] == 0  # idempotent
    inv = key_migration.inventory()
    assert inv["tg_state"]["postgres"]["legacy_active"] == 0 and inv["tg_state"]["postgres"]["current"] == 4
    # and readable with the window closed (no KEK)
    tok = after.split("|")[0]
    chk = key_migration.close_check(attest=True, ack_effects=False)  # every page read, nothing legacy left
    assert chk["safe_to_close"] is True and os.path.exists(ka.closure_path())
    _window(monkeypatch, False)
    assert ka.legacy_subkey(tg_state.KEY_INFO) is None
    assert tg_state.unseal(tok, LEGACY_TG) == {"answers": "kept"}
    print("RECEIPT tg_state migration:", json.dumps({"max_rows": MAX_ROWS, "read": res["read"],
                                                      "resealed": res["resealed"]}))


def _page_fault(table, kind, at_page=2):
    """A proxy fault on the `at_page`-th page request (order=...) of `table`."""
    state = {"pages": 0}

    def fault(method, path, r):
        h = dict(r.headers)
        if method != "GET" or not path.startswith(f"/{table}?") or "order=" not in path:
            return r.status_code, h, r.content
        state["pages"] += 1
        if state["pages"] != at_page:
            return r.status_code, h, r.content
        body = r.json()
        if kind == "drop_row":  # one row missing, headers unchanged
            return r.status_code, h, json.dumps(body[:-1]).encode()
        if kind == "no_range":
            h.pop("content-range", None)
            return r.status_code, h, r.content
        if kind == "early_end":  # an empty 200 claiming nothing remains
            h["content-range"] = "*/0"
            return 200, h, b"[]"
        if kind == "duplicate":  # one row replaced by a repeat of another: same count, one row lost
            body[len(body) // 2] = body[0]
            return r.status_code, h, json.dumps(body).encode()
        if kind == "skip_page":  # a whole page skipped, the headers made consistent with what is returned
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
            last = q.get("key", ["gt."])[0][3:]
            import httpx
            rest = httpx.get(f"http://127.0.0.1:{STACK['pg'].rest_port}/{table}", params={
                "select": q["select"][0], "order": "key.asc", "key": f"gt.{last}", "offset": str(len(body)),
                "limit": str(MAX_ROWS)}, headers={"Authorization": f"Bearer {STACK['pg'].key}",
                                                  "Prefer": "count=exact"})
            got = rest.json()
            remaining = int(rest.headers["content-range"].split("/")[1]) - len(body)
            h["content-range"] = f"0-{len(got) - 1}/{remaining}" if got else f"*/{remaining}"
            return 200, h, json.dumps(got).encode()
        raise AssertionError(kind)
    return fault


STACK = {}
FAULTS = ["drop_row", "skip_page", "no_range", "early_end", "duplicate"]


@pytest.mark.parametrize("kind", FAULTS)
def test_tg_incomplete_read_blocks_closure_and_migration_writes_nothing(db, kind):
    STACK["pg"] = db
    _fill_tg(db)
    first = "aa:pending:legacy"  # a second legacy row on the FIRST page: a partial migration would write it
    db.psql(f"insert into public.telegram_state (key, kind, status, rev, sealed, created_at) values ({_sq(first)}, "
            f"'pending', 'open', 'r', {_sq(_legacy_tg_token(first, {'x': 1}))}, now() - interval '1 day')")
    snapshot = db.psql("select md5(string_agg(key || coalesce(sealed, '') || rev, ',' order by key)) "
                       "from public.telegram_state")
    db.fault = _page_fault("telegram_state", kind)
    inv = key_migration.inventory()
    assert "incomplete_read" in inv["tg_state"]["postgres"]["error"], inv["tg_state"]
    assert any(b.startswith("tg_state.postgres: incomplete_read") for b in inv["blocking"])
    db.fault = _page_fault("telegram_state", kind)
    chk = key_migration.close_check(attest=True, ack_effects=True)
    assert chk["safe_to_close"] is False and not os.path.exists(ka.closure_path())
    db.fault = _page_fault("telegram_state", kind)
    res = asyncio.run(tg_state.migrate_keys())
    assert res["resealed"] == 0 and res["error"].startswith("incomplete_read")
    assert db.psql("select md5(string_agg(key || coalesce(sealed, '') || rev, ',' order by key)) "
                   "from public.telegram_state") == snapshot  # nothing written
    print(f"RECEIPT tg_state fault={kind}:", json.dumps({"error": res["error"], "closure_written": False}))


def test_tg_write_during_the_read_is_incomplete(db):
    """A row inserted between the first count and the last one (the app was not stopped)."""
    _fill_tg(db)
    state = {"n": 0}

    def fault(method, path, r):
        if method == "GET" and path.startswith("/telegram_state?") and "order=" in path:
            state["n"] += 1
            if state["n"] == 3:
                db.psql("insert into public.telegram_state (key, kind, status, rev) values "
                        "('aaa:late', 'update', 'done', 'r')")
        return r.status_code, dict(r.headers), r.content
    db.fault = fault
    inv = key_migration.inventory()
    assert "incomplete_read" in inv["tg_state"]["postgres"]["error"] and inv["safe_to_close"] is False


# ------------------------------------------------------------------ effects ledger
def test_fx_inventory_reads_every_page_and_finds_the_legacy_row_on_the_last(db):
    _fill_fx(db)
    inv = key_migration.inventory()
    e = inv["effects"]
    assert e["postgres"] == "ok" and e["rows"] == N_FILL + 1 and e["current"] == N_FILL
    assert e["legacy_done_replay_conflict"] == [LEGACY_FX]  # found on the last page
    rd = e["postgres_read"]
    assert {k: rd[k] for k in ("rows", "pages", "largest_page", "requested_page", "complete", "consistent")} == {
        "rows": N_FILL + 1, "pages": 5, "largest_page": MAX_ROWS, "requested_page": effects.SCAN_PAGE,
        "complete": True, "consistent": True}
    assert rd["fingerprint"] == _db_fingerprint(db, "run_effects")
    assert key_migration.close_check(attest=True, ack_effects=False)["safe_to_close"] is False
    assert not os.path.exists(ka.closure_path())
    # the same read, key by key, against the database's own list
    async def req(params, prefer):
        return await effects._PG._req("GET", params, prefer=prefer)
    async def fp():
        import httpx
        async with httpx.AsyncClient() as c:
            return await c.get(f"{db.url}/rest/v1/rpc/agos_scan_fingerprint", params={"p_table": "run_effects"},
                               headers=effects._PG._h())
    rows, _ = asyncio.run(ka.pgrest_scan(req, "key", page=effects.SCAN_PAGE, fingerprint=fp, table="run_effects"))
    keys = [r["key"] for r in rows]
    assert keys == _db_keys(db, "run_effects") and len(set(keys)) == N_FILL + 1
    chk = key_migration.close_check(attest=True, ack_effects=True)  # acknowledged: only now
    assert chk["safe_to_close"] is True and os.path.exists(ka.closure_path())
    print("RECEIPT effects inventory:", json.dumps({"max_rows": MAX_ROWS, "read": e["postgres_read"],
                                                     "legacy_done_replay_conflict": len(
                                                         e["legacy_done_replay_conflict"])}))


@pytest.mark.parametrize("kind", FAULTS)
def test_fx_incomplete_read_blocks_closure(db, kind):
    STACK["pg"] = db
    _fill_fx(db)
    db.fault = _page_fault("run_effects", kind)
    inv = key_migration.inventory(ack_effects=True)
    assert inv["effects"]["postgres"] == "incomplete", inv["effects"]
    assert inv["effects"]["legacy_done_replay_conflict"] == []  # rows of a partial read are not counted
    assert any(b.startswith("effects.postgres: incomplete_read") for b in inv["blocking"])
    db.fault = _page_fault("run_effects", kind)
    chk = key_migration.close_check(attest=True, ack_effects=True)
    assert chk["safe_to_close"] is False and not os.path.exists(ka.closure_path())
    print(f"RECEIPT effects fault={kind}:", json.dumps({"error": inv["effects"]["postgres_error"],
                                                        "closure_written": False}))


def test_keys_with_reserved_characters_page_correctly(db):
    """The keyset cursor is sent as key=gt.<key>: keys holding PostgREST-reserved characters still page exactly
    (or the read fails closed: it never silently skips)."""
    for i in range(120):
        k = f"pending:{i:04d}:a,b.c(d)\"e'f"
        db.psql(f"insert into public.telegram_state (key, kind, status, rev) values ({_sq(k)}, 'pending', 'o', 'r')")
    try:
        rows, read = asyncio.run(tg_state.PostgRESTBackend(db.url, db.key).scan("key"))
    except ka.IncompleteRead as e:
        pytest.fail(f"reserved characters broke the cursor (failed closed): {e}")
    assert sorted(r["key"] for r in rows) == _db_keys(db, "telegram_state") and read["pages"] == 3


# ------------------------------------------------------------------ PR #504 review round 3, HIGH: consistency
# Counting rows before and after a paged read does not prove the rows read are one consistent state: a row already
# read can be rewritten (count unchanged), or a row not yet read deleted while a row is inserted behind the cursor
# (count unchanged). Each test below performs that write between two pages, through an independent writer (psql,
# its own connection, as another app instance would), and requires the inventory to fail closed: incomplete_read,
# a blocker, no closure certificate, and the migration writes nothing.
def _between_pages(table, write, at_page=3):
    state = {"n": 0}

    def fault(method, path, r):
        if method == "GET" and path.startswith(f"/{table}?") and "order=" in path:
            state["n"] += 1
            if state["n"] == at_page:
                write()
        return r.status_code, dict(r.headers), r.content
    return fault, state


def _tg_snapshot(pg) -> str:
    return pg.psql("select md5(string_agg(key || coalesce(sealed, '') || rev, ',' order by key)) "
                   "from public.telegram_state")


def _rewrite_read_row_to_legacy(pg):
    """An independent writer re-seals a row the scan already read (page 1) under the legacy key: same count."""
    k = "pending:0:cur"
    pg.psql(f"update public.telegram_state set sealed = {_sq(_legacy_tg_token(k, {'late': 1}))} "
            f"where key = {_sq(k)}")


def _balanced_delete_insert(pg):
    """One row not yet read is deleted, one legacy row inserted before the cursor (already passed): same count."""
    k = "aaa:pending:late-legacy"
    pg.psql("begin; delete from public.telegram_state where key = (select max(key) from public.telegram_state "
            f"where key like 'upd:%'); insert into public.telegram_state (key, kind, status, rev, sealed) values "
            f"({_sq(k)}, 'pending', 'open', 'r', {_sq(_legacy_tg_token(k, {'late': 1}))}); commit;")


@pytest.mark.parametrize("write", [_rewrite_read_row_to_legacy, _balanced_delete_insert])
def test_tg_same_count_write_during_the_read_blocks_closure(db, write):
    _fill_tg(db)
    asyncio.run(tg_state.migrate_keys())  # nothing legacy left: without the write the window could close
    assert key_migration.inventory()["safe_to_close"] is True
    fault, st = _between_pages("telegram_state", lambda: write(db))
    db.fault = fault
    chk = key_migration.close_check(attest=True, ack_effects=True)
    assert st["n"] >= 3, "the write really happened between two pages"
    assert chk["safe_to_close"] is False and not os.path.exists(ka.closure_path()), chk
    assert any("tg_state.postgres: incomplete_read" in b and "consistent" in b for b in chk["blocking"]), chk
    # the write is real and the next inventory, with no concurrent writer, sees it as legacy (not a false alarm)
    db.fault = None
    inv = key_migration.inventory()
    assert inv["tg_state"]["postgres"]["legacy_active"] == 1 and inv["safe_to_close"] is False
    print(f"RECEIPT same-count write {write.__name__}:", json.dumps({"blocking": chk["blocking"],
                                                                    "closure_written": False}))


def test_tg_same_count_write_makes_the_migration_write_nothing(db):
    _fill_tg(db)
    before = _tg_snapshot(db)
    fault, _ = _between_pages("telegram_state", lambda: db.psql(
        "update public.telegram_state set rev = 'r2' where key = 'pending:1:cur'"))
    db.fault = fault
    res = asyncio.run(tg_state.migrate_keys())
    assert res["resealed"] == 0 and res["error"].startswith("incomplete_read"), res
    db.fault = None
    after = _tg_snapshot(db)
    db.psql("update public.telegram_state set rev = 'r' where key = 'pending:1:cur'")
    assert _tg_snapshot(db) == before and after != before  # only the independent writer's own change happened


def test_fx_row_rewritten_during_the_read_blocks_closure(db):
    """Effects ledger: a done row already read is re-keyed under the legacy MAC key by an independent writer."""
    _fill_fx(db)
    db.psql(f"delete from public.run_effects where key = {_sq(LEGACY_FX)}")
    db.psql("insert into public.run_effects (key, chain, run_id, tool, side_effect, status, in_fields) select "
            "'zz-pad', chain, run_id, tool, side_effect, status, in_fields from public.run_effects limit 1")
    assert key_migration.inventory(ack_effects=False)["safe_to_close"] is True
    old = effects._key_id(_legacy(effects.MAC_INFO))
    fault, _ = _between_pages("run_effects", lambda: db.psql(
        f"update public.run_effects set in_fields = jsonb_build_object('__key', {_sq(old)}) where key = 'fx-000001'"))
    db.fault = fault
    chk = key_migration.close_check(attest=True, ack_effects=False)
    assert chk["safe_to_close"] is False and not os.path.exists(ka.closure_path()), chk
    assert any(b.startswith("effects.postgres: incomplete_read") for b in chk["blocking"]), chk


def test_certificate_names_the_table_states_it_was_computed_from(db):
    _fill_tg(db)
    asyncio.run(tg_state.migrate_keys())
    chk = key_migration.close_check(attest=True, ack_effects=True)
    assert chk["safe_to_close"] is True
    with open(ka.closure_path()) as f:
        cert = json.load(f)
    pr = cert["summary"]["postgres_reads"]
    assert pr["telegram_state"] == {"rows": N_FILL + 1, "fingerprint": _db_fingerprint(db, "telegram_state"),
                                    "consistent": True}
    assert pr["run_effects"]["fingerprint"] == _db_fingerprint(db, "run_effects") and pr["run_effects"]["rows"] == 0
    assert ka.closure_status() == (True, "attested")  # signed by the integrity authority, verifies
    print("RECEIPT closure certificate postgres_reads:", json.dumps(pr))


def test_non_ascii_keys_fingerprint_matches_the_server(db):
    """The client orders keys by UTF-8 bytes, the server by COLLATE "C": the same order for any text."""
    for k in ("pending:ب:1", "pending:a:2", "pending:Z:3", "pending:é:4", "pending:\U0001F600:5", "pending:ا:6"):
        db.psql(f"insert into public.telegram_state (key, kind, status, rev) values ({_sq(k)}, 'pending', 'o', 'r')")
    rows, read = asyncio.run(tg_state.PostgRESTBackend(db.url, db.key).scan("key"))
    assert read["consistent"] is True and read["fingerprint"] == _db_fingerprint(db, "telegram_state")


def test_tampered_fingerprint_answer_fails_closed(db):
    _fill_tg(db)

    def fault(method, path, r):
        if "/rpc/agos_scan_fingerprint" in path:
            d = r.json()
            d["digest"] = "0" * 64
            return r.status_code, dict(r.headers), json.dumps(d).encode()
        return r.status_code, dict(r.headers), r.content
    db.fault = fault
    chk = key_migration.close_check(attest=True, ack_effects=True)
    assert chk["safe_to_close"] is False and not os.path.exists(ka.closure_path())
    assert any("tg_state.postgres: incomplete_read: not a consistent read" in b for b in chk["blocking"]), chk


def test_unknown_table_is_refused_by_the_function(db):
    assert db.psql("select public.agos_scan_fingerprint('runs') is null") == "t"
    assert db.psql("select public.agos_scan_fingerprint('telegram_state; drop table runs') is null") == "t"


def test_function_execute_is_service_role_only(db):
    for fn in ("public.agos_scan_fingerprint(text)", "public.agos_row_digest(public.telegram_state)",
               "public.agos_row_digest(public.run_effects)"):
        assert db.psql(f"select has_function_privilege('service_role', '{fn}', 'execute')") == "t"
        assert db.psql(f"select has_function_privilege('anon', '{fn}', 'execute')") == "f"
    import httpx
    r = httpx.get(f"{db.url}/rest/v1/rpc/agos_scan_fingerprint", params={"p_table": "telegram_state"})
    assert r.status_code in (401, 403), r.status_code  # anon (no key): refused


def test_interrupted_read_blocks_then_a_rerun_recovers(db):
    """PostgREST dies in the middle of the read: a blocker, nothing written, no lock or state left behind; once it
    is back the same inventory completes."""
    _fill_tg(db)
    asyncio.run(tg_state.migrate_keys())
    before = _tg_snapshot(db)
    fault, _ = _between_pages("telegram_state", lambda: db.rest.kill(), at_page=2)
    db.fault = fault
    try:
        chk = key_migration.close_check(attest=True, ack_effects=True)
    finally:
        db.fault = None
        db.rest.wait()
        db.start_rest()
    assert chk["safe_to_close"] is False and not os.path.exists(ka.closure_path()), chk
    assert any(b.startswith("tg_state.postgres:") for b in chk["blocking"]), chk
    assert _tg_snapshot(db) == before
    tg_state.reset()
    effects.reset()
    chk = key_migration.close_check(attest=True, ack_effects=True)
    assert chk["safe_to_close"] is True and os.path.exists(ka.closure_path())


def test_without_007_the_inventory_fails_closed_and_never_falls_back_to_counting(db):
    _fill_tg(db)
    asyncio.run(tg_state.migrate_keys())
    db.migrate("007_key_inventory_snapshot.down.sql")
    db.migrate("007_key_inventory_snapshot.down.sql")  # the rollback is idempotent
    try:
        db.wait_schema_settled()
        tg_state.reset()
        effects.reset()
        chk = key_migration.close_check(attest=True, ack_effects=True)
        assert chk["safe_to_close"] is False and not os.path.exists(ka.closure_path())
        assert any("no consistency fingerprint" in b for b in chk["blocking"]), chk
    finally:
        db.migrate("007_key_inventory_snapshot.sql")
        db.migrate("007_key_inventory_snapshot.sql")  # idempotent
        db.wait_schema_settled()
    tg_state.reset()
    effects.reset()
    assert key_migration.close_check(attest=True, ack_effects=True)["safe_to_close"] is True


# ------------------------------------------------------------------ independent review of 75b84c2f (F1-F3)
def _page_status_fault(table, at_page=2, status=404, code="PGRST205"):
    """A fault on the Nth page GET of `table` only (the fingerprint succeeded: the table exists)."""
    st = {"n": 0}

    def fault(method, path, r):
        if method == "GET" and path.startswith(f"/{table}?") and "order=" in path:
            st["n"] += 1
            if st["n"] == at_page:
                return status, {"content-type": "application/json"}, json.dumps(
                    {"code": code, "message": "Could not find the table in the schema cache"}).encode()
        return r.status_code, dict(r.headers), r.content
    return fault, st


def test_review_f1_tg_404_mid_scan_is_a_blocker(db):
    """F1 (HIGH): a 404 on page 2 (gateway, schema-cache reload) used to become "missing" (not a blocker): the rows
    of page 1, a legacy row among them, were dropped and a certificate was signed. Now: incomplete, no certificate."""
    _fill_tg(db)
    asyncio.run(tg_state.migrate_keys())
    k = "aaa:pending:legacy"  # sorts first: on page 1, the page that was read before the fault
    db.psql(f"insert into public.telegram_state (key, kind, status, rev, sealed) values ({_sq(k)}, 'pending', "
            f"'open', 'r', {_sq(_legacy_tg_token(k, {'x': 1}))})")
    assert key_migration.inventory()["safe_to_close"] is False
    db.fault, st = _page_status_fault("telegram_state")
    chk = key_migration.close_check(attest=True, ack_effects=True)
    db.fault = None
    assert st["n"] >= 2
    assert chk["safe_to_close"] is False and not os.path.exists(ka.closure_path()), "FAIL-OPEN: certificate issued"
    assert any("tg_state.postgres" in b and "incomplete_read" in b for b in chk["blocking"]), chk["blocking"]


def test_review_f1_fx_404_mid_scan_is_a_blocker(db):
    _fill_fx(db)
    old = effects._key_id(_legacy(effects.MAC_INFO))
    db.psql("update public.run_effects set status='started', in_fields = jsonb_build_object('__key', "
            f"{_sq(old)}) where key = 'fx-000001'")
    assert key_migration.inventory(ack_effects=True)["safe_to_close"] is False
    db.fault, st = _page_status_fault("run_effects")
    chk = key_migration.close_check(attest=True, ack_effects=True)
    db.fault = None
    assert st["n"] >= 2
    assert chk["safe_to_close"] is False and not os.path.exists(ka.closure_path()), "FAIL-OPEN: certificate issued"
    assert any("effects.postgres" in b for b in chk["blocking"]), chk["blocking"]


@pytest.mark.parametrize("status,code", [(404, "PGRST205"), (404, ""), (400, "42P01"), (401, ""), (503, "")])
def test_review_f1_any_page_failure_after_the_fingerprint_is_incomplete(db, status, code):
    _fill_tg(db)
    db.fault, _ = _page_status_fault("telegram_state", at_page=3, status=status, code=code)
    with pytest.raises(ka.IncompleteRead):
        asyncio.run(tg_state.PostgRESTBackend(db.url, db.key).scan("key"))
    db.fault = None


def test_review_f1_page_transport_error_is_incomplete():
    import httpx

    async def fp():
        return httpx.Response(200, json={"table": "t", "rows": 1, "digest": "0" * 64})

    async def req(params, prefer):
        raise httpx.ConnectError("reset")
    with pytest.raises(ka.IncompleteRead, match="page 1: ConnectError"):
        asyncio.run(ka.pgrest_scan(req, "key", fingerprint=fp, table="t"))

    async def fp_err():
        raise httpx.ReadTimeout("slow")
    with pytest.raises(ka.IncompleteRead, match="fingerprint: ReadTimeout"):
        asyncio.run(ka.pgrest_scan(req, "key", fingerprint=fp_err, table="t"))


def test_review_f1_missing_postgres_table_is_a_blocker(db):
    inv = key_migration.inventory()
    assert inv["safe_to_close"] is True  # empty tables: nothing blocks
    inv["tg_state"] = {"postgres": "missing", "sqlite": "absent"}
    assert any("tg_state.postgres: missing" in x for x in key_migration._blockers(inv, ack_effects=True))


@pytest.mark.parametrize("tmpl", ["p:{i:04d} ", "p:{i:04d}%2C&x=1+", "p:{i:04d}\\\\", "p:{i:04d}\u00a0z",
                                  "p:{i:04d}*", "p:{i:04d}\t", "{i:04d}", "p:{i:04d}\U0001f600"])
def test_review_reserved_characters_in_keys(db, tmpl):
    for i in range(120):
        k = tmpl.format(i=i)
        db.psql(f"insert into public.telegram_state (key, kind, status, rev) values ({_sq(k)}, 'pending', 'o', 'r')")
    rows, read = asyncio.run(tg_state.PostgRESTBackend(db.url, db.key).scan("key"))
    assert sorted(r["key"] for r in rows) == sorted(_db_keys(db, "telegram_state"))
    assert read["consistent"] is True and read["fingerprint"] == _db_fingerprint(db, "telegram_state")


def test_review_f2_fingerprint_is_a_constant_memory_chain(db):
    """F2: string_agg over every row is one datum (1 GB cap, ~8.4M rows): the window could never close on a large
    ledger. The function is now a row-by-row chain; the client mirrors it exactly."""
    src = db.psql("select prosrc from pg_proc where proname = 'agos_scan_fingerprint'")
    assert "string_agg" not in src and "for r in select" in src.lower()
    assert db.psql("select provolatile from pg_proc where proname = 'agos_scan_fingerprint'") == "s"  # STABLE
    _fill_fx(db)
    read = asyncio.run(effects.key_inventory())["postgres_read"]
    assert read["consistent"] is True and read["fingerprint"] == _db_fingerprint(db, "run_effects")
    assert _db_fingerprint(db, "telegram_state") == ka.rows_fingerprint([])  # empty table: h0 on both sides


def test_review_f3_007_applies_without_006_and_effects_then_fail_closed(tmp_path):
    s = pg_stack.Stack(str(tmp_path / "pg"), max_rows=MAX_ROWS)
    s.init()
    try:
        s.migrate("003_telegram_state.sql")
        s.migrate("007_key_inventory_snapshot.sql")  # used to fail: type public.run_effects does not exist
        assert s.psql("select count(*) from pg_proc where proname = 'agos_row_digest'") == "1"
        assert json.loads(s.psql("select public.agos_scan_fingerprint('telegram_state')"))["rows"] == 0
        with pytest.raises(RuntimeError, match="run_effects"):  # a call-time error: no proof (fail closed)
            s.psql("select public.agos_scan_fingerprint('run_effects')")
        s.migrate("006_run_effects.sql")
        s.migrate("007_key_inventory_snapshot.sql")  # applied again: idempotent, now with the run_effects digest
        assert s.psql("select count(*) from pg_proc where proname = 'agos_row_digest'") == "2"
        assert json.loads(s.psql("select public.agos_scan_fingerprint('run_effects')"))["rows"] == 0
        s.migrate("007_key_inventory_snapshot.down.sql")
        assert s.psql("select count(*) from pg_proc where proname in ('agos_row_digest', 'agos_scan_fingerprint')") \
            == "0"
    finally:
        s.stop()
