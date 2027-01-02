"""Every external container image AGOS builds from or runs is pinned by digest.

A tag (`python:<version>-slim`, `latest`) is a pointer the registry can move: the same recipe can then build or run
different bytes on different days, and no SBOM, scan or receipt describes what actually ran. The environment directive
(docs/environment/ENVIRONMENT_DESIGN.md §2.4) requires `@sha256:` everywhere. This test reads the recipes themselves,
deterministically and offline, so a regression fails CI instead of being caught by review.
"""
import re
from pathlib import Path

from app import toolsmith

ROOT = Path(__file__).resolve().parent.parent
DIGEST = re.compile(r"@sha256:[0-9a-f]{64}$")
# images this repository builds itself and runs locally in CI (docker build -t <name>): not pulled from a registry
LOCAL = {"all-hand", "agos-browser", "agos-sandbox"}
# AUDIT_24 G-H3: the app image ci.yml (job app-image) builds and PUSHES; CI never pulls or runs it by this name. A
# `docker pull` of it is still checked by the first rule below (it must carry a digest).
PUBLISHED = {"ghcr.io/vxxxvy/all-hand"}


def _dockerfiles():
    return sorted(p for p in ROOT.rglob("Dockerfile*") if "node_modules" not in p.parts and ".git" not in p.parts)


def _from_images(path: Path):
    stages, images = set(), []
    for line in path.read_text().splitlines():
        m = re.match(r"^\s*FROM\s+(?:--platform=\S+\s+)?(\S+)(?:\s+AS\s+(\S+))?", line, re.I)
        if m:
            if m.group(1) not in stages:  # FROM <earlier stage> is not a registry image
                images.append(m.group(1))
            if m.group(2):
                stages.add(m.group(2))
    return images


def test_there_are_dockerfiles_to_check():
    names = {str(p.relative_to(ROOT)) for p in _dockerfiles()}
    assert {"Dockerfile", "sandbox_worker/Dockerfile", "browser_worker/Dockerfile", "deploy/offsite/Dockerfile"} <= names


def test_every_dockerfile_base_image_is_pinned_by_digest():
    loose = [f"{p.relative_to(ROOT)}: {img}" for p in _dockerfiles() for img in _from_images(p) if not DIGEST.search(img)]
    assert loose == [], "base images without @sha256 digest:\n" + "\n".join(loose)


def _loose_in_workflow_line(line: str):
    """Registry images on one workflow line that are not pinned (docker pull <img>, or an image token in a docker run /
    continuation line: a reference with a registry path or a tag)."""
    out = []
    m = re.search(r"\bdocker\s+pull\s+(?:-q\s+)?(\S+)", line)
    if m and not DIGEST.search(m.group(1)):
        out.append(m.group(1))
    for tok in re.findall(r"(?<![\w/=.-])([a-z0-9][a-z0-9.-]*(?:/[a-z0-9._-]+)+(?::[\w.-]+)?(?:@sha256:[0-9a-f]{64})?)(?=\s|$)",
                          line):
        if tok in LOCAL or tok in PUBLISHED or tok.startswith(("http", "./")) or "/" not in tok:
            continue
        if re.match(r"^(?:[\w.-]+\.\w+/|hashicorp/|library/|mcr\.|ghcr\.|docker\.io/|quay\.io/)", tok) \
                and not DIGEST.search(tok) and tok not in out:
            out.append(tok)
    return out


def test_the_workflow_check_is_not_vacuous():
    assert _loose_in_workflow_line("      - run: docker pull -q python:3.13") == ["python:3.13"]
    assert _loose_in_workflow_line("            hashicorp/vault:1.21 server -dev") == ["hashicorp/vault:1.21"]
    assert _loose_in_workflow_line("  docker run --rm ghcr.io/org/tool:v1 x") == ["ghcr.io/org/tool:v1"]
    assert _loose_in_workflow_line("            hashicorp/vault@sha256:" + "a" * 64 + " server -dev") == []
    assert _loose_in_workflow_line("        run: docker run --rm all-hand python -c x") == []
    assert _loose_in_workflow_line("      IMAGE: ghcr.io/vxxxvy/all-hand") == []  # published, not pulled
    assert _loose_in_workflow_line("  docker pull ghcr.io/vxxxvy/all-hand") == ["ghcr.io/vxxxvy/all-hand"]


def test_every_image_ci_pulls_or_runs_is_pinned_by_digest():
    loose = [f"{wf.name}:{n}: {img}"
             for wf in sorted((ROOT / ".github" / "workflows").glob("*.yml"))
             for n, line in enumerate(wf.read_text().splitlines(), 1)
             for img in _loose_in_workflow_line(line)]
    assert loose == [], "images in CI without @sha256 digest:\n" + "\n".join(loose)


def test_the_toolsmith_isolation_image_is_built_from_a_pinned_recipe_and_never_pulled():
    """Owner decision 2026-12-18: DEFAULT_IMAGE is agos-toolsmith, a local image built from toolsmith_runtime/Dockerfile
    (base pinned by digest, packages by snapshot). `--pull never`: a missing image fails, a registry is never asked."""
    assert toolsmith.DEFAULT_IMAGE == "agos-toolsmith"
    flags = list(toolsmith.DOCKER_FLAGS)
    assert flags[flags.index("--pull") + 1] == "never"
    assert toolsmith.docker_cmd()[:2] == ["docker", "run"] and "never" in toolsmith.docker_cmd()
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    assert "docker build -q -t agos-toolsmith -f toolsmith_runtime/Dockerfile ." in ci, "CI must build what runs"
    assert all(DIGEST.search(i) for i in _from_images(ROOT / "toolsmith_runtime" / "Dockerfile"))


def test_the_python_base_is_the_same_digest_everywhere():
    """One Python base, one digest: the app, the sandbox and the toolsmith image must not drift apart."""
    bases = {img for p in (ROOT / "Dockerfile", ROOT / "sandbox_worker" / "Dockerfile",
                           ROOT / "toolsmith_runtime" / "Dockerfile") for img in _from_images(p)}
    assert len(bases) == 1 and next(iter(bases)).startswith("python:3.12") and DIGEST.search(next(iter(bases))), bases


def test_image_defaults_in_shell_scripts_are_pinned_by_digest():
    """deploy/ and tests/integration/ scripts name their images in *_IMAGE variables (overridable by env).
    The default must be pinned; an override is the operator's explicit choice."""
    loose = []
    for sh in sorted([*(ROOT / "deploy").rglob("*.sh"), *(ROOT / "tests" / "integration").rglob("*.sh")]):
        text = sh.read_text()
        for n, line in enumerate(text.splitlines(), 1):
            for m in re.finditer(r"\b\w*IMAGE(?:=\"?\$\{\w+:-|=\"?)([^\s\"}]+)", line):
                value = m.group(1)
                if DIGEST.search(value) or value.startswith("$"):  # "$X" is the operator's override, not a default
                    continue
                if BUILT_DEFAULTS.get((str(sh.relative_to(ROOT)), value)) and _builds_here(text, BUILT_DEFAULTS[
                        (str(sh.relative_to(ROOT)), value)]):
                    continue
                loose.append(f"{sh.relative_to(ROOT)}:{n}: {value}")
    assert loose == [], "image defaults without @sha256 digest:\n" + "\n".join(loose)


# A default may instead be an agos-* image the SAME script builds from a repo Dockerfile (whose bases are pinned by
# test_every_dockerfile_base_image_is_pinned_by_digest). Owner decision 2026-12-18: the restore drill runs agos-pgvector.
BUILT_DEFAULTS = {("deploy/restore-check.sh", "agos-pgvector:restore-check"): "pgvector/Dockerfile"}


def _builds_here(text: str, dockerfile: str) -> bool:
    return any(re.search(r"\bdocker\s+build\b", ln) and f"/{dockerfile}" in ln and not ln.lstrip().startswith("#")
               for ln in text.splitlines()) and (ROOT / "deploy" / dockerfile).is_file()


def test_the_restore_drill_defaults_to_the_built_agos_pgvector():
    text = (ROOT / "deploy" / "restore-check.sh").read_text()
    assert "IMAGE=agos-pgvector:restore-check" in text
    assert _builds_here(text, "pgvector/Dockerfile")
    assert "pgvector/pgvector" not in "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
    df = (ROOT / "deploy" / "pgvector" / "Dockerfile").read_text()
    # the restore manifest compares extversion: the drill must carry the documented db image's pgvector (1.0.0)
    assert 'grep -Fx "1.0.0"' in df


# split so that app.image_inventory does not count this test file as a consumer of the image
BASE_DB = "pgvector/pgvector" + ":pg17" + "@sha256:" + "5b07d56d9dff59b4dcfa6bb385f1870c9c4a2f30389bab4444e8d361e0739061"
# what production really runs (docker image inspect of agos-db, 2026-12-22): Debian 12, glibc 2.36, pgvector 0.8.7
PROD_DB_NOW = "pgvector/pgvector" + "@sha256:" + "b513c48566e4777cd3370451400000c78eda6a08131d68f4c31d4a76f27bd8fd"
# the collation-relevant packages of agos-pgvector after the glibc u6 upgrade (glibc 2.41 = collation version 2.41)
PARITY = {"libc6": "2.41-12+deb13u6", "libc-bin": "2.41-12+deb13u6", "locales": "2.41-12+deb13u6",
          "libc-l10n": "2.41-12+deb13u6", "libicu76": "76.1-4", "tzdata": "2026f-0+deb13u1"}
BASE = {**{k: "2.41-12+deb13u5" for k in ("libc6", "libc-bin", "locales", "libc-l10n")},
        "libicu76": "76.1-4", "tzdata": "2026f-0+deb13u1", "postgresql-17": "17.12-1.pgdg13+1"}


def _final_from(df: str) -> str:
    return [ln.split()[1] for ln in df.splitlines() if ln.startswith("FROM ")][-1]


def _arg(df: str, name: str) -> dict:
    return dict(p.split("=", 1) for p in re.search(rf'ARG {name}="([^"]+)"', df).group(1).split())


def test_agos_pgvector_is_built_on_the_glibc_base_with_its_collation_packages():
    # owner decision 2026-12-18, option 1: Debian + glibc; no COLLATE "C", no manifest format change
    df = (ROOT / "deploy" / "pgvector" / "Dockerfile").read_text()
    froms = [ln.split()[1] for ln in df.splitlines() if ln.startswith("FROM ")]
    assert froms == [BASE_DB, BASE_DB], froms  # build stage + final, the same Debian 13 base, nothing else
    assert _arg(df, "PARITY_PINS") == PARITY
    assert _arg(df, "BASE_PINS") == BASE
    assert "agos-pin require $BASE_PINS" in df
    assert df.count("$PARITY_PINS") >= 2  # after apt, final
    assert "apt-mark hold libc6 libc-bin locales libc-l10n" in df
    assert "sha256sum -c /tmp/locale-archive.before" in df  # the compiled locale archive is unchanged by the build
    assert "datcollversion" in df and 'c 2.41"' in df
    code = "\n".join(ln for ln in df.splitlines() if not ln.lstrip().startswith("#"))
    assert "alpine" not in code and "apk " not in code and "golang" not in code
    sql = (ROOT / "deploy" / "backup-manifest.sql").read_text()
    assert not re.search(r"\bcollate\b", sql, re.I), "the manifest format must not change (no COLLATE clause)"
    assert "string_agg(t::text, E'\\n' order by t::text)" in sql
    backups = (ROOT / "deploy" / "BACKUPS.md").read_text()
    assert PROD_DB_NOW.split(":")[-1] in backups  # the real production image is recorded (index digest)


def test_agos_pgvector_postgres_is_built_from_checksummed_source_without_libxml():
    df = (ROOT / "deploy" / "pgvector" / "Dockerfile").read_text()
    assert re.search(r"^ARG PG_SHA256=[0-9a-f]{64}$", df, re.M)
    assert re.search(r"^ARG PGVECTOR_SHA256=[0-9a-f]{64}$", df, re.M)
    assert df.count("ADD --checksum=sha256:${PG_SHA256} ") == 1 and df.count("ADD --checksum=sha256:${PGVECTOR_SHA256} ") == 1
    assert "--without-libxml" in df and "--without-libxslt" in df and "--without-llvm" in df
    assert "! grep -q '^#define USE_LIBXML 1'" in df
    purge = re.search(r"dpkg --purge[^\n]*(?:\n[^\n]*\\)*", df).group(0)
    for p in ("postgresql-17", "postgresql-client-17", "libxml2", "libxslt1.1", "libllvm19", "perl", "perl-base"):
        assert re.search(rf"(?<![\w.-]){re.escape(p)}(?![\w.-])", purge), p
    assert "! find / -xdev \\( -name 'libxml2.so*'" in df
    assert "DEFAULT_PGSOCKET_DIR  \"/var/run/postgresql\"" in df
    assert "listen_addresses = '*'" in df


def test_agos_pgvector_gosu_is_the_setpriv_shim():
    df = (ROOT / "deploy" / "pgvector" / "Dockerfile").read_text()
    assert "COPY --chmod=0755 gosu-shim.sh /usr/local/bin/gosu" in df
    assert "COPY --from=gosu" not in df
    shim = (ROOT / "deploy" / "pgvector" / "gosu-shim.sh").read_text()
    assert 'exec setpriv --reuid="$uid" --regid="$gid" --init-groups -- "$@"' in shim


def test_gosu_shim_fails_closed(tmp_path):
    import subprocess
    shim = str(ROOT / "deploy" / "pgvector" / "gosu-shim.sh")
    assert subprocess.run(["sh", shim, "--version"], capture_output=True, text=True).stdout.startswith("agos-gosu-shim")
    for argv in ([], ["root"], ["root:root", "true"], ["no-such-user-agos", "true"]):
        assert subprocess.run(["sh", shim, *argv], capture_output=True).returncode != 0, argv


def test_agos_pgvector_apt_source_is_one_snapshot_instant_with_exact_versions():
    df = (ROOT / "deploy" / "pgvector" / "Dockerfile").read_text()
    assert re.search(r"^ARG SNAPSHOT=\d{8}T\d{6}Z$", df, re.M)
    assert "-o Dir::Etc::sourcelist=/tmp/snapshot.list -o Dir::Etc::sourceparts=-" in df  # no other (moving) source
    inst = re.search(r"apt-get \$APT install[^&]*", df).group(0)
    pkgs = [w for w in inst.split() if "=" in w and not w.startswith("-")]
    assert pkgs and all(re.fullmatch(r"[a-z0-9.+-]+=[\w.:~+-]+", p) for p in pkgs), pkgs
    assert "upgrade" not in inst and "dist-upgrade" not in df


def test_agos_pin_rejects_other_versions(tmp_path):
    import subprocess
    fake = tmp_path / "dpkg-query"
    fake.write_text('#!/bin/sh\ncase "$*" in *Status*) echo installed;; *) echo 2.41-12+deb13u6;; esac\n')
    fake.chmod(0o755)
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin"}
    pin = str(ROOT / "deploy" / "pgvector" / "pin.sh")
    bad = subprocess.run(["sh", pin, "require", "libc6=2.41-12+deb13u5"], capture_output=True, text=True, env=env)
    assert bad.returncode == 1 and "required exactly 2.41-12+deb13u5" in bad.stderr
    good = subprocess.run(["sh", pin, "require", "libc6=2.41-12+deb13u6"], capture_output=True, text=True, env=env)
    assert good.returncode == 0, good.stderr
    assert subprocess.run(["sh", pin, "require", "libc6"], capture_output=True, env=env).returncode == 1
    assert subprocess.run(["sh", pin, "check", "libc6=1"], capture_output=True, env=env).returncode == 1


def test_a_built_default_needs_the_build_line(tmp_path):
    assert not _builds_here("IMAGE=agos-pgvector:restore-check\n# docker build -f x/pgvector/Dockerfile\n",
                            "pgvector/Dockerfile")
    assert not _builds_here("docker build -f x/nope/Dockerfile\n", "nope/Dockerfile")
