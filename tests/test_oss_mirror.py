"""The mirror must be restorable, and every claim about it must come from a check that ran.

The fixtures are built here, at test time, from local repositories: several commits on more than one branch, an
annotated tag, an LFS file, a submodule pointing at an independent repository, and paths with spaces, Arabic and
non-ASCII characters. Nothing binary is committed to this repository, and no test touches the network.

The restore tests move the upstream and the submodule source out of the way first — the bundle has to prove it can
rebuild the project with neither reachable — and the idempotency tests compare the content digest of a second run
with the first, because "it ran twice without an error" is not evidence that nothing changed.
"""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess

import pytest

from app import oss_mirror as M

LFS = shutil.which("git-lfs") is not None
REQUIRE_LFS = os.environ.get("AGOS_REQUIRE_LFS") == "1"
needs_lfs = pytest.mark.skipif(not LFS and not REQUIRE_LFS, reason="git-lfs غير مثبّت في هذه البيئة")

ARABIC = "ملف عربي.md"
SPACED = "dir with space/naïve file.txt"
DEEP = "deep/a/b/leaves.txt"


def _git(*args, cwd=None, check=True):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", LC_ALL="C", GIT_AUTHOR_DATE="2026-01-01T00:00:00Z",
               GIT_COMMITTER_DATE="2026-01-01T00:00:00Z",
               GIT_AUTHOR_NAME="T", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="T", GIT_COMMITTER_EMAIL="t@example.com")
    cp = subprocess.run(["git", *args], cwd=str(cwd) if cwd else None, capture_output=True, text=True, env=env)
    if check and cp.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} فشل: {cp.stderr}")
    return cp


def _init(path: pathlib.Path, *, lfs: bool = False) -> pathlib.Path:
    path.mkdir(parents=True, exist_ok=True)
    _git("init", "-q", "-b", "main", cwd=path)
    _git("config", "user.name", "T", cwd=path)
    _git("config", "user.email", "t@example.com", cwd=path)
    _git("config", "commit.gpgsign", "false", cwd=path)
    if lfs:
        _git("lfs", "install", "--local", cwd=path)
    return path


def _commit(path: pathlib.Path, message: str, files: dict[str, bytes | str]) -> str:
    for rel, content in files.items():
        target = path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            target.write_bytes(content)
        else:
            target.write_text(content, encoding="utf-8")
        _git("add", "--", rel, cwd=path)
    _git("commit", "-q", "-m", message, cwd=path)
    return _git("rev-parse", "HEAD", cwd=path).stdout.strip()


@pytest.fixture()
def world(tmp_path):
    """A submodule source and an upstream that uses it, both local, with the whole shape the policy names."""
    root = tmp_path / "world"
    root.mkdir()
    sub = _init(root / "subrepo")
    _commit(sub, "lib v1", {"lib.py": "VERSION = 1\n"})
    lib2 = _commit(sub, "lib v2", {"lib.py": "VERSION = 2\n"})
    _git("tag", "-a", "lib-1.0", "-m", "lib 1.0", cwd=sub)

    up = _init(root / "upstream", lfs=LFS)
    if LFS:
        (up / ".gitattributes").write_text("*.bin filter=lfs diff=lfs merge=lfs -text\n", encoding="utf-8")
    first = _commit(up, "first: readme and the odd paths", {
        "README.md": "# upstream\n",
        ARABIC: "محتوى عربي\n",
        SPACED: "spaces\n",
        DEEP: "deep\n",
    })
    if LFS:
        big = bytes(range(256)) * 800  # 204800 bytes, deterministic, incompressible enough for LFS to store as-is
        (up / "payload.bin").write_bytes(big)
        _git("add", "--", "payload.bin", cwd=up)
        _git("commit", "-q", "-m", "second: add the LFS payload", cwd=up)
    _git("-c", "protocol.file.allow=always", "submodule", "add", "-q", "../subrepo", "vendor/sub", cwd=up)
    _git("commit", "-q", "-m", "third: add the submodule", cwd=up)
    head = _git("rev-parse", "HEAD", cwd=up).stdout.strip()
    _git("branch", "feature/edge", cwd=up)
    _git("checkout", "-q", "feature/edge", cwd=up)
    _commit(up, "edge work", {"feature.txt": "edge\n"})
    _git("checkout", "-q", "main", cwd=up)
    _git("tag", "-a", "v1.0", "-m", "release 1.0", cwd=up)
    return {"root": root, "sub": sub, "up": up, "head": head, "lib2": lib2, "first": first,
            "lfs": LFS, "big": 204800 if LFS else 0}


def test_the_environment_provides_git_lfs_when_the_run_requires_it():
    """CI sets AGOS_REQUIRE_LFS=1: a skipped LFS test there would leave the LFS claim unproven."""
    if REQUIRE_LFS:
        assert LFS, "AGOS_REQUIRE_LFS=1 لكن git-lfs غير مثبّت."


def _policy(**kw) -> M.Policy:
    return M.Policy(allow_file=True, **kw)


# ---------------------------------------------------------------- mirror: what it must record
def test_mirror_records_every_ref_the_full_history_and_no_shallow_file(world, tmp_path):
    ev = M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    assert ev["gaps"] == []
    refs = {r["ref"]: r["sha"] for r in ev["history"]["refs"]}
    assert "refs/heads/main" in refs and "refs/heads/feature/edge" in refs
    assert "refs/tags/v1.0" in refs and "refs/tags/lib-1.0" not in refs
    assert ev["history"]["shallow"] is False
    assert not (tmp_path / "bundle" / "repo.git" / "shallow").exists()
    # 4 commits on the main line of history + 1 on the branch
    assert ev["history"]["commits"] >= 4
    assert ev["commit"]["head"] == world["head"]
    assert ev["integrity"]["fsck"] == "ok"
    stored = json.loads((tmp_path / "bundle" / M.MARKER).read_text(encoding="utf-8"))
    assert stored["digest"] == ev["digest"]


def test_a_shallow_source_is_refused(world, tmp_path):
    shallow = tmp_path / "shallow-up"
    _git("clone", "-q", "--depth", "1", "file://" + str(world["up"]), str(shallow))
    with pytest.raises(M.MirrorError) as e:
        M.mirror(str(shallow), "b2", workroot=tmp_path, policy=_policy())
    assert "shallow" in str(e.value)


@needs_lfs
def test_every_lfs_pointer_has_its_object_at_the_declared_size(world, tmp_path):
    ev = M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    assert ev["lfs"]["present"] and ev["lfs"]["verified"]
    assert len(ev["lfs"]["objects"]) == 1
    obj = ev["lfs"]["objects"][0]
    assert obj["size"] == world["big"]
    on_disk = tmp_path / "bundle" / "lfs" / "objects" / obj["oid"][:2] / obj["oid"][2:4] / obj["oid"]
    assert on_disk.is_file() and on_disk.stat().st_size == world["big"]


def test_the_submodule_commit_is_mirrored_and_pinned(world, tmp_path):
    ev = M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    assert len(ev["submodules"]) == 1
    sub = ev["submodules"][0]
    assert sub["path"] == "vendor/sub" and sub["present"] is True
    assert sub["commit"] == world["lib2"]
    mirror = tmp_path / "bundle" / sub["mirror"]
    assert _git("cat-file", "-e", sub["commit"] + "^{commit}", cwd=mirror, check=False).returncode == 0


def test_a_missing_submodule_url_is_a_gap_not_a_silent_skip(world, tmp_path, monkeypatch):
    monkeypatch.setattr(M, "_gitmodules", lambda repo, ref, policy: {})
    ev = M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    assert any(g.startswith("submodule_url_unknown") for g in ev["gaps"])
    assert ev["submodules"] == []


def test_expected_sha_is_checked_and_a_mismatch_is_refused(world, tmp_path):
    with pytest.raises(M.MirrorError) as e:
        M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy(), expected_sha="0" * 40)
    assert "لا يطابق" in str(e.value)
    ev = M.mirror(str(world["up"]), "bundle2", workroot=tmp_path, policy=_policy(), expected_sha=world["head"])
    assert ev["commit"]["match"] is True


# ---------------------------------------------------------------- offline restore: the actual proof
def test_restore_rebuilds_the_project_with_the_upstream_gone(world, tmp_path):
    bundle = tmp_path / "bundle"
    work = tmp_path / "restored"
    ev = M.mirror(str(world["up"]), bundle, workroot=tmp_path, policy=_policy())
    # break every source: the upstream and the submodule repository both disappear
    shutil.move(str(world["up"]), str(world["root"] / "upstream-gone"))
    shutil.move(str(world["sub"]), str(world["root"] / "subrepo-gone"))

    res = M.restore(bundle, work, workroot=tmp_path, policy=_policy())
    assert res["ok"] is True, res
    assert res["head"] == ev["commit"]["head"]
    assert res["head_matches"] is True and res["refs_missing"] == []
    assert res["network_allowed"] is False

    # the working tree is complete: history, odd paths, text content
    assert _git("rev-parse", "HEAD", cwd=work).stdout.strip() == ev["commit"]["head"]
    assert (work / ARABIC).read_text(encoding="utf-8") == "محتوى عربي\n"
    assert (work / SPACED).read_text(encoding="utf-8") == "spaces\n"
    assert (work / DEEP).read_text(encoding="utf-8") == "deep\n"
    assert _git("log", "--oneline", cwd=work).stdout.count("\n") >= 3
    assert _git("log", "--oneline", "refs/remotes/origin/feature/edge", cwd=work).stdout.count("\n") >= 3
    # every ref survived the round trip
    for row in ev["history"]["refs"]:
        if row["ref"].startswith("refs/heads/"):
            name = row["ref"][len("refs/heads/"):]
            assert _git("rev-parse", f"refs/remotes/origin/{name}", cwd=work).stdout.strip() == row["sha"]
        else:
            assert _git("rev-parse", row["ref"], cwd=work).stdout.strip() == row["sha"]


@needs_lfs
def test_restore_materialises_the_lfs_content_from_the_bundle(world, tmp_path):
    bundle = tmp_path / "bundle"
    work = tmp_path / "restored"
    M.mirror(str(world["up"]), bundle, workroot=tmp_path, policy=_policy())
    shutil.move(str(world["up"]), str(world["root"] / "upstream-gone"))
    res = M.restore(bundle, work, workroot=tmp_path, policy=_policy())
    assert res["lfs"]["missing"] == [] and res["lfs"]["sizes_match"] is True
    payload = work / "payload.bin"
    assert payload.is_file() and payload.stat().st_size == world["big"]
    assert payload.read_bytes() == bytes(range(256)) * 800  # the bytes, not a pointer file


def test_restore_brings_back_the_submodule_at_its_pinned_commit(world, tmp_path):
    bundle = tmp_path / "bundle"
    work = tmp_path / "restored"
    ev = M.mirror(str(world["up"]), bundle, workroot=tmp_path, policy=_policy())
    shutil.move(str(world["sub"]), str(world["root"] / "subrepo-gone"))
    res = M.restore(bundle, work, workroot=tmp_path, policy=_policy())
    assert res["submodules"][0]["matches"] is True
    assert res["submodules"][0]["initialized"] is True
    assert (work / "vendor" / "sub" / "lib.py").read_text(encoding="utf-8") == "VERSION = 2\n"
    assert _git("rev-parse", "HEAD", cwd=work / "vendor" / "sub").stdout.strip() == ev["submodules"][0]["commit"]


@needs_lfs
def test_a_tampered_lfs_object_fails_the_restore_instead_of_writing_garbage(world, tmp_path):
    """The oid is the sha256 of the content, so a restore that writes it can prove what it wrote."""
    ev = M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    oid = ev["lfs"]["objects"][0]["oid"]
    obj = tmp_path / "bundle" / "lfs" / "objects" / oid[:2] / oid[2:4] / oid
    obj.write_bytes(b"tampered" * 10)
    res = M.restore(tmp_path / "bundle", tmp_path / "restored", workroot=tmp_path, policy=_policy())
    assert res["ok"] is False
    assert "payload.bin" in res["lfs"]["missing"]
    assert not (tmp_path / "restored" / "payload.bin").read_bytes().startswith(b"tampered")


def test_restore_refuses_a_target_that_is_not_empty(world, tmp_path):
    bundle = tmp_path / "bundle"
    M.mirror(str(world["up"]), bundle, workroot=tmp_path, policy=_policy())
    target = tmp_path / "busy"
    target.mkdir()
    (target / "keep.txt").write_text("x", encoding="utf-8")
    with pytest.raises(M.MirrorError):
        M.restore(bundle, target, workroot=tmp_path, policy=_policy())


# ---------------------------------------------------------------- idempotency
def test_a_second_run_changes_nothing_and_says_so(world, tmp_path):
    first = M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    before = (tmp_path / "bundle" / M.MARKER).read_text(encoding="utf-8")
    second = M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    after = (tmp_path / "bundle" / M.MARKER).read_text(encoding="utf-8")
    assert first["digest"] == second["digest"]
    assert first["history"]["refs"] == second["history"]["refs"]
    assert first["lfs"]["objects"] == second["lfs"]["objects"]
    assert second["gaps"] == []
    # only the timestamp moves; the content record is byte-identical
    a, b = json.loads(before), json.loads(after)
    a.pop("created_at"), b.pop("created_at")
    assert a == b


def test_a_changed_upstream_changes_the_digest_instead_of_hiding(world, tmp_path):
    first = M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    new_head = _commit(world["up"], "fourth: upstream moved", {"new.txt": "new\n"})
    second = M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    assert second["commit"]["head"] == new_head
    assert second["digest"] != first["digest"]
    assert second["gaps"] == []


def test_verify_rederives_the_record_from_the_bundle_alone(world, tmp_path):
    M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    shutil.move(str(world["up"]), str(world["root"] / "upstream-gone"))
    res = M.verify(tmp_path / "bundle", workroot=tmp_path, policy=_policy())
    assert res["matches"] is True and res["gaps"] == []


@needs_lfs
def test_a_deleted_lfs_object_is_reported_by_verify(world, tmp_path):
    ev = M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    oid = ev["lfs"]["objects"][0]["oid"]
    (tmp_path / "bundle" / "lfs" / "objects" / oid[:2] / oid[2:4] / oid).unlink()
    res = M.verify(tmp_path / "bundle", workroot=tmp_path, policy=_policy())
    assert res["matches"] is False
    assert any(g.startswith("lfs_missing") for g in res["gaps"])


def test_a_deleted_submodule_mirror_is_reported_by_verify(world, tmp_path):
    ev = M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    shutil.rmtree(tmp_path / "bundle" / ev["submodules"][0]["mirror"])
    res = M.verify(tmp_path / "bundle", workroot=tmp_path, policy=_policy())
    assert res["matches"] is False
    assert any(g.startswith("submodule_commit_missing") for g in res["gaps"])


# ---------------------------------------------------------------- security and confinement
def test_the_tool_refuses_to_take_over_a_directory_it_did_not_make(world, tmp_path):
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    (foreign / "important.txt").write_text("do not touch", encoding="utf-8")
    with pytest.raises(M.MirrorError) as e:
        M.mirror(str(world["up"]), foreign, workroot=tmp_path, policy=_policy())
    assert "لن أدهسه" in str(e.value)
    assert (foreign / "important.txt").read_text(encoding="utf-8") == "do not touch"


def test_a_destination_outside_the_work_root_is_refused(world, tmp_path):
    inside = tmp_path / "inside"
    inside.mkdir()
    with pytest.raises(M.MirrorError) as e:
        M.mirror(str(world["up"]), "../escape", workroot=inside, policy=_policy())
    assert "خارج مجلد العمل" in str(e.value)
    with pytest.raises(M.MirrorError):
        M.mirror(str(world["up"]), "/etc/agos-escape", workroot=inside, policy=_policy())


def test_a_local_source_needs_the_explicit_allow_file(world, tmp_path):
    with pytest.raises(M.MirrorError) as e:
        M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=M.Policy())
    assert "allow_file" in str(e.value)


def test_credentials_never_reach_the_evidence_or_an_error(world, tmp_path):
    assert M.redact("https://user:tok@github.com/a/b") == "https://github.com/a/b"
    assert M.redact("https://x-access-token:ghp_secret@github.com/a/b.git") == "https://github.com/a/b.git"
    with pytest.raises(M.MirrorError) as e:
        M.mirror("https://user:s3cret@127.0.0.1:1/nope", "bundle", workroot=tmp_path, policy=M.Policy())
    assert "s3cret" not in str(e.value)
    assert "127.0.0.1" in str(e.value)


def test_ssh_is_not_allowed_unless_the_policy_says_so(tmp_path):
    with pytest.raises(M.MirrorError) as e:
        M.mirror("git@github.com:owner/project", "bundle", workroot=tmp_path, policy=M.Policy())
    assert "ssh" in str(e.value)


# ---------------------------------------------------------------- the digest itself
def test_the_digest_ignores_timestamps_and_paths_but_not_content():
    base = {
        "schema": M.SCHEMA, "upstream": {"url": "https://x/y"}, "commit": {"head": "a" * 40},
        "history": {"refs": [{"ref": "refs/heads/main", "sha": "a" * 40}], "shallow": False},
        "lfs": {"objects": [{"oid": "b" * 64, "size": 10}]},
        "submodules": [{"path": "vendor/x", "commit": "c" * 40}], "gaps": [],
        "created_at": "2026-01-01T00:00:00Z",
    }
    same = json.loads(json.dumps(base))
    same["created_at"] = "2030-09-09T09:09:09Z"
    assert M.canonical_digest(base) == M.canonical_digest(same)
    for change in ({"gaps": ["lfs_missing:x"]},
                   {"commit": {"head": "d" * 40}},
                   {"lfs": {"objects": [{"oid": "b" * 64, "size": 11}]}}):
        moved = {**json.loads(json.dumps(base)), **change}
        assert M.canonical_digest(base) != M.canonical_digest(moved), change


def test_refs_are_sorted_so_the_digest_is_order_independent():
    a = {"schema": M.SCHEMA, "upstream": {"url": "u"}, "commit": {"head": "a" * 40},
         "history": {"refs": [{"ref": "refs/heads/a", "sha": "1" * 40}, {"ref": "refs/heads/b", "sha": "2" * 40}],
                     "shallow": False},
         "lfs": {"objects": []}, "submodules": [], "gaps": []}
    b = json.loads(json.dumps(a))
    b["history"]["refs"] = list(reversed(b["history"]["refs"]))
    assert M.canonical_digest(a) == M.canonical_digest(b)


# ---------------------------------------------------------------- CLI
def test_the_cli_reports_the_gate_in_its_exit_code(world, tmp_path, capsys):
    assert M.main(["mirror", str(world["up"]), str(tmp_path / "bundle"),
                   "--workroot", str(tmp_path), "--allow-file"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["gaps"] == [] and out["refs"] >= 2
    assert M.main(["verify", str(tmp_path / "bundle")]) in (0, 1)


def test_the_cli_refuses_an_unreadable_bundle(tmp_path, capsys):
    assert M.main(["verify", str(tmp_path / "nothing")]) == 2
    assert "لا يوجد سجل" in capsys.readouterr().err


# ================================================================ review findings (PR #536)
# Each test here is a regression for one finding: the behaviour it names was wrong before the fix.

def _submodule_world(tmp_path):
    """A parent whose .gitmodules gives a submodule a NAME that is not its PATH."""
    root = tmp_path / "named"
    root.mkdir()
    lib = _init(root / "lib")
    _commit(lib, "lib", {"lib.py": "VERSION = 7\n"})
    other = _init(root / "other")
    _commit(other, "other", {"other.py": "OTHER = 1\n"})
    up = _init(root / "up")
    _commit(up, "base", {"README.md": "up\n"})
    _git("-c", "protocol.file.allow=always", "submodule", "add", "--name", "widget-lib",
         "../lib", "vendor/widget", cwd=up)
    _git("commit", "-q", "-m", "add widget under a different name", cwd=up)
    return {"root": root, "lib": lib, "other": other, "up": up}


def test_a_submodule_named_differently_from_its_path_is_restored_from_the_bundle(tmp_path):
    """[HIGH] 1: git keys submodule config by NAME. Using the path left the override unapplied and fell back."""
    w = _submodule_world(tmp_path)
    ev = M.mirror(str(w["up"]), "bundle", workroot=tmp_path, policy=_policy())
    assert len(ev["submodules"]) == 1
    entry = ev["submodules"][0]
    assert entry["name"] == "widget-lib" and entry["path"] == "vendor/widget"
    assert entry["present"] is True

    shutil.move(str(w["up"]), str(w["root"] / "up-gone"))
    shutil.move(str(w["lib"]), str(w["root"] / "lib-gone"))
    res = M.restore(tmp_path / "bundle", tmp_path / "restored", workroot=tmp_path, policy=_policy())
    assert res["ok"] is True, res
    assert res["submodules"][0]["initialized"] is True
    assert res["submodules"][0]["origin_in_bundle"] is True
    assert (tmp_path / "restored" / "vendor" / "widget" / "lib.py").read_text(encoding="utf-8") == "VERSION = 7\n"


def test_restore_refuses_a_submodule_the_bundle_never_mirrored_instead_of_fetching_it(tmp_path):
    """[HIGH] 1: an untrusted .gitmodules must not be able to send git to a file:// path outside the bundle."""
    w = _submodule_world(tmp_path)
    outside = _init(w["root"] / "outside")
    _commit(outside, "outside", {"marker.txt": "DO NOT COPY\n"})
    with open(w["up"] / ".gitmodules", "a", encoding="utf-8") as fh:
        fh.write('[submodule "escape"]\n\tpath = vendor/escape\n\turl = ' + str(outside) + '\n')
    _git("add", ".gitmodules", cwd=w["up"])
    _git("commit", "-q", "-m", "add an unmirrored submodule", cwd=w["up"])

    # depth 0: the tool records that it did NOT mirror the submodules — exactly the gap the restore must respect
    ev = M.mirror(str(w["up"]), "bundle", workroot=tmp_path, policy=_policy(max_submodule_depth=0))
    assert any(g.startswith("submodule_not_mirrored") for g in ev["gaps"])
    with pytest.raises(M.MirrorError) as e:
        M.restore(tmp_path / "bundle", tmp_path / "restored", workroot=tmp_path, policy=_policy())
    assert "غير موجودة في الحزمة" in str(e.value) or "لا تطابق السجل" in str(e.value)
    clone = tmp_path / "restored" / "vendor" / "escape"
    assert not clone.exists() or not (clone / "marker.txt").exists()


def test_verify_hashes_lfs_content_so_a_flipped_byte_is_caught(world, tmp_path):
    """[HIGH] 2: a same-size corruption passed verify(), which only compared sizes."""
    if not world["lfs"]:
        pytest.skip("git-lfs غير مثبّت")
    ev = M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    oid = ev["lfs"]["objects"][0]["oid"]
    obj = tmp_path / "bundle" / "lfs" / "objects" / oid[:2] / oid[2:4] / oid
    data = bytearray(obj.read_bytes())
    data[0] ^= 0xFF  # same length, different content
    obj.write_bytes(bytes(data))
    assert obj.stat().st_size == ev["lfs"]["objects"][0]["size"]
    res = M.verify(tmp_path / "bundle", workroot=tmp_path, policy=_policy())
    assert res["matches"] is False
    # a same-size corruption is a different finding from a missing object, and both are reported
    assert any(g.startswith("lfs_corrupt") for g in res["gaps"]), res["gaps"]


def test_a_mirror_can_report_its_own_lfs_hash_count(world, tmp_path):
    if not world["lfs"]:
        pytest.skip("git-lfs غير مثبّت")
    ev = M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    assert ev["lfs"]["hashed"] == len(ev["lfs"]["objects"]) == 1


def test_each_ref_is_matched_against_its_own_gitmodules(tmp_path):
    """[HIGH] 3: the map was read at HEAD and applied to every ref, so a re-pointed submodule was mirrored wrong."""
    root = tmp_path / "moved"
    root.mkdir()
    one = _init(root / "lib-one")
    _commit(one, "one", {"which.txt": "one\n"})
    two = _init(root / "lib-two")
    _commit(two, "two", {"which.txt": "two\n"})
    up = _init(root / "up")
    first = _commit(up, "base", {"README.md": "up\n"})
    _git("-c", "protocol.file.allow=always", "submodule", "add", "../lib-one", "vendor/lib", cwd=up)
    _git("commit", "-q", "-m", "lib points at one", cwd=up)
    main_head = _git("rev-parse", "HEAD", cwd=up).stdout.strip()
    _git("checkout", "-q", "-b", "alt", cwd=up)
    # re-point the submodule the way a maintainer would: drop it, then add it against the other repository
    _git("rm", "-q", "-f", "vendor/lib", cwd=up)
    shutil.rmtree(up / "vendor", ignore_errors=True)
    shutil.rmtree(up / ".git" / "modules", ignore_errors=True)
    _git("-c", "protocol.file.allow=always", "submodule", "add", "../lib-two", "vendor/lib", cwd=up)
    _git("commit", "-q", "-m", "lib points at two", cwd=up)
    alt_head = _git("rev-parse", "HEAD", cwd=up).stdout.strip()

    ev = M.mirror(str(up), "bundle", workroot=tmp_path, policy=_policy())
    assert ev["gaps"] == [], ev["gaps"]
    # one entry per (path, gitlink commit), each recorded with the refs it was seen at
    on_main = [e for e in ev["submodules"] if "refs/heads/main" in e["refs"]]
    on_alt = [e for e in ev["submodules"] if "refs/heads/alt" in e["refs"]]
    assert len(on_main) == 1 and len(on_alt) == 1, ev["submodules"]
    assert on_main[0]["url"] == "../lib-one", on_main
    assert on_alt[0]["url"] == "../lib-two", on_alt
    assert on_main[0]["mirror"] != on_alt[0]["mirror"]
    # each pinned commit lives in the mirror that belongs to it, and in that one only
    m1 = tmp_path / "bundle" / on_main[0]["mirror"]
    m2 = tmp_path / "bundle" / on_alt[0]["mirror"]
    assert _git("cat-file", "-e", on_main[0]["commit"] + "^{commit}", cwd=m1, check=False).returncode == 0
    assert _git("cat-file", "-e", on_alt[0]["commit"] + "^{commit}", cwd=m2, check=False).returncode == 0
    assert _git("cat-file", "-e", on_alt[0]["commit"] + "^{commit}", cwd=m1, check=False).returncode != 0
    assert main_head != alt_head


def test_a_shallow_submodule_repository_is_recorded_as_a_gap(tmp_path):
    """[HIGH] 4: only the pinned commit was checked; the rest of the submodule's history was never audited."""
    root = tmp_path / "shallow-sub"
    root.mkdir()
    lib = _init(root / "lib")
    for i in range(3):
        _commit(lib, f"c{i}", {"n.txt": f"{i}\n"})
    shallow = root / "lib-shallow"
    _git("clone", "-q", "--depth", "1", "file://" + str(lib), str(shallow))
    up = _init(root / "up")
    _commit(up, "base", {"README.md": "up\n"})
    _git("-c", "protocol.file.allow=always", "submodule", "add", str(shallow), "vendor/lib", cwd=up)
    _git("commit", "-q", "-m", "add shallow-backed submodule", cwd=up)

    ev = M.mirror(str(up), "bundle", workroot=tmp_path, policy=_policy())
    assert any(g.startswith("submodule_shallow") for g in ev["gaps"]), ev["gaps"]
    assert ev["submodules"][0]["mirror_shallow"] is True
    assert ev["submodules"][0]["mirror_fsck"] != "ok"


def test_a_submodule_mirror_records_its_own_refs_commits_and_fsck(world, tmp_path):
    ev = M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    sub = ev["submodules"][0]
    assert sub["mirror_fsck"] == "ok" and sub["mirror_shallow"] is False
    assert sub["mirror_refs"] >= 2 and sub["mirror_commits"] >= 2


def test_a_failed_refresh_aborts_instead_of_reporting_the_old_bundle_as_fresh(world, tmp_path):
    """[HIGH] 5: the fetch result was ignored, so a failed update produced a plausible-looking record."""
    first = M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    before = (tmp_path / "bundle" / M.MARKER).read_text(encoding="utf-8")
    shutil.move(str(world["up"]), str(world["root"] / "up-gone"))
    with pytest.raises(M.MirrorError):
        M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    after = (tmp_path / "bundle" / M.MARKER).read_text(encoding="utf-8")
    assert before == after  # the previous record is untouched, not silently re-dated
    assert json.loads(after)["digest"] == first["digest"]


@pytest.mark.parametrize("url", [
    "https://host/x?token=abc123",
    "https://host/x?access_token=abc123",
    "https://host/x?api_key=abc123&page=2",
    "https://host/x?signature=abc123",
    "https://host/x?a=1#access_token=abc123",
    "https://user:pw@host/x?key=abc123",
])
def test_no_secret_survives_redaction(url):
    """[HIGH] 6: query and fragment were kept, so a token in a query string reached the record and the errors."""
    out = M.redact(url)
    assert "abc123" not in out and "pw" not in out.split("@")[0]
    assert "?" not in out and "#" not in out


def test_the_evidence_never_carries_a_query_string(tmp_path):
    """The record keeps scheme, host, port and path only — a query cannot be classified as safe."""
    assert M.redact("https://host/a/b?x=1") == "https://host/a/b"


@pytest.mark.parametrize("url", [
    "https://127.0.0.1/x",
    "https://localhost/x",
    "https://10.1.2.3/x",
    "https://192.168.1.5/x",
    "https://169.254.169.254/latest/meta-data",
    "https://[::1]/x",
])
def test_a_destination_that_is_not_public_is_refused_before_any_connection(url, tmp_path):
    """[HIGH] 7: an https url passed the scheme check whatever it pointed at, metadata endpoints included."""
    with pytest.raises(M.MirrorError) as e:
        M.mirror(url, "bundle", workroot=tmp_path, policy=M.Policy())
    assert "وجهة غير عامة" in str(e.value)


def test_allowing_private_hosts_is_the_only_difference(tmp_path):
    """The refusal above is the policy, not a network accident: with the flag the call proceeds and fails at connect."""
    with pytest.raises(M.MirrorError) as e:
        M.mirror("https://127.0.0.1:1/nope", "bundle", workroot=tmp_path,
                 policy=M.Policy(allow_private_hosts=True))
    assert "وجهة غير عامة" not in str(e.value)


def test_a_submodule_pointing_at_an_internal_address_is_refused(tmp_path):
    root = tmp_path / "internal"
    root.mkdir()
    up = _init(root / "up")
    _commit(up, "base", {"README.md": "up\n"})
    (up / ".gitmodules").write_text('[submodule "meta"]\n\tpath = vendor/meta\n'
                                    '\turl = https://169.254.169.254/vendor.git\n', encoding="utf-8")
    _git("add", ".gitmodules", cwd=up)
    # a real gitlink, so the entry is not merely a .gitmodules line with nothing pointing at it
    _git("update-index", "--add", "--cacheinfo", "160000," + "b" * 40 + ",vendor/meta", cwd=up)
    _git("commit", "-q", "-m", "submodule at a metadata address", cwd=up)
    ev = M.mirror(str(up), "bundle", workroot=tmp_path, policy=_policy())
    assert any(g.startswith("submodule_scheme:") or "وجهة غير عامة" in g for g in ev["gaps"]), ev["gaps"]
    assert ev["submodules"] == [] or ev["submodules"][0]["present"] is False


# ================================================================ second review round (PR #536)
def _two_branch_world(tmp_path):
    """The same submodule NAME and PATH, pointing at a different repository on each branch."""
    root = tmp_path / "twobranch"
    root.mkdir()
    one = _init(root / "lib-one")
    _commit(one, "one", {"which.txt": "one\n"})
    two = _init(root / "lib-two")
    _commit(two, "two", {"which.txt": "two\n"})
    up = _init(root / "up")
    _commit(up, "base", {"README.md": "up\n"})
    _git("-c", "protocol.file.allow=always", "submodule", "add", "../lib-one", "vendor/lib", cwd=up)
    _git("commit", "-q", "-m", "lib -> one", cwd=up)
    main_head = _git("rev-parse", "HEAD", cwd=up).stdout.strip()
    _git("branch", "alt", cwd=up)
    _git("checkout", "-q", "alt", cwd=up)
    _git("rm", "-q", "-f", "vendor/lib", cwd=up)
    shutil.rmtree(up / "vendor", ignore_errors=True)
    shutil.rmtree(up / ".git" / "modules", ignore_errors=True)
    _git("-c", "protocol.file.allow=always", "submodule", "add", "../lib-two", "vendor/lib", cwd=up)
    _git("commit", "-q", "-m", "lib -> two", cwd=up)
    alt_head = _git("rev-parse", "HEAD", cwd=up).stdout.strip()
    _git("checkout", "-q", "main", cwd=up)
    return {"root": root, "up": up, "one": one, "two": two, "main": main_head, "alt": alt_head}


def test_each_branch_is_restored_with_its_own_submodule_record(tmp_path):
    """[HIGH] 1 (round 2): records were collapsed into a dict keyed by name, so one branch's record served both."""
    w = _two_branch_world(tmp_path)
    ev = M.mirror(str(w["up"]), "bundle", workroot=tmp_path, policy=_policy())
    assert ev["gaps"] == [], ev["gaps"]
    # two records for one name, one per gitlink commit
    assert len([e for e in ev["submodules"] if e["path"] == "vendor/lib"]) == 2

    for gone in ("up", "one", "two"):
        shutil.move(str(w[gone]), str(w["root"] / (gone + "-gone")))

    b_main = M.restore(tmp_path / "bundle", tmp_path / "w-main", workroot=tmp_path, policy=_policy(), ref="main")
    b_alt = M.restore(tmp_path / "bundle", tmp_path / "w-alt", workroot=tmp_path, policy=_policy(), ref="alt")
    assert b_main["ok"] is True and b_alt["ok"] is True, (b_main, b_alt)
    assert b_main["head"] == w["main"] and b_alt["head"] == w["alt"]
    assert (tmp_path / "w-main" / "vendor" / "lib" / "which.txt").read_text(encoding="utf-8") == "one\n"
    assert (tmp_path / "w-alt" / "vendor" / "lib" / "which.txt").read_text(encoding="utf-8") == "two\n"
    assert b_main["submodules"][0]["origin_in_bundle"] is True
    assert b_alt["submodules"][0]["origin_in_bundle"] is True
    # and they came from two different mirrors, not one
    assert b_main["submodules"][0]["origin"] != b_alt["submodules"][0]["origin"]


def test_restoring_a_ref_the_mirror_does_not_have_is_refused(tmp_path):
    w = _two_branch_world(tmp_path)
    M.mirror(str(w["up"]), "bundle", workroot=tmp_path, policy=_policy())
    with pytest.raises(M.MirrorError) as e:
        M.restore(tmp_path / "bundle", tmp_path / "w", workroot=tmp_path, policy=_policy(), ref="nope")
    assert "غير موجود" in str(e.value)


def test_a_second_mirror_run_picks_up_a_new_submodule_commit(world, tmp_path):
    """[HIGH] 2 (round 2): an existing submodule mirror was never refreshed, so a moved submodule became a gap."""
    first = M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    sub_mirror = tmp_path / "bundle" / first["submodules"][0]["mirror"]

    new_lib = _commit(world["sub"], "lib v3", {"lib.py": "VERSION = 3\n"})
    _git("-C", str(world["up"] / "vendor" / "sub"), "fetch", "-q", "origin", cwd=world["up"])
    _git("checkout", "-q", new_lib, cwd=world["up"] / "vendor" / "sub")
    _git("add", "vendor/sub", cwd=world["up"])
    _git("commit", "-q", "-m", "bump the submodule", cwd=world["up"])

    second = M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    commits = {e["commit"] for e in second["submodules"]}
    assert new_lib in commits, second["submodules"]  # the branch still pins the old commit, so both are recorded
    assert second["gaps"] == [], second["gaps"]
    assert _git("cat-file", "-e", new_lib + "^{commit}", cwd=sub_mirror, check=False).returncode == 0

    shutil.move(str(world["up"]), str(world["root"] / "up-gone"))
    shutil.move(str(world["sub"]), str(world["root"] / "sub-gone"))
    res = M.restore(tmp_path / "bundle", tmp_path / "restored", workroot=tmp_path, policy=_policy())
    assert res["ok"] is True, res
    assert (tmp_path / "restored" / "vendor" / "sub" / "lib.py").read_text(encoding="utf-8") == "VERSION = 3\n"


def test_verify_catches_a_submodule_mirror_that_lost_history(world, tmp_path):
    """[HIGH] 3 (round 2): verify() only checked the pinned commit exists, so lost history passed."""
    ev = M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    sub = tmp_path / "bundle" / ev["submodules"][0]["mirror"]
    _git("update-ref", "-d", "refs/tags/lib-1.0", cwd=sub)  # the pinned commit is still there
    assert _git("cat-file", "-e", ev["submodules"][0]["commit"] + "^{commit}", cwd=sub, check=False).returncode == 0
    res = M.verify(tmp_path / "bundle", workroot=tmp_path, policy=_policy())
    assert res["matches"] is False
    assert any(g.startswith("submodule_history_drift") for g in res["gaps"]), res["gaps"]


def test_verify_catches_a_submodule_mirror_marked_shallow(world, tmp_path):
    ev = M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    sub = tmp_path / "bundle" / ev["submodules"][0]["mirror"]
    (sub / "shallow").write_text("0" * 40 + "\n", encoding="utf-8")
    res = M.verify(tmp_path / "bundle", workroot=tmp_path, policy=_policy())
    assert res["matches"] is False
    assert any("submodule_history_drift" in g and "shallow" in g for g in res["gaps"]), res["gaps"]


def test_a_late_failure_leaves_the_previous_bundle_untouched(world, tmp_path):
    """[HIGH] 4 (round 2): a fetch that succeeded before a later failure left repo.git changed under old evidence."""
    first = M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    marker_before = (tmp_path / "bundle" / M.MARKER).read_text(encoding="utf-8")
    repo_head_before = _git("rev-parse", "HEAD", cwd=tmp_path / "bundle" / "repo.git").stdout.strip()

    _commit(world["up"], "upstream moved", {"late.txt": "late\n"})
    # the fetch inside the run will now succeed; the expected_sha check fails afterwards
    with pytest.raises(M.MirrorError):
        M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy(), expected_sha=first["commit"]["head"])

    assert (tmp_path / "bundle" / M.MARKER).read_text(encoding="utf-8") == marker_before
    assert _git("rev-parse", "HEAD", cwd=tmp_path / "bundle" / "repo.git").stdout.strip() == repo_head_before
    assert M.verify(tmp_path / "bundle", workroot=tmp_path, policy=_policy())["matches"] is True
    # no staging or trash directories left behind
    leftovers = [p.name for p in tmp_path.iterdir() if p.name.startswith(".bundle.")]
    assert leftovers == [], leftovers


# ================================================================ third review round (PR #536)
def _same_gitlink_two_sources(tmp_path):
    """Same submodule name, path AND gitlink commit, but two different source repositories.

    lib-b is a clone of lib-a, so both keep the identical commit sha — which is exactly the collision the
    (path, commit) key could not tell apart.
    """
    root = tmp_path / "collide"
    root.mkdir()
    a = _init(root / "lib-a")
    _commit(a, "lib", {"which.txt": "same content\n"})
    b = root / "lib-b"
    _git("clone", "-q", str(a), str(b))
    _git("config", "user.name", "T", cwd=b)
    _git("config", "user.email", "t@example.com", cwd=b)
    assert _git("rev-parse", "HEAD", cwd=a).stdout == _git("rev-parse", "HEAD", cwd=b).stdout

    up = _init(root / "up")
    _commit(up, "base", {"README.md": "up\n"})
    _git("-c", "protocol.file.allow=always", "submodule", "add", "../lib-a", "vendor/lib", cwd=up)
    _git("commit", "-q", "-m", "lib <- a", cwd=up)
    main_head = _git("rev-parse", "HEAD", cwd=up).stdout.strip()

    _git("branch", "alt", cwd=up)
    _git("checkout", "-q", "alt", cwd=up)
    # same path, same name, same gitlink sha — only the recorded url changes
    _git("config", "-f", ".gitmodules", "submodule.vendor/lib.url", "../lib-b", cwd=up)
    _git("add", ".gitmodules", cwd=up)
    _git("commit", "-q", "-m", "lib <- b (same commit)", cwd=up)
    alt_head = _git("rev-parse", "HEAD", cwd=up).stdout.strip()
    _git("checkout", "-q", "main", cwd=up)
    assert _git("ls-tree", "HEAD", "vendor/lib", cwd=up).stdout.split()[2] == \
           _git("ls-tree", alt_head, "vendor/lib", cwd=up).stdout.split()[2]
    return {"root": root, "up": up, "a": a, "b": b, "main": main_head, "alt": alt_head}


def test_one_gitlink_two_sources_keeps_two_records_and_restores_each_branch(tmp_path):
    """[HIGH] 1 (round 3): (path, commit) merged two different sources into one record."""
    w = _same_gitlink_two_sources(tmp_path)
    ev = M.mirror(str(w["up"]), "bundle", workroot=tmp_path, policy=_policy())
    assert ev["gaps"] == [], ev["gaps"]
    records = [e for e in ev["submodules"] if e["path"] == "vendor/lib"]
    assert len(records) == 2, records
    assert {e["url"] for e in records} == {"../lib-a", "../lib-b"}
    assert len({e["mirror"] for e in records}) == 2
    assert len({e["commit"] for e in records}) == 1  # same gitlink, deliberately

    for gone in ("up", "a", "b"):
        shutil.move(str(w[gone]), str(w["root"] / (gone + "-gone")))

    r_main = M.restore(tmp_path / "bundle", tmp_path / "w-main", workroot=tmp_path, policy=_policy(), ref="main")
    r_alt = M.restore(tmp_path / "bundle", tmp_path / "w-alt", workroot=tmp_path, policy=_policy(), ref="alt")
    assert r_main["ok"] is True and r_alt["ok"] is True, (r_main, r_alt)
    origin_main = r_main["submodules"][0]["origin"]
    origin_alt = r_alt["submodules"][0]["origin"]
    assert origin_main != origin_alt  # each branch used its own mirror
    assert r_main["submodules"][0]["origin_in_bundle"] is True
    assert r_alt["submodules"][0]["origin_in_bundle"] is True
    # and each mirror is the one recorded for that branch's url
    by_url = {e["url"]: e["mirror"] for e in records}
    assert origin_main.endswith(by_url["../lib-a"])
    assert origin_alt.endswith(by_url["../lib-b"])


def test_an_ambiguous_record_set_refuses_the_restore_without_touching_any_source(tmp_path):
    """[HIGH] 1 (round 3): no heuristic pick — two equally good records must stop the restore."""
    w = _same_gitlink_two_sources(tmp_path)
    M.mirror(str(w["up"]), "bundle", workroot=tmp_path, policy=_policy())
    marker = tmp_path / "bundle" / M.MARKER
    evidence = json.loads(marker.read_text(encoding="utf-8"))
    twin = json.loads(json.dumps([e for e in evidence["submodules"] if e["url"] == "../lib-a"][0]))
    evidence["submodules"].append(twin)  # a second, identical record: nothing can tell them apart
    evidence["digest"] = M.canonical_digest(evidence)  # a self-consistent record, so the ambiguity check is reached
    marker.write_text(json.dumps(evidence, ensure_ascii=False), encoding="utf-8")

    with pytest.raises(M.MirrorError) as e:
        M.restore(tmp_path / "bundle", tmp_path / "w", workroot=tmp_path, policy=_policy(), ref="main")
    assert "التباس" in str(e.value)
    assert not (tmp_path / "w").exists() or not any((tmp_path / "w").iterdir())


def test_a_record_with_a_changed_url_still_refuses(tmp_path):
    """The near-miss case stays a refusal, as it was in round 2."""
    w = _same_gitlink_two_sources(tmp_path)
    M.mirror(str(w["up"]), "bundle", workroot=tmp_path, policy=_policy())
    marker = tmp_path / "bundle" / M.MARKER
    evidence = json.loads(marker.read_text(encoding="utf-8"))
    for e in evidence["submodules"]:
        if e["url"] == "../lib-a":
            # only one record moves: the set stays consistent, the tree now matches neither record
            e["url"] = "../somewhere-else"
            e["url_fp"] = M.url_fingerprint("../somewhere-else")
    evidence["digest"] = M.canonical_digest(evidence)
    marker.write_text(json.dumps(evidence, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(M.MirrorError) as e:
        M.restore(tmp_path / "bundle", tmp_path / "w", workroot=tmp_path, policy=_policy(), ref="main")
    assert "عناوين لا تطابق السجل" in str(e.value)


def test_recovery_after_a_crash_between_the_two_renames(world, tmp_path):
    """[MEDIUM] 2 (round 3): the swap is recoverable, not atomic — and recovery puts the old bundle back."""
    first = M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    bundle = tmp_path / "bundle"
    trash = tmp_path / ".bundle.old-crash"
    os.replace(bundle, trash)  # exactly the state a crash between the two renames leaves

    out = M.recover(bundle, workroot=tmp_path, policy=_policy())
    assert out["action"] == "restored"
    assert out["digest"] == first["digest"]
    assert M.verify(bundle, workroot=tmp_path, policy=_policy())["matches"] is True
    assert not trash.exists()


def test_a_leftover_bundle_is_restored_by_the_next_mirror_run(world, tmp_path):
    first = M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    bundle = tmp_path / "bundle"
    os.replace(bundle, tmp_path / ".bundle.old-crash")
    second = M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    assert second["digest"] == first["digest"]
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".bundle.")] == []


def test_recovery_refuses_an_unsound_leftover(world, tmp_path):
    """An incomplete copy is never adopted, even if it is the only thing left."""
    M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    bundle = tmp_path / "bundle"
    broken = tmp_path / ".bundle.old-broken"
    os.replace(bundle, broken)
    (broken / M.MARKER).unlink()  # no record: cannot be trusted
    with pytest.raises(M.MirrorError) as e:
        M.recover(bundle, workroot=tmp_path, policy=_policy())
    assert "نسخة سليمة" in str(e.value)
    assert not bundle.exists()


def test_recovery_refuses_a_leftover_whose_record_does_not_match_its_content(world, tmp_path):
    M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    bundle = tmp_path / "bundle"
    broken = tmp_path / ".bundle.old-tampered"
    os.replace(bundle, broken)
    evidence = json.loads((broken / M.MARKER).read_text(encoding="utf-8"))
    evidence["commit"]["head"] = "0" * 40  # the record no longer hashes to its own digest
    (broken / M.MARKER).write_text(json.dumps(evidence, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(M.MirrorError):
        M.recover(bundle, workroot=tmp_path, policy=_policy())
    assert not bundle.exists()


def test_a_failed_second_rename_puts_the_previous_bundle_back(world, tmp_path, monkeypatch):
    """[MEDIUM] 2 (round 3): the failure mode the old code left behind: no path, old bundle only in trash."""
    first = M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    bundle = tmp_path / "bundle"
    real = M.os.replace

    def fake(src, dst):
        if str(dst) == str(bundle) and ".staging-" in str(src):
            raise OSError("simulated crash while moving the staged bundle in")
        return real(src, dst)

    monkeypatch.setattr(M.os, "replace", fake)
    with pytest.raises(OSError):
        M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    monkeypatch.undo()

    assert bundle.is_dir()
    assert json.loads((bundle / M.MARKER).read_text(encoding="utf-8"))["digest"] == first["digest"]
    assert M.verify(bundle, workroot=tmp_path, policy=_policy())["matches"] is True


def test_a_successful_refresh_leaves_no_staging_or_trash_directories(world, tmp_path):
    M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    _commit(world["up"], "moved", {"m.txt": "m\n"})
    M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".bundle.")] == []


# ================================================================ fourth review round (PR #536)
def _rewrite(bundle: pathlib.Path, mutate) -> None:
    """Edit the record the way a tamperer would, and re-seal it so the digest check cannot be what catches it."""
    marker = bundle / M.MARKER
    ev = json.loads(marker.read_text(encoding="utf-8"))
    mutate(ev)
    ev["digest"] = M.canonical_digest(ev)
    marker.write_text(json.dumps(ev, ensure_ascii=False), encoding="utf-8")


def test_a_mirror_path_outside_the_bundle_is_refused_before_git_runs(world, tmp_path):
    """[BLOCKER] 1: the record's mirror path was trusted, so an edited record could point at any local repo."""
    w = world
    bundle = tmp_path / "bundle"
    outside = _init(tmp_path / "outside")
    _commit(outside, "outside", {"secret.txt": "DO NOT COPY\n"})
    before = {p.name for p in outside.iterdir()}

    M.mirror(str(w["up"]), bundle, workroot=tmp_path, policy=_policy())
    _rewrite(bundle, lambda ev: ev["submodules"][0].update(mirror="../../outside"))

    with pytest.raises(M.MirrorError) as e:
        M.restore(bundle, tmp_path / "w", workroot=tmp_path, policy=_policy())
    assert ("'..'" in str(e.value)) or ("يخرج من الحزمة" in str(e.value))
    assert (tmp_path / "w" / "vendor" / "sub" / ".git").exists() is False
    assert {p.name for p in outside.iterdir()} == before  # nothing was read from it, let alone cloned


def test_an_absolute_mirror_path_is_refused(world, tmp_path):
    bundle = tmp_path / "bundle"
    outside = _init(tmp_path / "outside")
    _commit(outside, "outside", {"secret.txt": "x\n"})
    M.mirror(str(world["up"]), bundle, workroot=tmp_path, policy=_policy())
    _rewrite(bundle, lambda ev: ev["submodules"][0].update(mirror=str(outside)))
    with pytest.raises(M.MirrorError) as e:
        M.restore(bundle, tmp_path / "w", workroot=tmp_path, policy=_policy())
    assert "مسار مطلق" in str(e.value)


def test_a_dotdot_mirror_path_is_refused(world, tmp_path):
    bundle = tmp_path / "bundle"
    M.mirror(str(world["up"]), bundle, workroot=tmp_path, policy=_policy())
    _rewrite(bundle, lambda ev: ev["submodules"][0].update(mirror="submodules/../../escape.git"))
    with pytest.raises(M.MirrorError) as e:
        M.restore(bundle, tmp_path / "w", workroot=tmp_path, policy=_policy())
    assert "'..'" in str(e.value)


def test_a_symlinked_mirror_that_escapes_the_bundle_is_refused(world, tmp_path):
    bundle = tmp_path / "bundle"
    outside = _init(tmp_path / "outside")
    _commit(outside, "outside", {"secret.txt": "x\n"})
    ev = M.mirror(str(world["up"]), bundle, workroot=tmp_path, policy=_policy())
    mirror_dir = bundle / ev["submodules"][0]["mirror"]
    shutil.rmtree(mirror_dir)
    mirror_dir.symlink_to(outside)  # same relative name, different resolved target

    with pytest.raises(M.MirrorError) as e:
        M.restore(bundle, tmp_path / "w", workroot=tmp_path, policy=_policy())
    assert "يخرج من الحزمة" in str(e.value)


def test_a_record_edited_without_resealing_is_refused(world, tmp_path):
    """The digest must catch an edit to the mirror path: if it did not, the confinement check would be the only one."""
    bundle = tmp_path / "bundle"
    M.mirror(str(world["up"]), bundle, workroot=tmp_path, policy=_policy())
    marker = bundle / M.MARKER
    ev = json.loads(marker.read_text(encoding="utf-8"))
    ev["submodules"][0]["mirror"] = "submodules/elsewhere.git"  # no re-seal
    assert M.canonical_digest(ev) != ev["digest"]
    marker.write_text(json.dumps(ev, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(M.MirrorError) as e:
        M.restore(bundle, tmp_path / "w", workroot=tmp_path, policy=_policy())
    assert "لا يطابق بصمته" in str(e.value)


def test_a_submodule_url_with_a_query_is_refused_rather_than_half_identified(world, tmp_path):
    """[HIGH] 3: redaction drops the query, so a url with a query has no faithful identity."""
    up = _init(tmp_path / "q-up")
    _commit(up, "base", {"README.md": "up\n"})
    (up / ".gitmodules").write_text('[submodule "s"]\n\tpath = vendor/s\n'
                                    '\turl = ../subrepo?ref=main\n', encoding="utf-8")
    _git("add", ".gitmodules", cwd=up)
    _git("update-index", "--add", "--cacheinfo", "160000," + "a" * 40 + ",vendor/s", cwd=up)
    _git("commit", "-q", "-m", "query submodule", cwd=up)

    ev = M.mirror(str(up), "bundle", workroot=tmp_path, policy=_policy())
    assert any(g.startswith("submodule_url_query_refused") for g in ev["gaps"]), ev["gaps"]
    assert ev["submodules"][0]["mirror"] is None
    with pytest.raises(M.MirrorError):
        M.restore(tmp_path / "bundle", tmp_path / "w", workroot=tmp_path, policy=_policy())


def test_two_urls_that_differ_only_in_query_keep_distinct_identities(tmp_path):
    """[HIGH] 3: redacted urls are identical; the fingerprint is what keeps the two sources apart."""
    a, b = M.url_fingerprint("../sub?x=1"), M.url_fingerprint("../sub?x=2")
    assert M.redact("../sub?x=1") == M.redact("../sub?x=2") == "../sub"
    assert a != b
    assert M.url_fingerprint("../sub") != a


def test_recovery_replaces_an_unsound_bundle_with_a_sound_leftover(world, tmp_path):
    """[HIGH] 2: an unsound current bundle used to be kept while the good backup was deleted."""
    if not world["lfs"]:
        pytest.skip("git-lfs غير مثبّت")
    ev = M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    bundle = tmp_path / "bundle"
    backup = tmp_path / ".bundle.old-good"
    shutil.copytree(bundle, backup)
    oid = ev["lfs"]["objects"][0]["oid"]
    (bundle / "lfs" / "objects" / oid[:2] / oid[2:4] / oid).unlink()  # current copy now unsound

    out = M.recover(bundle, workroot=tmp_path, policy=_policy())
    assert out["action"] == "restored"
    assert M.verify(bundle, workroot=tmp_path, policy=_policy())["matches"] is True
    assert not backup.exists()


def test_recovery_keeps_the_backup_when_nothing_sound_can_replace_the_current_bundle(world, tmp_path):
    """An unsound current bundle and an unsound backup: refuse, and delete neither."""
    if not world["lfs"]:
        pytest.skip("git-lfs غير مثبّت")
    ev = M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    bundle = tmp_path / "bundle"
    backup = tmp_path / ".bundle.old-also-bad"
    shutil.copytree(bundle, backup)
    oid = ev["lfs"]["objects"][0]["oid"]
    for root in (bundle, backup):
        (root / "lfs" / "objects" / oid[:2] / oid[2:4] / oid).unlink()
    with pytest.raises(M.MirrorError) as e:
        M.recover(bundle, workroot=tmp_path, policy=_policy())
    assert "لا نسخة سليمة" in str(e.value)
    assert backup.exists() and bundle.exists()


def test_a_leftover_that_lost_an_lfs_object_is_not_adopted(world, tmp_path):
    if not world["lfs"]:
        pytest.skip("git-lfs غير مثبّت")
    ev = M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    bundle = tmp_path / "bundle"
    backup = tmp_path / ".bundle.old-no-lfs"
    os.replace(bundle, backup)
    oid = ev["lfs"]["objects"][0]["oid"]
    (backup / "lfs" / "objects" / oid[:2] / oid[2:4] / oid).unlink()
    with pytest.raises(M.MirrorError):
        M.recover(bundle, workroot=tmp_path, policy=_policy())
    assert not bundle.exists()


def test_a_leftover_with_a_broken_submodule_mirror_is_not_adopted(world, tmp_path):
    ev = M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    bundle = tmp_path / "bundle"
    backup = tmp_path / ".bundle.old-broken-sub"
    os.replace(bundle, backup)
    shutil.rmtree(backup / ev["submodules"][0]["mirror"])
    with pytest.raises(M.MirrorError):
        M.recover(bundle, workroot=tmp_path, policy=_policy())
    assert not bundle.exists()


def test_a_sound_current_bundle_still_cleans_leftovers(world, tmp_path):
    M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    bundle = tmp_path / "bundle"
    leftover = tmp_path / ".bundle.staging-old"
    shutil.copytree(bundle, leftover)
    out = M.recover(bundle, workroot=tmp_path, policy=_policy())
    assert out["action"] == "cleaned"
    assert not leftover.exists() and bundle.exists()


# ================================================================ fifth review round (PR #536)
# Every case below edits the record AND re-seals it, so the digest is no longer what catches the problem: the
# content behind the record has to disagree with it for the check to work.

def _reseed(bundle: pathlib.Path, mutate) -> None:
    marker = bundle / M.MARKER
    ev = json.loads(marker.read_text(encoding="utf-8"))
    mutate(ev)
    ev["digest"] = M.canonical_digest(ev)
    marker.write_text(json.dumps(ev, ensure_ascii=False), encoding="utf-8")


def test_a_record_with_a_deleted_lfs_entry_is_unsound_even_when_resealed(world, tmp_path):
    if not world["lfs"]:
        pytest.skip("git-lfs غير مثبّت")
    M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    _reseed(tmp_path / "bundle", lambda ev: ev["lfs"].update(objects=[], pointers=0))
    res = M.verify(tmp_path / "bundle", workroot=tmp_path, policy=_policy())
    assert res["matches"] is False
    assert any(g.startswith("lfs_unrecorded") for g in res["gaps"]), res["gaps"]


def test_a_record_with_a_changed_lfs_oid_or_size_is_unsound(world, tmp_path):
    if not world["lfs"]:
        pytest.skip("git-lfs غير مثبّت")
    pristine = M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    real_oid = pristine["lfs"]["objects"][0]["oid"]
    _reseed(tmp_path / "bundle", lambda ev: ev["lfs"]["objects"][0].update(oid="f" * 64))
    res = M.verify(tmp_path / "bundle", workroot=tmp_path, policy=_policy())
    assert res["matches"] is False
    codes = " ".join(res["gaps"])
    assert "lfs_unrecorded" in codes and "lfs_pointer_missing" in codes, res["gaps"]

    # put the real oid back and lie about the size instead
    _reseed(tmp_path / "bundle", lambda ev: ev["lfs"]["objects"][0].update(oid=real_oid, size=1))
    res = M.verify(tmp_path / "bundle", workroot=tmp_path, policy=_policy())
    assert any(g.startswith("lfs_size_mismatch") for g in res["gaps"]), res["gaps"]


def test_an_unrecorded_lfs_object_on_disk_is_detected(world, tmp_path):
    if not world["lfs"]:
        pytest.skip("git-lfs غير مثبّت")
    M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    stray = tmp_path / "bundle" / "lfs" / "objects" / "aa" / "bb" / ("a" * 64)
    stray.parent.mkdir(parents=True, exist_ok=True)
    stray.write_bytes(b"stray")
    res = M.verify(tmp_path / "bundle", workroot=tmp_path, policy=_policy())
    assert res["matches"] is False
    assert any(g.startswith("lfs_extra_object") for g in res["gaps"]), res["gaps"]


def test_a_record_with_a_deleted_submodule_entry_is_unsound_even_when_resealed(world, tmp_path):
    M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    _reseed(tmp_path / "bundle", lambda ev: ev.update(submodules=[]))
    res = M.verify(tmp_path / "bundle", workroot=tmp_path, policy=_policy())
    assert res["matches"] is False
    assert any(g.startswith("submodule_unrecorded") for g in res["gaps"]), res["gaps"]


def test_a_record_with_an_extra_submodule_entry_is_unsound(world, tmp_path):
    M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())

    def add(ev):
        ghost = json.loads(json.dumps(ev["submodules"][0]))
        ghost.update(path="vendor/ghost", commit="9" * 40)
        ev["submodules"].append(ghost)
    _reseed(tmp_path / "bundle", add)
    res = M.verify(tmp_path / "bundle", workroot=tmp_path, policy=_policy())
    assert res["matches"] is False
    assert any(g.startswith("submodule_stale_record") for g in res["gaps"]), res["gaps"]


def test_a_record_with_a_changed_submodule_url_is_unsound(world, tmp_path):
    M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())

    def move(ev):
        e = ev["submodules"][0]
        e["url"], e["url_fp"] = "../elsewhere", M.url_fingerprint("../elsewhere")
    _reseed(tmp_path / "bundle", move)
    res = M.verify(tmp_path / "bundle", workroot=tmp_path, policy=_policy())
    assert res["matches"] is False
    codes = " ".join(res["gaps"])
    assert "submodule_unrecorded" in codes and "submodule_stale_record" in codes, res["gaps"]


def test_a_ref_the_record_does_not_know_is_detected(world, tmp_path):
    M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    _git("branch", "sneaked", world["head"], cwd=tmp_path / "bundle" / "repo.git")
    res = M.verify(tmp_path / "bundle", workroot=tmp_path, policy=_policy())
    assert res["matches"] is False
    assert any(g.startswith("refs_mismatch") and "unrecorded" in g for g in res["gaps"]), res["gaps"]


def test_recover_refuses_a_self_consistent_but_incomplete_copy_and_keeps_the_backup(world, tmp_path):
    """The decisive case: the record is valid, the digest is valid, and the content is not there."""
    if not world["lfs"]:
        pytest.skip("git-lfs غير مثبّت")
    pristine = M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    bundle = tmp_path / "bundle"
    backup = tmp_path / ".bundle.old-pristine"
    shutil.copytree(bundle, backup)

    oid = pristine["lfs"]["objects"][0]["oid"]
    (bundle / "lfs" / "objects" / oid[:2] / oid[2:4] / oid).unlink()
    _reseed(bundle, lambda ev: ev["lfs"].update(objects=[], pointers=0))  # internally consistent, and wrong

    out = M.recover(bundle, workroot=tmp_path, policy=_policy())
    assert out["action"] == "restored"
    assert out["digest"] == pristine["digest"]
    res = M.verify(bundle, workroot=tmp_path, policy=_policy())
    assert res["matches"] is True and res["gaps"] == []
    assert not backup.exists()  # adopted as the bundle, not deleted as junk



# ================================================================ sixth review round (PR #536)
# Two findings, both against the same standard: what the bundle claims must be a fact about its content, not a
# number that a different content can also produce.

def _lfs_object(bundle: pathlib.Path, oid: str) -> pathlib.Path:
    return bundle / "lfs" / "objects" / oid[:2] / oid[2:4] / oid


def test_an_lfs_object_that_links_out_of_the_bundle_is_refused(world, tmp_path):
    """[HIGH] 1: is_file() and open() follow a symlink, so an object linking outside passed a hash-only check."""
    if not world["lfs"]:
        pytest.skip("git-lfs غير مثبّت")
    ev = M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    bundle = tmp_path / "bundle"
    oid = ev["lfs"]["objects"][0]["oid"]
    outside = tmp_path / "outside.bin"
    shutil.move(str(_lfs_object(bundle, oid)), str(outside))  # same bytes, same oid, outside the bundle
    _lfs_object(bundle, oid).symlink_to(outside)

    res = M.verify(bundle, workroot=tmp_path, policy=_policy())
    assert res["matches"] is False
    assert any(g.startswith("lfs_symlink") for g in res["gaps"]), res["gaps"]


def test_recover_does_not_adopt_a_leftover_whose_lfs_object_links_outside(world, tmp_path):
    """[HIGH] 1: recover() decides what to keep, so the same link must not be enough to become the bundle."""
    if not world["lfs"]:
        pytest.skip("git-lfs غير مثبّت")
    ev = M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    bundle = tmp_path / "bundle"
    backup = tmp_path / ".bundle.old-linked"
    os.replace(bundle, backup)
    oid = ev["lfs"]["objects"][0]["oid"]
    outside = tmp_path / "outside.bin"
    shutil.move(str(_lfs_object(backup, oid)), str(outside))
    _lfs_object(backup, oid).symlink_to(outside)

    with pytest.raises(M.MirrorError):
        M.recover(bundle, workroot=tmp_path, policy=_policy())
    assert not bundle.exists()  # nothing sound to adopt, so no copy is put in place


def test_a_truncated_lfs_object_is_a_size_finding_not_only_a_hash_finding(world, tmp_path):
    """[HIGH] 1: the size the pointer declares is compared with the size on disk, independently of the hash."""
    if not world["lfs"]:
        pytest.skip("git-lfs غير مثبّت")
    ev = M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    bundle = tmp_path / "bundle"
    oid = ev["lfs"]["objects"][0]["oid"]
    declared = ev["lfs"]["objects"][0]["size"]
    obj = _lfs_object(bundle, oid)
    obj.write_bytes(obj.read_bytes()[:-1024])

    res = M.verify(bundle, workroot=tmp_path, policy=_policy())
    assert res["matches"] is False
    codes = " ".join(res["gaps"])
    assert f"lfs_disk_size_mismatch:{oid}:{declared - 1024}!={declared}" in codes, res["gaps"]
    assert f"lfs_corrupt:{oid}" in codes, res["gaps"]


def test_the_size_check_uses_the_pointer_not_the_record(world, tmp_path):
    """[HIGH] 1: a genuine object passes at its declared size and fails at any other; the record is not consulted."""
    if not world["lfs"]:
        pytest.skip("git-lfs غير مثبّت")
    ev = M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    oid, declared = ev["lfs"]["objects"][0]["oid"], ev["lfs"]["objects"][0]["size"]
    assert M._lfs_object_problems(tmp_path / "bundle", oid, declared) == []
    off = M._lfs_object_problems(tmp_path / "bundle", oid, declared + 1)
    assert any(p.startswith(f"lfs_disk_size_mismatch:{oid}") for p in off), off


def test_mirror_records_the_ref_fingerprint_of_each_submodule_mirror(world, tmp_path):
    """[HIGH] 2: the counts were recorded; the identity of the ref set is what the record now carries too."""
    ev = M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    sub = ev["submodules"][0]
    mirror = tmp_path / "bundle" / sub["mirror"]
    assert sub["mirror_refs_fp"] == M._refs_fingerprint(M._refs(mirror, _policy()))
    assert len(sub["mirror_refs_fp"]) == 64


def test_a_submodule_mirror_with_the_same_counts_and_another_ref_set_is_refused(world, tmp_path):
    """[HIGH] 2: same ref count, same commit count, the pinned commit present, fsck clean — and another ref set."""
    ev = M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    bundle = tmp_path / "bundle"
    sub = bundle / ev["submodules"][0]["mirror"]
    root_commit = _git("rev-list", "--max-parents=0", "refs/heads/main", cwd=sub).stdout.strip()
    # another ref set with the same shape: one branch and one tag, the same two commits, the pinned one included
    _git("update-ref", "-d", "refs/heads/main", cwd=sub)
    _git("update-ref", "refs/heads/other", root_commit, cwd=sub)

    audit = M._audit_mirror(sub, _policy())
    assert audit["refs"] == ev["submodules"][0]["mirror_refs"]
    assert audit["commits"] == ev["submodules"][0]["mirror_commits"]
    assert audit["fsck"] == "ok" and audit["shallow"] is False

    res = M.verify(bundle, workroot=tmp_path, policy=_policy())
    assert res["matches"] is False
    assert any("submodule_history_drift" in g and "mirror_refs_fp" in g for g in res["gaps"]), res["gaps"]


def test_recover_refuses_a_leftover_with_the_same_counts_and_another_ref_set(world, tmp_path):
    """[HIGH] 2: the swap decision must not rest on counts either."""
    ev = M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    bundle = tmp_path / "bundle"
    backup = tmp_path / ".bundle.old-swapped"
    os.replace(bundle, backup)
    sub = backup / ev["submodules"][0]["mirror"]
    root_commit = _git("rev-list", "--max-parents=0", "refs/heads/main", cwd=sub).stdout.strip()
    _git("update-ref", "-d", "refs/heads/main", cwd=sub)
    _git("update-ref", "refs/heads/other", root_commit, cwd=sub)

    with pytest.raises(M.MirrorError):
        M.recover(bundle, workroot=tmp_path, policy=_policy())
    assert not bundle.exists()


def test_a_record_without_a_ref_fingerprint_is_unsound_even_when_resealed(world, tmp_path):
    """[HIGH] 2: without the fingerprint the ref set is unproven, so a record that only has counts cannot pass."""
    M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    _reseed(tmp_path / "bundle", lambda ev: ev["submodules"][0].pop("mirror_refs_fp", None))
    res = M.verify(tmp_path / "bundle", workroot=tmp_path, policy=_policy())
    assert res["matches"] is False
    assert any(g.startswith("submodule_refs_fingerprint_missing") for g in res["gaps"]), res["gaps"]


def test_a_record_that_drops_the_ref_fingerprint_with_its_counts_is_unsound(world, tmp_path):
    """[HIGH] 7: deleting `mirror_refs` too made the presence test vacuous, so the delete-and-reseal hole returned."""
    M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())

    def drop(ev):
        for key in ("mirror_refs", "mirror_refs_fp"):
            ev["submodules"][0].pop(key, None)
    _reseed(tmp_path / "bundle", drop)
    res = M.verify(tmp_path / "bundle", workroot=tmp_path, policy=_policy())
    assert res["matches"] is False
    assert any(g.startswith("submodule_refs_fingerprint_missing") for g in res["gaps"]), res["gaps"]


def test_recover_refuses_a_leftover_that_dropped_the_ref_fingerprint_with_its_counts(world, tmp_path):
    """[HIGH] 7: the same deletion must not make a leftover admissible through recover()."""
    M.mirror(str(world["up"]), "bundle", workroot=tmp_path, policy=_policy())
    bundle = tmp_path / "bundle"
    backup = tmp_path / ".bundle.old-nofp"
    os.replace(bundle, backup)

    def drop(ev):
        for key in ("mirror_refs", "mirror_refs_fp"):
            ev["submodules"][0].pop(key, None)
    _reseed(backup, drop)
    with pytest.raises(M.MirrorError):
        M.recover(bundle, workroot=tmp_path, policy=_policy())
    assert not bundle.exists()
