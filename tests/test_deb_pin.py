"""sandbox_worker/deb_pin.sh: snapshot sources and exact, mandatory package versions (all-hand, agos-sandbox)."""
import os
import re
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "sandbox_worker" / "deb_pin.sh"
DOCKERFILES = [ROOT / "Dockerfile", ROOT / "sandbox_worker" / "Dockerfile", ROOT / "toolsmith_runtime" / "Dockerfile"]
SECURITY_SET = {"libc6", "libc-bin", "libssl3t64", "openssl", "openssl-provider-legacy", "passwd", "login.defs"}


def fake_dpkg(tmp_path, packages, *, broken=False, empty_version=False):
    """A dpkg-query that knows only `packages` ({name: (status, version)})."""
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    db = tmp_path / "db"
    db.write_text("".join(f"{n} {s} {v}\n" for n, (s, v) in packages.items()))
    script = bindir / "dpkg-query"
    if broken:
        body = "exit 2\n"
    else:
        body = f"""
fmt=$2; name=$3
line=$(grep "^$name " "{db}") || {{ echo "dpkg-query: no packages found matching $name" >&2; exit 1; }}
set -- $line
case "$fmt" in
  *Status-Status*) printf '%s' "$2" ;;
  *Version*) {"printf ''" if empty_version else 'printf "%s" "$3"'} ;;
esac
"""
    script.write_text("#!/bin/sh\n" + body)
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}"}


def run(args, env=None):
    return subprocess.run(["sh", str(SCRIPT), *args], capture_output=True, text=True, env=env)


GOOD = {"libc6": ("installed", "2.41-12+deb13u6"), "openssl": ("installed", "3.5.10-1~deb13u1")}
SPECS = ["libc6=2.41-12+deb13u6", "openssl=3.5.10-1~deb13u1"]


def test_require_exact_versions_pass(tmp_path):
    r = run(["require", *SPECS], fake_dpkg(tmp_path, GOOD))
    assert r.returncode == 0, r.stderr
    assert "libc6 2.41-12+deb13u6" in r.stdout


def test_require_missing_package_fails(tmp_path):
    r = run(["require", *SPECS, "libssl3t64=3.5.10-1~deb13u1"], fake_dpkg(tmp_path, GOOD))
    assert r.returncode != 0
    # the first check must fire, not only the status check behind it (mutation M1)
    assert r.stderr.strip().splitlines()[-1] == "deb_pin: required package not installed: libssl3t64"


def test_require_removed_package_status_fails(tmp_path):
    pk = {**GOOD, "libc6": ("config-files", "2.41-12+deb13u6")}
    r = run(["require", *SPECS], fake_dpkg(tmp_path, pk))
    assert r.returncode != 0 and "not installed: libc6" in r.stderr


def test_require_older_version_fails(tmp_path):
    pk = {**GOOD, "libc6": ("installed", "2.41-12+deb13u5")}
    r = run(["require", *SPECS], fake_dpkg(tmp_path, pk))
    assert r.returncode != 0 and "required exactly 2.41-12+deb13u6" in r.stderr


def test_require_newer_version_fails(tmp_path):
    # exact pin: a different snapshot must be a deliberate change of the timestamp and versions together
    pk = {**GOOD, "openssl": ("installed", "3.5.11-1~deb13u1")}
    r = run(["require", *SPECS], fake_dpkg(tmp_path, pk))
    assert r.returncode != 0


def test_require_empty_version_fails(tmp_path):
    r = run(["require", *SPECS], fake_dpkg(tmp_path, GOOD, empty_version=True))
    assert r.returncode != 0 and "empty version" in r.stderr


def test_require_dpkg_query_failure_fails(tmp_path):
    r = run(["require", *SPECS], fake_dpkg(tmp_path, GOOD, broken=True))
    assert r.returncode != 0


@pytest.mark.parametrize("spec", ["libc6", "libc6=", "=2.41", ""])
def test_require_malformed_spec_fails(tmp_path, spec):
    r = run(["require", spec], fake_dpkg(tmp_path, GOOD))
    assert r.returncode != 0 and "bad spec" in r.stderr


def test_require_without_specs_fails(tmp_path):
    assert run(["require"], fake_dpkg(tmp_path, GOOD)).returncode != 0


def test_unknown_command_fails():
    assert run(["upgrade"]).returncode != 0
    assert run([]).returncode != 0


def apt_tree(tmp_path, codename="trixie"):
    etc = tmp_path / "apt"
    (etc / "sources.list.d").mkdir(parents=True)
    (etc / "sources.list.d" / "debian.sources").write_text("URIs: http://deb.debian.org/debian\n")
    osr = tmp_path / "os-release"
    osr.write_text(f'ID=debian\nVERSION_CODENAME={codename}\n')
    return {**os.environ, "DEB_PIN_LIST_DIR": str(etc), "DEB_PIN_OS_RELEASE": str(osr)}, etc


def test_sources_writes_snapshot_only(tmp_path):
    env, etc = apt_tree(tmp_path)
    r = run(["sources", "trixie", "20261215T210359Z"], env)
    assert r.returncode == 0, r.stderr
    text = (etc / "sources.list.d" / "debian.sources").read_text()
    assert "deb.debian.org" not in text
    assert "http://snapshot.debian.org/archive/debian/20261215T210359Z" in text
    assert "http://snapshot.debian.org/archive/debian-security/20261215T210359Z" in text
    assert "Suites: trixie-security" in text and "Suites: trixie trixie-updates" in text


@pytest.mark.parametrize("ts", ["latest", "20261215", "2026-12-15T00:00:00Z", "20261215T210359Z/../x", ""])
def test_sources_bad_timestamp_fails(tmp_path, ts):
    env, _ = apt_tree(tmp_path)
    assert run(["sources", "trixie", ts], env).returncode != 0


def test_sources_wrong_codename_fails(tmp_path):
    env, _ = apt_tree(tmp_path, codename="bookworm")
    r = run(["sources", "trixie", "20261215T210359Z"], env)
    assert r.returncode != 0 and "expected 'trixie'" in r.stderr


def test_sources_other_active_source_fails(tmp_path):
    env, etc = apt_tree(tmp_path)
    (etc / "sources.list").write_text("deb http://deb.debian.org/debian trixie main\n")
    assert run(["sources", "trixie", "20261215T210359Z"], env).returncode != 0


def test_sources_extra_sources_file_fails(tmp_path):
    env, etc = apt_tree(tmp_path)
    (etc / "sources.list.d" / "other.sources").write_text("URIs: http://example.invalid\n")
    assert run(["sources", "trixie", "20261215T210359Z"], env).returncode != 0


def dockerfile_stages(path):
    """[(sources, requires)] per FROM stage of the Dockerfile."""
    text = path.read_text().replace("\\\n", " ")
    out = []
    for stage in re.split(r"^FROM ", text, flags=re.M)[1:]:
        src = re.findall(r"deb_pin sources (\S+) (\S+)", stage)
        req = re.findall(r"deb_pin require ((?:[\w.+-]+=\S+\s*)+?)(?:&&|$)", stage)
        out.append((src, [dict(s.split("=", 1) for s in r.split()) for r in req], stage))
    return out


@pytest.mark.parametrize("path", DOCKERFILES, ids=lambda p: str(p.relative_to(ROOT)))
def test_dockerfile_uses_snapshot_and_requires_security_set(path):
    stages = dockerfile_stages(path)
    for src, req, stage in stages:
        if "apt-get" in stage:
            # every stage that installs packages takes them from the snapshot, configured before its first apt-get
            assert src == [("trixie", "20261215T210359Z")]
            assert stage.index("deb_pin sources") < stage.index("apt-get")
            assert len(req) == 1
    src, req, _ = stages[-1]   # the shipped image
    assert len(req) == 1 and SECURITY_SET <= set(req[0])


def test_dockerfiles_agree():
    sets = [dockerfile_stages(p)[-1][1][0] for p in DOCKERFILES]
    assert len(sets) == 3
    assert all({k: s[k] for k in SECURITY_SET} == {k: sets[0][k] for k in SECURITY_SET} for s in sets)


def test_shadow_fix_is_required_in_every_shipped_image():
    """CVE-2026-150246 (shadow): fixed in 1:4.17.5-0+deb13u1, first in debian-security at snapshot 20261215T210359Z
    (snapshot.debian.org first_seen of passwd_4.17.5-0+deb13u1_amd64.deb and login.defs_4.17.5-0+deb13u1_all.deb)."""
    for p in DOCKERFILES:
        req = dockerfile_stages(p)[-1][1][0]
        assert req["passwd"] == req["login.defs"] == "1:4.17.5-0+deb13u1", p
