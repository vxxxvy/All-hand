"""app/image_inventory.py: every image the repository uses is a scan target, and every target is used.

Covers docs/readiness/BASELINE.md findings 5.1 (MinIO outside the scan, orphan/removed targets, built images not
scanned) and 5.2 (references in JSON/TOML and under tests/ escaped the old check). Each mutation below was shown in
the baseline to pass the old test; here it must fail.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from app import image_inventory as ii

ROOT = Path(__file__).resolve().parents[1]
D1 = "a" * 64
UNREG = f"evil.example/unregistered:1@sha256:{D1}"


# ---- the committed repository ---------------------------------------------------------------------

def test_repository_inventory_is_clean():
    assert ii.check(ROOT) == []


def test_cli_exit_code_on_the_repository():
    r = subprocess.run(["python", "-m", "app.image_inventory"], cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_baseline_gaps_are_now_targets():
    data = ii.load_targets(ROOT)
    refs = {t["ref"].split("@")[0] for t in data["registry_images"]}
    assert {"pgsty/silo:RELEASE.2026-12-16T00-00-00Z-distroless"} <= refs  # used by workflow offsite-backup
    assert not any(r.startswith("atmoz/sftp") for r in refs)  # replaced by agos-sftp-it (deploy/sftp-it)
    assert {b["name"] for b in data["built_images"]} == {"all-hand", "agos-sandbox", "agos-browser", "agos-offsite",
                                                          "agos-toolsmith", "agos-vault-v2",
                                                          "agos-pgvector", "agos-sftp-it"}


def test_every_built_image_is_built_in_ci():
    ci = (ROOT / ".github/workflows/ci.yml").read_text()
    sc = ci.split("\n  supply-chain:")[1]
    assert '["built_images"]' in sc and "--require-targets" in sc and "python -m app.image_inventory" in sc
    assert 'grype "sbom:' in sc and "syft scan" in sc


# ---- a scratch copy of the repository to mutate ----------------------------------------------------

@pytest.fixture()
def repo(tmp_path):
    """A copy of only the files that matter (no .git: every file is scanned)."""
    dst = tmp_path / "r"
    data = ii.load_targets(ROOT)
    files = {ii.TARGETS_FILE}
    for t in data["registry_images"]:
        files |= set(t["consumers"])
    for b in data["built_images"]:
        files.add((Path(b["context"]) / b["dockerfile"]).as_posix())
    for f in files:
        (dst / f).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / f, dst / f)
    for b in data["built_images"]:  # COPY sources must exist in the context; directories as empty placeholders
        df = ROOT / b["context"] / b["dockerfile"]
        for src in ii.dockerfile_copy_sources(df.read_text(encoding="utf-8")):
            for p in (ROOT / b["context"]).glob(src):
                q = dst / p.relative_to(ROOT)
                if p.is_dir():
                    q.mkdir(parents=True, exist_ok=True)
                else:
                    q.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(p, q)
    assert ii.check(dst) == []
    return dst


def _targets(repo: Path) -> dict:
    return json.loads((repo / ii.TARGETS_FILE).read_text())


def _write_targets(repo: Path, data: dict) -> None:
    (repo / ii.TARGETS_FILE).write_text(json.dumps(data, indent=2))


@pytest.mark.parametrize("name,content", [
    ("cfg/x.json", json.dumps({"services": {"a": {"image": UNREG}}})),
    ("cfg/X.JSON", json.dumps([UNREG])),
    ("cfg/x.toml", f'[svc]\nimage = "{UNREG}"\n'),
    ("cfg/x.toml.TOML", f"image = '{UNREG}'\n"),
    ("cfg/x.yaml", f"services:\n  a:\n    image: \"{UNREG}\"\n"),
    ("cfg/x.yml", f"- {UNREG}\n"),
    ("compose.YML", f"x:\n  image: {UNREG} # trailing comment\n"),
    ("tests/integration/x.sh", f'IMG="${{IMG:-{UNREG}}}"\n'),
    ("deploy/x/Dockerfile", f"FROM {UNREG}\n"),
    ("deploy/x/Dockerfile.prod", f"FROM --platform=linux/amd64 {UNREG} AS b\n"),
    ("app/x.py", f'IMAGE = "{UNREG}"\n'),
    ("x.cfg", f"image={UNREG}\n"),
    ("cfg/bad.json", '{"image": "' + UNREG + '",}'),  # unparseable JSON: raw text is searched, not skipped
    ("cfg/bad.toml", f'image = "{UNREG}\n'),
])
def test_unregistered_reference_in_any_format_fails(repo, name, content):
    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    (repo / name).write_text(content)
    errors = ii.check(repo)
    assert any(e.startswith(f"missing: {UNREG}") for e in errors), errors


@pytest.mark.parametrize("name,content", [
    ("cfg/x.toml", f'# image = "{UNREG}"\nother = 1\n'),
    ("cfg/x.yaml", f"# image: {UNREG}\nother: 1\n"),
    ("x.sh", f"  # docker run {UNREG}\necho ok\n"),
    ("deploy/x/Dockerfile", f"# FROM {UNREG}\nFROM scratch\n"),
    ("x.json", json.dumps({"image": "alpine:3.22"})),  # no digest: not a pinned reference (test_image_pins covers tags)
])
def test_comments_and_unpinned_strings_are_not_references(repo, name, content):
    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    (repo / name).write_text(content)
    assert ii.check(repo) == []


def test_binary_files_are_skipped(repo):
    (repo / "blob.bin").write_bytes(b"\0" + UNREG.encode())
    assert ii.check(repo) == []


def test_orphan_target_fails(repo):
    data = _targets(repo)
    data["registry_images"].append({"ref": UNREG, "roles": ["direct"], "consumers": ["nowhere.sh"], "why": "test"})
    _write_targets(repo, data)
    assert any(e.startswith(f"orphan: {UNREG}") for e in ii.check(repo))


def test_removing_a_target_still_used_fails(repo):
    data = _targets(repo)
    minio = next(t for t in data["registry_images"] if t["ref"].startswith("pgsty/silo"))
    data["registry_images"].remove(minio)
    _write_targets(repo, data)
    assert any(e.startswith(f"missing: {minio['ref']}") for e in ii.check(repo))


def test_removing_a_base_target_because_a_derived_image_was_updated_fails(repo):
    data = _targets(repo)
    py = next(t for t in data["registry_images"] if t["ref"].startswith("python:"))
    data["registry_images"].remove(py)
    _write_targets(repo, data)
    errors = ii.check(repo)
    assert any(e.startswith(f"missing: {py['ref']}") for e in errors)
    assert any(f"FROM {py['ref']}" in e and "not a digest-pinned scan target" in e for e in errors)


def test_changed_digest_in_a_consumer_fails(repo):
    df = repo / "deploy/offsite/Dockerfile"
    text = df.read_text()
    old = next(t["ref"] for t in _targets(repo)["registry_images"] if t["ref"].startswith("alpine:"))
    df.write_text(text.replace(old, old[:-1] + ("0" if old[-1] != "0" else "1")))
    errors = ii.check(repo)
    assert any(e.startswith("missing: " + old.split("@")[0] + "@") for e in errors)


def test_new_consumer_must_be_declared(repo):
    (repo / "deploy/new.sh").write_text("docker run " + _targets(repo)["registry_images"][0]["ref"] + "\n")
    assert any(e.startswith("consumers:") for e in ii.check(repo))


def test_removed_consumer_must_be_recorded(repo):
    # alpine:3.25 has several consumers; dropping it from one Dockerfile must be recorded in scan-targets.json
    # (refs come from scan-targets.json: a literal here would itself be a use of the image, app/base_policy.py)
    refs = [t["ref"] for t in _targets(repo)["registry_images"]]
    base = next(r for r in refs if r.startswith("alpine:"))
    other = next(r for r in refs if r.startswith("golang:"))
    df = repo / "deploy/vault/Dockerfile"  # its only alpine use is the runtime stage
    text = df.read_text()
    assert text.count(f"FROM {base}\n") == 1
    df.write_text(text.replace(f"FROM {base}\n", f"FROM {other}\n"))
    errors = ii.check(repo)
    assert any(e.startswith(f"consumers: {base}") for e in errors), errors


def test_last_consumer_removed_makes_target_orphan(repo):
    # pgsty/silo is used only by the offsite round trip
    p = repo / "tests/integration/offsite_roundtrip.sh"
    p.write_text("\n".join(ln for ln in p.read_text().splitlines() if "pgsty/silo" not in ln and "MINIO_IMAGE=" not in ln) + "\n")
    errors = ii.check(repo)
    assert any(e.startswith("orphan: pgsty/silo") for e in errors), errors


def test_the_glibc_db_base_is_a_build_only_target_of_agos_pgvector():
    # owner decision 2026-12-18 (collation compatibility, option 1): agos-pgvector is built FROM the Debian/glibc
    # pgvector image, which stays a registry target of its own. Since 2026-12-22 it is build-only (role base): the
    # parity check uses a golden sheet and the round trips use agos-pgvector; postgres:17-alpine3.25 is gone.
    t = {x["ref"]: x for x in _targets(ROOT)["registry_images"]}
    df = (ROOT / "deploy" / "pgvector" / "Dockerfile").read_text()
    prod = [ln.split()[1] for ln in df.splitlines() if ln.startswith("FROM ")][-1]
    assert prod.startswith("pgvector/pgvector" + ":pg17" + "@sha256:" + "5b07d56d"), prod
    assert prod in t and t[prod]["roles"] == ["base"], t.get(prod)
    assert t[prod]["consumers"] == ["deploy/pgvector/Dockerfile"]
    assert not any(r.startswith("postgres:") for r in t), sorted(t)
    assert any(b["name"] == "agos-pgvector" for b in _targets(ROOT)["built_images"])


def test_built_image_without_dockerfile_fails(repo):
    data = _targets(repo)
    data["built_images"].append({"name": "ghost", "context": "ghost", "dockerfile": "Dockerfile", "build_args": []})
    _write_targets(repo, data)
    assert any(e.startswith("built: ghost has no Dockerfile") for e in ii.check(repo))


def test_base_role_must_match_a_dockerfile(repo):
    data = _targets(repo)
    silo = next(t for t in data["registry_images"] if t["ref"].startswith("pgsty/silo"))
    silo["roles"] = ["base"]
    _write_targets(repo, data)
    assert any(e.startswith("roles: pgsty/silo") for e in ii.check(repo))


def _exceptions():
    p = ROOT / "security" / "vuln-exceptions.json"
    raw = json.loads(p.read_text()) if p.exists() else []
    return raw.get("exceptions", []) if isinstance(raw, dict) else raw


def test_ci_runs_no_official_vault_image_and_v2_is_the_only_vault():
    """Owner decision 2026-12-18: CI's Vault is agos-vault-v2. Decision G4 (2026-12-19): agos-vault-v1 (HashiCorp's
    official binary, 12 blocking findings inside it) is removed, not excluded: no Dockerfile, no target, no step."""
    data = _targets(ROOT)
    assert not any(t["ref"].startswith("hashicorp/vault") for t in data["registry_images"])
    names = {b["name"] for b in data["built_images"]}
    assert "agos-vault-v2" in names and "agos-vault-v1" not in names
    assert not (ROOT / "deploy" / "vault" / "Dockerfile.v1").exists()
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    assert "agos-vault-v2 server -dev" in ci.split("\n  toolsmith-runtime:")[0]  # the test job's key authority
    assert "vault_functional.sh agos-vault-v2 V2" in ci and "agos-vault-v1 V1" not in ci
    assert not any(e.get("target", "").startswith("agos-vault-v1") for e in _exceptions())


def test_multistage_internal_stage_is_not_an_image():
    assert ii.dockerfile_bases("FROM python:3@sha256:" + D1 + " AS build\nFROM build\nFROM scratch\n") == \
        ["python:3@sha256:" + D1]


@pytest.mark.parametrize("mutate", [
    lambda d: d.pop("schema"),
    lambda d: d["registry_images"].append({"ref": "alpine:3.22", "roles": ["base"], "consumers": ["x"], "why": "x"}),
    lambda d: d["registry_images"][0].update(roles=[]),
    lambda d: d["registry_images"][0].update(roles=["final"]),
    lambda d: d["registry_images"][0].update(why=" "),
    lambda d: d["registry_images"][0].update(consumers=[]),
    lambda d: d["registry_images"].append(dict(d["registry_images"][0])),
    lambda d: d["built_images"].append({"name": "x"}),
    lambda d: d["reference_scan"]["exclude"].append({"glob": "tests/**"}),  # an exclusion needs a reason
])
def test_malformed_targets_file_fails_closed(repo, mutate):
    data = _targets(repo)
    mutate(data)
    _write_targets(repo, data)
    with pytest.raises(ii.InventoryError):
        ii.check(repo)
    assert ii.main([str(repo)]) == 2


def test_documented_exclusion_hides_only_its_glob(repo):
    data = _targets(repo)
    data["reference_scan"]["exclude"] = [{"glob": "vendor/**", "why": "third-party snapshot, never built or run"}]
    _write_targets(repo, data)
    (repo / "vendor/a").mkdir(parents=True)
    (repo / "vendor/a/x.json").write_text(json.dumps({"image": UNREG}))
    assert ii.check(repo) == []
    (repo / "vendorx.json").write_text(json.dumps({"image": UNREG}))
    assert any(e.startswith("missing:") for e in ii.check(repo))


# ---- build context: COPY sources must exist where `docker build` will look (CI run 49528015446) ----

def test_offsite_builds_from_the_deploy_context():
    b = next(b for b in _targets(ROOT)["built_images"] if b["name"] == "agos-offsite")
    assert (b["context"], b["dockerfile"]) == ("deploy", "offsite/Dockerfile")  # as tests/integration/offsite_roundtrip.sh


def test_wrong_build_context_fails(repo):
    data = _targets(repo)
    b = next(b for b in data["built_images"] if b["name"] == "agos-offsite")
    b["context"], b["dockerfile"] = "deploy/offsite", "Dockerfile"  # the bug: COPY ../*.sh cannot be found
    _write_targets(repo, data)
    errors = ii.check(repo)
    assert any(e.startswith("built: agos-offsite copies backup-manifest.sql") for e in errors), errors


def test_copied_file_removed_from_context_fails(repo):
    (repo / "browser_worker/safety.py").unlink()
    assert any(e.startswith("built: agos-browser copies safety.py") for e in ii.check(repo))


def test_copy_sources_parser():
    text = "FROM x AS b\nCOPY --chown=1:1 a.sh b/*.py /dst/\nCOPY --from=b /out /out\nADD https://e.x/f /f\n# COPY gone /x\n"
    assert ii.dockerfile_copy_sources(text) == ["a.sh", "b/*.py"]
