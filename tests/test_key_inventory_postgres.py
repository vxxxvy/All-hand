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
    assert read == {"rows": N_FILL + 1, "pages": 5, "largest_page": MAX_ROWS, "requested_page": tg_state.SCAN_PAGE,
                    "complete": True}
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
    assert e["postgres_read"] == {"rows": N_FILL + 1, "pages": 5, "largest_page": MAX_ROWS,
                                  "requested_page": effects.SCAN_PAGE, "complete": True}
    assert key_migration.close_check(attest=True, ack_effects=False)["safe_to_close"] is False
    assert not os.path.exists(ka.closure_path())
    # the same read, key by key, against the database's own list
    async def req(params, prefer):
        return await effects._PG._req("GET", params, prefer=prefer)
    rows, _ = asyncio.run(ka.pgrest_scan(req, "key", page=effects.SCAN_PAGE))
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
