"""Off-server backup (deploy/offsite-backup.sh + deploy/offsite-restore.sh) with real rclone and real age.

Uses a local-disk rclone remote, so no network or account is needed. A tiny fake `pg_restore` stands in for the real
one here; the docker round trip (tests/integration/offsite_roundtrip.sh) uses real MinIO, sftp and PostgreSQL.
Skipped when rclone or age is not installed.
"""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tarfile
import time
from pathlib import Path

import pytest

from app import monitor

ROOT = Path(__file__).resolve().parents[1]
UP = ROOT / "deploy" / "offsite-backup.sh"
RESTORE = ROOT / "deploy" / "offsite-restore.sh"
FAKE_SECRET = "FAKE-test-secret-value-1234567890"
pytestmark = pytest.mark.skipif(not (shutil.which("rclone") and shutil.which("age") and shutil.which("age-keygen")),
                                reason="needs rclone and age")


def _ts(i: int) -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(1_790_000_000 + i * 86400))


@pytest.fixture
def env(tmp_path):
    src, state, pub, remote, cfg, bin_ = (tmp_path / n for n in ("src", "state", "pub", "remote", "cfg", "bin"))
    for d in (src, state, pub, remote, cfg, bin_):
        d.mkdir()
    subprocess.run(["age-keygen", "-o", str(cfg / "owner.key")], check=True, capture_output=True)
    pub_key = subprocess.run(["age-keygen", "-y", str(cfg / "owner.key")], check=True, capture_output=True,
                             text=True).stdout
    (cfg / "age-recipients.txt").write_text(pub_key)
    subprocess.run(["age-keygen", "-o", str(cfg / "wrong.key")], check=True, capture_output=True)
    fake = bin_ / "pg_restore"  # prints two TABLE DATA entries for any readable file
    fake.write_text('#!/bin/sh\nfor a; do f="$a"; done\n[ -r "$f" ] || exit 1\n'
                    'echo "1; 0 0 TABLE DATA public runs agos"; echo "2; 0 0 TABLE DATA public memories agos"\n')
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    e = {k: v for k, v in os.environ.items() if not k.startswith(("RCLONE_", "OFFSITE_"))}
    e.update(PATH=f"{bin_}:{os.environ['PATH']}", OFFSITE_SRC=str(src), OFFSITE_STATE=str(state),
             OFFSITE_PUBLISH_DIR=str(pub), OFFSITE_REMOTE=str(remote),
             OFFSITE_AGE_RECIPIENTS_FILE=str(cfg / "age-recipients.txt"), OFFSITE_RETRIES="1",
             RCLONE_CONFIG=str(tmp_path / "rclone.conf"))
    return {"e": e, "src": src, "state": state, "pub": pub, "remote": remote, "cfg": cfg, "tmp": tmp_path}


def dump(env, i: int, vault: bool = True) -> str:
    ts = _ts(i)
    (env["src"] / f"agos_{ts}.dump").write_bytes(b"PGDMP-plaintext-row-data-" + os.urandom(200_000) + ts.encode())
    if vault:
        (env["tmp"] / "vault.json").write_bytes(b"vault-ciphertext-" + os.urandom(5000))
        with tarfile.open(env["src"] / f"vault_{ts}.tar", "w") as t:
            t.add(env["tmp"] / "vault.json", arcname="./vault.json")
    (env["src"] / "STATUS").write_text(f"OK {ts} agos_{ts}.dump 200000B tables=2\n")
    return ts


def run(env, script=UP, *args, **extra):
    return subprocess.run(["sh", str(script), *args], env={**env["e"], **extra}, capture_output=True, text=True,
                          timeout=120)


def status(env) -> str:
    return (env["state"] / "STATUS").read_text().strip()


def test_disabled_without_remote(env):
    r = run(env, UP, "once", OFFSITE_REMOTE="")
    assert r.returncode == 0 and status(env).startswith("DISABLED")
    assert (env["pub"] / "OFFSITE_STATUS").read_text().startswith("DISABLED")
    assert monitor.offsite_check(str(env["pub"] / "OFFSITE_STATUS")) == (True, "disabled")
    assert monitor.offsite_check("") == (True, "disabled")


def test_upload_is_encrypted_verified_and_restorable(env):
    ts = dump(env, 1)
    r = run(env, UP, "once")
    assert r.returncode == 0, r.stdout + r.stderr
    st = status(env)
    assert st.startswith("OK ") and f"uploaded={ts}" in st and "sets=1" in st and "verify=download" in st
    files = sorted(p.name for p in (env["remote"] / ts).iterdir())
    assert files == ["SHA256SUMS", f"agos_{ts}.dump.age", f"vault_{ts}.tar.age"]
    for name in files[1:]:
        blob = (env["remote"] / ts / name).read_bytes()
        assert blob.startswith(b"age-encryption.org/v1") and b"PGDMP-plaintext" not in blob
    ok, detail = monitor.offsite_check(str(env["pub"] / "OFFSITE_STATUS"))
    assert ok and f"uploaded={ts}" in detail
    # second pass: nothing new, nothing re-uploaded
    before = (env["remote"] / ts / "SHA256SUMS").stat().st_mtime_ns
    assert run(env, UP, "once").returncode == 0 and status(env) == st
    assert (env["remote"] / ts / "SHA256SUMS").stat().st_mtime_ns == before
    # restore from the remote copy
    out = env["tmp"] / "restored"
    r = run(env, RESTORE, "fetch", "latest", str(out), OFFSITE_AGE_IDENTITY=str(env["cfg"] / "owner.key"))
    assert r.returncode == 0, r.stderr
    assert f"OK {ts}" in r.stdout and "tables=2" in r.stdout
    assert (out / f"agos_{ts}.dump").read_bytes() == (env["src"] / f"agos_{ts}.dump").read_bytes()
    assert (out / f"vault_{ts}.tar").read_bytes() == (env["src"] / f"vault_{ts}.tar").read_bytes()
    assert run(env, RESTORE, "list").stdout.split() == [ts]


def test_no_recipients_means_nothing_uploaded(env):
    dump(env, 1)
    (env["cfg"] / "age-recipients.txt").write_text("")
    r = run(env, UP, "once")
    assert r.returncode != 0 and status(env).startswith("FAILED") and "config" in status(env)
    assert list(env["remote"].iterdir()) == []
    assert monitor.offsite_check(str(env["pub"] / "OFFSITE_STATUS"))[0] is False


def test_wrong_key_fails_and_leaves_no_output(env):
    ts = dump(env, 1)
    assert run(env, UP, "once").returncode == 0
    out = env["tmp"] / "restored"
    r = run(env, RESTORE, "fetch", ts, str(out), OFFSITE_AGE_IDENTITY=str(env["cfg"] / "wrong.key"))
    assert r.returncode != 0 and "decrypt failed" in r.stderr
    assert not list(out.glob("agos_*.dump*"))


def test_truncated_object_is_rejected(env):
    ts = dump(env, 1, vault=False)
    assert run(env, UP, "once").returncode == 0
    obj = env["remote"] / ts / f"agos_{ts}.dump.age"
    obj.write_bytes(obj.read_bytes()[:-70_000])
    key = str(env["cfg"] / "owner.key")
    r = run(env, RESTORE, "fetch", ts, str(env["tmp"] / "o1"), OFFSITE_AGE_IDENTITY=key)
    assert r.returncode != 0 and "checksum mismatch" in r.stderr
    # even if SHA256SUMS is rewritten to match, age's authenticated final chunk catches the truncation
    subprocess.run(f"cd '{env['remote'] / ts}' && sha256sum -- *.age > SHA256SUMS", shell=True, check=True)
    r = run(env, RESTORE, "fetch", ts, str(env["tmp"] / "o2"), OFFSITE_AGE_IDENTITY=key)
    assert r.returncode != 0 and "decrypt failed" in r.stderr
    assert not list((env["tmp"] / "o2").glob("agos_*.dump*"))


def test_network_failure_is_reported_without_secrets_then_retried(env):
    ts = dump(env, 1)
    s3 = {"OFFSITE_REMOTE": "offsite:agos-backups/agos", "RCLONE_CONFIG_OFFSITE_TYPE": "s3",
          "RCLONE_CONFIG_OFFSITE_PROVIDER": "Minio", "RCLONE_CONFIG_OFFSITE_ENDPOINT": "http://127.0.0.1:9",
          "RCLONE_CONFIG_OFFSITE_ACCESS_KEY_ID": "FAKE-access-key-id-9876",
          "RCLONE_CONFIG_OFFSITE_SECRET_ACCESS_KEY": FAKE_SECRET}
    r = run(env, UP, "once", **s3)
    st = status(env)
    assert r.returncode != 0 and st.startswith("FAILED") and "upload" in st
    blob = r.stdout + r.stderr + st + (env["pub"] / "OFFSITE_STATUS").read_text()
    assert FAKE_SECRET not in blob and "FAKE-access-key-id-9876" not in blob
    assert not (env["state"] / "LAST_UPLOADED").exists()
    assert monitor.offsite_check(str(env["pub"] / "OFFSITE_STATUS"))[0] is False
    # the next cycle (network back) uploads the same backup
    assert run(env, UP, "once").returncode == 0 and f"uploaded={ts}" in status(env)


def test_redact_masks_credentials_in_status(env):
    r = run(env, UP, "once", OFFSITE_REMOTE="", RCLONE_CONFIG_X_SECRET_ACCESS_KEY=FAKE_SECRET)
    assert r.returncode == 0
    script = (UP.read_text().split("redact() {", 1)[1].split("\n}\n", 1)[0])
    out = subprocess.run(["sh", "-c", "redact() {" + script + "\n}\nredact"], input=f"err key={FAKE_SECRET} x\n",
                         env={**env["e"], "RCLONE_CONFIG_X_SECRET_ACCESS_KEY": FAKE_SECRET}, capture_output=True,
                         text=True)
    assert out.stdout.strip() == "err key=*** x"


def test_retention_keeps_newest_and_drops_incomplete(env):
    env["e"]["OFFSITE_KEEP"] = "3"
    (env["remote"] / _ts(0)).mkdir()  # an old interrupted upload: files but no SHA256SUMS
    (env["remote"] / _ts(0) / f"agos_{_ts(0)}.dump.age").write_bytes(b"partial")
    stamps = []
    for i in range(1, 6):
        stamps.append(dump(env, i))
        r = run(env, UP, "once")
        assert r.returncode == 0, r.stdout + r.stderr
    remaining = sorted(p.name for p in env["remote"].iterdir())
    assert remaining == stamps[-3:], (remaining, status(env))
    assert "sets=3" in status(env)
    assert run(env, RESTORE, "list").stdout.split() == stamps[-3:]


def test_quota_guard(env):
    dump(env, 1)
    r = run(env, UP, "once", OFFSITE_MAX_MB="0")
    assert r.returncode != 0 and "quota" in status(env)


def test_restore_refuses_production_db(env):
    ts = dump(env, 1)
    assert run(env, UP, "once").returncode == 0
    r = run(env, RESTORE, "fetch", ts, str(env["tmp"] / "o"), OFFSITE_AGE_IDENTITY=str(env["cfg"] / "owner.key"),
            RESTORE_INTO_DB="agos")
    assert r.returncode != 0 and "refusing" in r.stderr


def test_monitor_offsite_age(tmp_path):
    p = tmp_path / "OFFSITE_STATUS"
    now = time.time()
    fresh = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now - 7200))
    p.write_text(f"OK {fresh} uploaded=20261130T040355Z sets=3 bytes=10 pruned=0 verify=download\n")
    ok, detail = monitor.offsite_check(str(p), now)
    assert ok and "2.0h" in detail and "uploaded=20261130T040355Z" in detail
    old = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now - 31 * 3600))
    p.write_text(f"OK {old} uploaded=x\n")
    assert monitor.offsite_check(str(p), now)[0] is False
    p.write_text("FAILED 20261130T000000Z upload: dial tcp: connection refused\n")
    assert monitor.offsite_check(str(p), now) == (False, "FAILED 20261130T000000Z upload: dial tcp: connection refused")
    assert monitor.offsite_check(str(tmp_path / "missing"), now) == (False, "no status file")
    assert "offsite" in monitor.CHECKS
