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
