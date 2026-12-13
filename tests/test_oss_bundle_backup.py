"""app/oss_bundle_backup.py: encrypted bundle backup and a restore drill into a separate space (Gate D)."""
import io
import json
import os
import shutil
import subprocess
import tarfile

import pytest

from app import oss_bundle_backup as B
from app import oss_mirror as M

AGE = shutil.which("age") and shutil.which("age-keygen")
if os.environ.get("AGOS_REQUIRE_AGE") == "1" or os.environ.get("CI"):
    assert AGE, "age/age-keygen must be installed here: a skipped restore drill proves nothing"
pytestmark = pytest.mark.skipif(not AGE, reason="age not installed")


@pytest.fixture
def key(tmp_path):
    ident = tmp_path / "id.txt"
    subprocess.run(["age-keygen", "-o", str(ident)], check=True, capture_output=True)
    pub = subprocess.run(["age-keygen", "-y", str(ident)], check=True, capture_output=True, text=True).stdout.strip()
    return ident, pub


@pytest.fixture
def bundle(tmp_path):
    b = tmp_path / "bundle"
    (b / "lfs/objects/ab").mkdir(parents=True)
    (b / "repo.txt").write_text("hello\n")
    (b / "lfs/objects/ab/cdef").write_bytes(os.urandom(4096))
    return b


def roundtrip(tmp_path, bundle, key):
    ident, pub = key
    man = B.backup(bundle, tmp_path / "out/b1", [pub]) if (tmp_path / "out").mkdir() is None else None
    return ident, man, tmp_path / "out/b1.tar.age", tmp_path / "out/b1.manifest.json"


def test_backup_and_restore_drill_into_a_new_directory(tmp_path, bundle, key):
    ident, man, enc, mp = roundtrip(tmp_path, bundle, key)
    assert set(man["files"]) == {"repo.txt", "lfs/objects/ab/cdef"}
    assert b"hello" not in enc.read_bytes(), "the archive must be encrypted"
    r = B.restore(enc, mp, ident, tmp_path / "restored")
    assert r["files"] == 2
    assert (tmp_path / "restored/repo.txt").read_text() == "hello\n"
    assert (tmp_path / "restored/lfs/objects/ab/cdef").read_bytes() == (bundle / "lfs/objects/ab/cdef").read_bytes()


def test_tar_is_deterministic(bundle):
    assert B.deterministic_tar(bundle)[0] == B.deterministic_tar(bundle)[0]


def test_restore_never_replaces_existing_data(tmp_path, bundle, key):
    ident, _, enc, mp = roundtrip(tmp_path, bundle, key)
    good = tmp_path / "good"
    good.mkdir()
    (good / "keep").write_text("sound data")
    with pytest.raises(B.BackupError, match="target exists"):
        B.restore(enc, mp, ident, good)
    assert (good / "keep").read_text() == "sound data"


def test_wrong_identity_is_refused(tmp_path, bundle, key):
    _, _, enc, mp = roundtrip(tmp_path, bundle, key)
    other = tmp_path / "other.txt"
    subprocess.run(["age-keygen", "-o", str(other)], check=True, capture_output=True)
    with pytest.raises(B.BackupError, match="decryption failed"):
        B.restore(enc, mp, other, tmp_path / "r")
    assert not (tmp_path / "r").exists()


def test_damaged_ciphertext_is_refused_before_decryption(tmp_path, bundle, key):
    ident, _, enc, mp = roundtrip(tmp_path, bundle, key)
    data = bytearray(enc.read_bytes())
    data[-10] ^= 0xFF
    enc.write_bytes(bytes(data))
    with pytest.raises(B.BackupError, match="ciphertext does not match"):
        B.restore(enc, mp, ident, tmp_path / "r")


def test_manifest_tampering_is_detected(tmp_path, bundle, key):
    ident, _, enc, mp = roundtrip(tmp_path, bundle, key)
    m = json.loads(mp.read_text())
    m["files"]["repo.txt"] = "0" * 64
    mp.write_text(json.dumps(m))
    with pytest.raises(B.BackupError, match="differ from the manifest"):
        B.restore(enc, mp, ident, tmp_path / "r")
    assert not (tmp_path / "r").exists()
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".restore-")], "staging must be cleaned"


@pytest.mark.parametrize("evil", ["../escape.txt", "/etc/agos-evil", "a/../../x", "link"])
def test_malicious_archive_members_are_refused(tmp_path, key, evil):
    ident, pub = key
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        ti = tarfile.TarInfo(evil)
        if evil == "link":
            ti.type, ti.linkname = tarfile.SYMTYPE, "/etc/passwd"
            tar.addfile(ti)
        else:
            ti.size = 4
            tar.addfile(ti, io.BytesIO(b"evil"))
    plain = buf.getvalue()
    enc = tmp_path / "e.tar.age"
    subprocess.run(["age", "-r", pub, "-o", str(enc)], input=plain, check=True)
    mp = tmp_path / "e.manifest.json"
    mp.write_text(json.dumps({"schema": B.SCHEMA, "files": {}, "tar_sha256": B._sha(plain),
                              "ciphertext_sha256": B._sha_file(enc)}))
    with pytest.raises(B.BackupError, match="unsafe path|non-regular"):
        B.restore(enc, mp, ident, tmp_path / "r")
    assert not (tmp_path / "escape.txt").exists() and not (tmp_path / "r").exists()


def test_backup_refuses_symlinks_and_passphrase_mode(tmp_path, bundle, key):
    _, pub = key
    with pytest.raises(B.BackupError, match="recipients"):
        B.backup(bundle, tmp_path / "x", [])
    with pytest.raises(B.BackupError, match="recipients"):
        B.backup(bundle, tmp_path / "x", ["AGE-SECRET-KEY-1XYZ"])
    (bundle / "ln").symlink_to("/etc/passwd")
    with pytest.raises(B.BackupError, match="symlink"):
        B.backup(bundle, tmp_path / "x", [pub])


def test_real_mirror_bundle_round_trip_is_verified_by_oss_mirror(tmp_path, key):
    ident, pub = key
    up = tmp_path / "up"
    up.mkdir()
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}
    for cmd in (["git", "init", "-q", "-b", "main"], ["git", "commit", "-q", "--allow-empty", "-m", "one"],
                ["git", "tag", "v1"]):
        subprocess.run(cmd, cwd=up, check=True, env=env)
    ev = M.mirror(str(up), "bundle", workroot=tmp_path, policy=M.Policy(allow_file=True, require_lfs=False))
    bdir = tmp_path / "bundle"
    assert M.verify(bdir)["matches"]
    (tmp_path / "out").mkdir()
    B.backup(bdir, tmp_path / "out/m", [pub])
    shutil.rmtree(up)  # the upstream is gone: the backup must stand alone
    r = B.restore(tmp_path / "out/m.tar.age", tmp_path / "out/m.manifest.json", ident, tmp_path / "drill/m")
    assert r["mirror_verified"] is True
    assert ev["commit"]["head"] == M.verify(tmp_path / "drill/m")["commit"]["head"]
