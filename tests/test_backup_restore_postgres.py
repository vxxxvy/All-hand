"""Backup -> restore into an EMPTY PostgreSQL server -> fact-by-fact comparison, with the real scripts.

deploy/db-backup.sh (once) runs against a source server laid out like production (Supabase-style roles, schemas
`auth` and `extensions`, pgvector in `extensions`, `ALTER DATABASE ... SET search_path`, migrations 001-004, rows in
runs, memories, vectors, graph and telegram_state). deploy/restore-verify.sh restores the set into a second server
that has nothing but its superuser, and must find the manifest (taken in the dump's own snapshot) identical.

Failure cases prove the checks are real: a flipped byte, a set without roles (the production gap of 2026-12-01:
every GRANT to anon/authenticated/service_role failed), an existing database on the target, a backup made by the
old compose without the manifest, and writes running during the backup (the snapshot keeps dump and manifest equal).
"""
from __future__ import annotations

import os
import subprocess
import threading
import time
from pathlib import Path

import pytest

from tests import pg_stack

PG_BIN, REST_BIN = pg_stack.binaries()
if not PG_BIN:
    if os.environ.get("AGOS_REQUIRE_PG_IT") == "1":
        raise RuntimeError("AGOS_REQUIRE_PG_IT=1 but Postgres binaries were not found")
    pytest.skip("Postgres binaries not available", allow_module_level=True)

ROOT = Path(pg_stack.ROOT)
BACKUP = ROOT / "deploy" / "db-backup.sh"
VERIFY = ROOT / "deploy" / "restore-verify.sh"
VEC = "[" + ",".join(["0.01"] * 383 + ["1"]) + "]"


def _bare(work: Path) -> pg_stack.Stack:
    s = pg_stack.Stack(str(work))
    s.init_bare()
    return s


def _source(work: Path) -> pg_stack.Stack:
    s = _bare(work)
    if s.psql("select count(*) from pg_available_extensions where name = 'vector'", db="postgres") != "1":
        s.stop()
        if os.environ.get("AGOS_REQUIRE_PG_IT") == "1":
            raise RuntimeError("AGOS_REQUIRE_PG_IT=1 but pgvector is not installed")
        pytest.skip("pgvector not installed")
    s.psql("create database agos", db="postgres")
    # as db/init/00-roles.sh on the server
    s.psql("create schema extensions; create extension vector schema extensions;"
           "create extension pgcrypto schema extensions; create extension \"uuid-ossp\" schema extensions;"
           "create role anon nologin; create role authenticated nologin; create role service_role nologin bypassrls;"
           "create role authenticator login noinherit password 'FAKE-test-only-pw';"
           "grant anon, authenticated, service_role to authenticator;"
           "create schema auth; create table auth.users (id uuid primary key default extensions.gen_random_uuid(),"
           " email text, created_at timestamptz default now());"
           "create function auth.uid() returns uuid language sql stable as "
           "$$ select nullif(current_setting('request.jwt.claim.sub', true), '')::uuid $$;"
           "grant usage on schema auth to anon, authenticated, service_role;"
           "alter database agos set search_path = public, extensions;")
    for m in ("001_baseline.sql", "002_memory_provenance.sql", "003_telegram_state.sql", "004_memory_hybrid.sql"):
        s.migrate(m)
    s.psql("grant usage on schema public to service_role;")
    s.psql("insert into public.runs (id, goal, status, data) select 'r' || g, 'هدف ' || g, 'done', "
           "jsonb_build_object('n', g, 'ar', 'نص عربي') from generate_series(1, 40) g;"
           "insert into public.memories (id, space, kind, content, importance) select 'm' || g, 'sp', 'finding', "
           "'ذاكرة رقم ' || g, 3 from generate_series(1, 12) g;"
           f"insert into public.memory_vectors (item_id, space, model, embedding, content_sha) "
           f"select 'm' || g, 'sp', 'mini', '{VEC}', md5(g::text) from generate_series(1, 12) g;"
           "insert into public.memory_entities (id, space, type, name, norm) values ('e1', 'sp', 'org', 'وصلة', 'وصله');"
           "insert into public.memory_edges (id, space, src, src_kind, rel, dst, dst_kind, item_id) "
           "values ('x1', 'sp', 'e1', 'entity', 'mentioned_in', 'm1', 'item', 'm1');"
           "insert into public.telegram_state (key, kind, owner, status, rev) values ('pending:1', 'pending', 'o', 'open', 'r1');"
           "insert into auth.users (email) values ('owner@example.test');")
    return s


def _run(script: Path, env: dict, *args: str, timeout: int = 180) -> subprocess.CompletedProcess:
    return subprocess.run(["sh", str(script), *args], env=env, capture_output=True, text=True, timeout=timeout)


@pytest.fixture(scope="module")
def src(tmp_path_factory):
    s = _source(tmp_path_factory.mktemp("bk_src"))
    yield s
    s.stop()


@pytest.fixture
def backup(src, tmp_path):
    out, vault, pub = tmp_path / "db", tmp_path / "vault", tmp_path / "status"
    vault.mkdir(); pub.mkdir()
    (vault / "vault.json").write_text('{"v":1,"items":{"FAKE":"ciphertext-only"}}')
    env = {**src.env(), "BACKUP_DIR": str(out), "BACKUP_VAULT_DIR": str(vault), "BACKUP_PUBLISH_DIR": str(pub)}

    def make(**extra) -> tuple[subprocess.CompletedProcess, str]:
        r = _run(BACKUP, {**env, **extra}, "once")
        ts = (out / "STATUS").read_text().split()[1]
        return r, ts
    return {"dir": out, "pub": pub, "make": make, "env": env}


def _verify(target: pg_stack.Stack, d: Path, ts: str, receipts: Path) -> subprocess.CompletedProcess:
    env = {**target.env(), "RESTORE_RECEIPT_DIR": str(receipts)}
    return _run(VERIFY, env, str(d), ts)


def test_full_set_restores_into_an_empty_server_and_matches_fact_by_fact(src, backup, tmp_path):
    r, ts = backup["make"]()
    assert r.returncode == 0, r.stdout + r.stderr
    status = (backup["dir"] / "STATUS").read_text()
    assert status.startswith(f"OK {ts} ") and "manifest=yes" in status
    assert (backup["pub"] / "STATUS").read_text() == status
    d = backup["dir"]
    for f in (f"agos_{ts}.dump", f"roles_{ts}.sql", f"manifest_{ts}.tsv", f"vault_{ts}.tar", f"agos_{ts}.sha256"):
        assert (d / f).exists(), f
        assert (d / f).stat().st_mode & 0o077 == 0, f"{f} must be owner-only"
    roles = (d / f"roles_{ts}.sql").read_text()
    assert "CREATE ROLE service_role" in roles and "CREATE ROLE authenticator" in roles
    assert "SCRAM-SHA-256" not in roles and "FAKE-test-only-pw" not in roles  # --no-role-passwords
    manifest = (d / f"manifest_{ts}.tsv").read_text()
    assert "FAKE" not in manifest and "ذاكرة" not in manifest  # hashes and counts only, never row content
    assert "dbsetting\t*\tsearch_path=public, extensions" in manifest
    assert "extension\tvector\t" in manifest and "\textensions" in manifest
    assert any(line.startswith("rows\tpublic.memory_vectors\t12\t") for line in manifest.splitlines())

    target = _bare(tmp_path / "target")
    try:
        v = _verify(target, d, ts, tmp_path / "receipts")
        assert v.returncode == 0, v.stdout + v.stderr
        assert "RESULT OK" in v.stdout and "## manifest: identical" in v.stdout
        receipt = next((tmp_path / "receipts").glob(f"restore_{ts}_*.txt"))
        assert (receipt.parent / (receipt.name + ".sha256")).exists()
        # independent spot checks on the copy, beyond the manifest
        assert target.psql("select count(*) from public.memory_vectors") == "12"
        assert target.psql("select item_id from public.agos_memory_match('sp', 'mini', "
                           f"'{VEC}', 1)") .startswith("m")
        assert target.psql("select has_table_privilege('service_role', 'public.telegram_state', 'insert'),"
                           "has_table_privilege('anon', 'public.telegram_state', 'select')") == "t|f"
        assert target.psql("show search_path") == "public, extensions"
        assert target.psql("select count(*) from auth.users") == "1"
    finally:
        target.stop()


def test_a_set_without_roles_fails_like_the_production_gap(backup, tmp_path):
    _, ts = backup["make"]()
    d = backup["dir"]
    (d / f"roles_{ts}.sql").write_text("-- empty: what the old pre-deploy dump amounted to\n")
    subprocess.run(["sh", "-c", f"cd '{d}' && sha256sum $(awk '{{print $2}}' agos_{ts}.sha256) > agos_{ts}.sha256"],
                   check=True)
    target = _bare(tmp_path / "target")
    try:
        v = _verify(target, d, ts, tmp_path / "receipts")
        assert v.returncode != 0
        assert "RESULT FAILED pg_restore" in v.stdout
    finally:
        target.stop()


def test_a_flipped_byte_is_caught_before_anything_is_restored(backup, tmp_path):
    _, ts = backup["make"]()
    dump = backup["dir"] / f"agos_{ts}.dump"
    b = bytearray(dump.read_bytes()); b[len(b) // 2] ^= 0xFF; dump.write_bytes(bytes(b))
    target = _bare(tmp_path / "target")
    try:
        v = _verify(target, backup["dir"], ts, tmp_path / "receipts")
        assert v.returncode != 0 and "RESULT FAILED checksum mismatch" in v.stdout
        assert target.psql("select count(*) from pg_database where datname = 'agos'", db="postgres") == "0"
    finally:
        target.stop()


def test_never_overwrites_an_existing_database(src, backup, tmp_path):
    _, ts = backup["make"]()
    target = _bare(tmp_path / "target")
    try:
        target.psql("create database agos", db="postgres")
        target.psql("create table keep_me (x int); insert into keep_me values (7)")
        v = _verify(target, backup["dir"], ts, tmp_path / "receipts")
        assert v.returncode != 0 and "already exists on the target; refusing" in v.stdout
        assert target.psql("select x from keep_me") == "7"
    finally:
        target.stop()


def test_old_compose_without_manifest_still_backs_up_but_cannot_be_verified(backup, tmp_path):
    r, ts = backup["make"](BACKUP_MANIFEST_SQL=str(tmp_path / "missing.sql"))
    assert r.returncode == 0, r.stderr
    assert "manifest=no" in (backup["dir"] / "STATUS").read_text()
    target = _bare(tmp_path / "target")
    try:
        v = _verify(target, backup["dir"], ts, tmp_path / "receipts")
        assert v.returncode != 0 and f"manifest_{ts}.tsv is not part of the set" in v.stdout
    finally:
        target.stop()


def test_writes_during_the_backup_do_not_break_the_comparison(src, backup, tmp_path):
    stop = threading.Event()
    wrote = []

    def writer():
        i = 0
        while not stop.is_set():
            i += 1
            src.psql(f"insert into public.runs (id, goal, status, data) values ('live{time.time_ns()}', 'g', 'running', '{{}}')")
            wrote.append(i)
    t = threading.Thread(target=writer, daemon=True)
    t.start()
    try:
        r, ts = backup["make"]()
    finally:
        stop.set(); t.join(10)
    assert r.returncode == 0 and len(wrote) > 3, (r.stderr, len(wrote))
    target = _bare(tmp_path / "target")
    try:
        v = _verify(target, backup["dir"], ts, tmp_path / "receipts")
        assert v.returncode == 0, v.stdout
    finally:
        target.stop()
        src.psql("delete from public.runs where id like 'live%'")


@pytest.mark.skipif(not all(map(__import__("shutil").which, ("rclone", "age", "age-keygen"))), reason="needs rclone + age")
def test_offsite_round_trip_encrypted_upload_download_decrypt_restore_verify(src, backup, tmp_path):
    """The whole off-server path with the real scripts: set -> age -> rclone (local-disk remote) -> fetch ->
    sha256 -> decrypt -> restore into an empty server -> manifest identical. Nothing readable lands remotely."""
    r, ts = backup["make"]()
    assert r.returncode == 0, r.stderr
    cfg, remote, state, out = (tmp_path / n for n in ("cfg", "remote", "state", "out"))
    for p in (cfg, remote, state, out):
        p.mkdir()
    subprocess.run(["age-keygen", "-o", str(cfg / "owner.key")], check=True, capture_output=True)
    pub = subprocess.run(["age-keygen", "-y", str(cfg / "owner.key")], check=True, capture_output=True, text=True).stdout
    (cfg / "recipients.txt").write_text(pub)
    base = {k: v for k, v in os.environ.items() if not k.startswith(("RCLONE_", "OFFSITE_", "PG"))}
    e = {**base, "OFFSITE_SRC": str(backup["dir"]), "OFFSITE_STATE": str(state), "OFFSITE_PUBLISH_DIR": str(tmp_path),
         "OFFSITE_REMOTE": str(remote), "OFFSITE_AGE_RECIPIENTS_FILE": str(cfg / "recipients.txt"),
         "OFFSITE_RETRIES": "1", "RCLONE_CONFIG": str(tmp_path / "rclone.conf")}
    up = _run(ROOT / "deploy" / "offsite-backup.sh", e, "once")
    assert up.returncode == 0 and (state / "STATUS").read_text().startswith("OK "), up.stdout + up.stderr
    names = sorted(p.name for p in (remote / ts).iterdir())
    assert names == sorted([f"agos_{ts}.dump.age", f"roles_{ts}.sql.age", f"manifest_{ts}.tsv.age",
                            f"vault_{ts}.tar.age", f"agos_{ts}.sha256.age", "SHA256SUMS"])
    for p in (remote / ts).iterdir():
        blob = p.read_bytes()
        assert b"CREATE ROLE" not in blob and b"PGDMP" not in blob and b"ciphertext-only" not in blob, p.name

    target = _bare(tmp_path / "target")
    try:
        fe = {**e, **target.env(), "OFFSITE_AGE_IDENTITY": str(cfg / "owner.key"), "RESTORE_VERIFY": "yes",
              "RESTORE_RECEIPT_DIR": str(tmp_path / "receipts")}
        got = _run(ROOT / "deploy" / "offsite-restore.sh", fe, "fetch", "latest", str(out))
        assert got.returncode == 0, got.stdout + got.stderr
        assert f"OK {ts} " in got.stdout and "RESULT OK" in got.stdout
        assert target.psql("select count(*) from public.memory_vectors") == "12"
    finally:
        target.stop()


def test_public_schema_owned_by_the_admin_compares_equal_to_pg_database_owner_but_a_grant_change_does_not(src, backup,
                                                                                                         tmp_path):
    """Production's `public` is owned by agos_admin (old cluster); a restored database has pg_database_owner (PG 15+).
    Same access, different ACL text: the first production drill failed on exactly this. The manifest compares the
    meaning; a real privilege difference must still fail."""
    src.psql("alter schema public owner to agos_admin")
    try:
        _, ts = backup["make"]()
        target = _bare(tmp_path / "target")
        try:
            v = _verify(target, backup["dir"], ts, tmp_path / "receipts")
            assert v.returncode == 0, v.stdout
        finally:
            target.stop()
        src.psql("grant create on schema public to anon")
        _, ts2 = backup["make"]()
        assert "anon:CREATE" in (backup["dir"] / f"manifest_{ts2}.tsv").read_text()
        target = _bare(tmp_path / "target2")
        try:
            target.psql("create role anon nologin", db="postgres")  # so the restore succeeds; then drop the grant
            v = _verify(target, backup["dir"], ts2, tmp_path / "receipts")
            assert v.returncode == 0, v.stdout  # the grant was restored: equal
            target.psql("revoke create on schema public from anon")
            after = subprocess.run(["psql", "-X", "-At", "-q", "-d", "agos", "-f", str(ROOT / "deploy" / "backup-manifest.sql")],
                                   env=target.env(), capture_output=True, text=True, check=True).stdout
            assert "anon:CREATE" not in after  # and a lost grant shows up in the comparison
        finally:
            target.stop()
    finally:
        src.psql("revoke create on schema public from anon; alter schema public owner to pg_database_owner")


def test_a_leftover_readiness_probe_row_is_harmless_in_backup_and_restore(src, backup, tmp_path):
    """F4 readiness probe (app/store.py probe_write): it writes, reads back and deletes one fixed row, so a backup
    normally holds none. A leftover (a refused delete, or a backup snapshot that lands between write and delete) is
    backed up like any row: the dump and manifest stay consistent, restore-verify passes, the restored row has only
    the documented non-sensitive fields and no owner (never in a history), and the manifest carries no content."""
    import json as _json

    from app import store
    row = store.probe_row("ab" * 16, at=1.0)
    src.psql(f"insert into public.runs (id, goal, status, result, data, agents_spawned) values ('{row['id']}', "
             f"'{row['goal']}', '{row['status']}', '', '{_json.dumps(row['data'])}'::jsonb, 0)")
    try:
        r, ts = backup["make"]()
        assert r.returncode == 0, r.stdout + r.stderr
        manifest = (backup["dir"] / f"manifest_{ts}.tsv").read_text()
        assert "ab" * 16 not in manifest and store.PROBE_ID not in manifest  # counts and hashes only
        target = _bare(tmp_path / "target")
        try:
            v = _verify(target, backup["dir"], ts, tmp_path / "receipts")
            assert v.returncode == 0 and "## manifest: identical" in v.stdout, v.stdout
            got = _json.loads(target.psql(f"select to_jsonb(r) - 'created_at' from public.runs r "
                                          f"where id = '{store.PROBE_ID}'"))
            assert got == {**row, "result": ""}  # exactly what was written: constants, nonce, timestamp
            assert sorted(got["data"]) == sorted(store.PROBE_DATA_KEYS) and "owner" not in got["data"]
            assert target.psql("select count(*) from public.runs where status = 'probe'") == "1"
            assert target.psql("select count(*) from public.runs where data->>'owner' is not null "
                               "and status = 'probe'") == "0"  # no owner: no history lists it after a restore
        finally:
            target.stop()
    finally:
        src.psql(f"delete from public.runs where id = '{store.PROBE_ID}'")
