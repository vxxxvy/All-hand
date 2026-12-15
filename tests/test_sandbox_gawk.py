"""agos-sandbox ships gawk 5.4.2 built from the GNU release (docs/security/SANDBOX_GAWK.md), not Debian's 5.2.1 and
not mawk. These checks pin the build recipe and the recorded compatibility corpus."""
from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DF = (ROOT / "sandbox_worker/Dockerfile").read_text(encoding="utf-8")
COMPAT = ROOT / "sandbox_worker/gawk_compat"
# sha256 of gawk-5.4.2.tar.xz, whose detached signature gawk-5.4.2.tar.xz.sig verifies with the GNU keyring
# (Arnold Robbins, D1967C63788713177D861ED7DF597815937EC0D2)
GAWK_SHA256 = "b95e4909533b5f988c6b5e5539b3b3ddf76e7d7df02ca2e5b5b7d6f62db78e6a"


def stages():
    return re.split(r"^FROM ", DF, flags=re.M)[1:]


def test_gawk_is_built_from_the_verified_release_in_a_separate_stage():
    build, final = stages()
    assert build.startswith("python:3.12-slim@sha256:") and " AS gawk\n" in build.split("\n", 1)[0] + "\n"
    assert build.split(" ", 1)[0] == final.split("\n", 1)[0]               # same base digest in both stages
    assert "ARG GAWK_VERSION=5.4.2\n" in build and f"ARG GAWK_SHA256={GAWK_SHA256}\n" in build
    assert "https://ftp.gnu.org/gnu/gawk/gawk-{v}.tar.xz" in build and "if got != want" in build
    assert "grep -qx 'ALL TESTS PASSED' /build/check.log" in build        # gawk's own suite must pass
    assert "SOURCE_DATE_EPOCH" in build
    # only the persistent-memory test is left out of the build (seccomp), and CI runs it on the shipped binary
    assert "make check NEED_PMA= >" in build and build.count("NEED_PMA") == 2
    ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert 'docker run --security-opt seccomp=unconfined "${opts[@]}" agos-sandbox /pma_check.sh /usr/local/bin/gawk' in ci
    assert (COMPAT / "pma_check.sh").stat().st_mode & 0o111


def test_final_image_has_no_debian_gawk_and_awk_is_gawk():
    final = stages()[-1]
    apt = re.search(r"apt-get install[^&]*", final.replace("\\\n", " ")).group(0).split()
    assert "gawk" not in apt and "mawk" not in apt and "original-awk" not in apt
    assert "COPY --from=gawk /out/usr/local/ /usr/local/" in final
    assert "update-alternatives --install /usr/bin/awk awk /usr/local/bin/gawk 10" in final
    assert "! dpkg-query -W gawk" in final
    assert "'GNU Awk 5.4.2, API 4.1, PMA Avon 8-g1, (GNU MPFR 4.2.2, GNU MP 6.3.0)'" in final
    for label in ("5.4.2", "5.4.2-gnu"):
        assert f"run.py check /usr/local/bin/gawk {label}" in final
    assert "run.py check /usr/bin/awk 5.4.2" in final


def _run_module():
    spec = importlib.util.spec_from_file_location("gawk_compat_run", COMPAT / "run.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_compat_corpus_differences_are_only_the_reviewed_ones():
    exp = json.loads((COMPAT / "expected.json").read_text(encoding="utf-8"))
    old, new, gnu = exp["5.2.1"], exp["5.4.2"], exp["5.4.2-gnu"]
    assert set(old) == set(new) == set(gnu) and len(new) >= 60
    assert new == gnu                                   # MinRX (default) and GNU matchers agree on every case
    diff = {k for k in old if old[k] != new[k]}
    assert diff == set(_run_module().REVIEWED)
    for case in ("mpfr-bignum", "load-ordchr", "load-filefuncs", "include-libjoin", "re-backref-in-pattern", "re-dynamic"):
        if case in new:
            assert new[case]["exit"] == 0 and old[case] == new[case]
    assert new["mpfr-bignum"]["stdout"].startswith("1267650600228229401496703205376\n")


def test_pma_stays_unavailable_without_a_new_seccomp_profile():
    """Owner decision (directive 8.2): no seccomp widening. The only non-default profile anywhere is `unconfined` for
    the CI test container of the shipped binary; the study runs on Docker's default profile; the doc says PMA is not
    offered and names the exact syscall."""
    ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert re.findall(r"seccomp=(\S+)", ci) == ["unconfined"]
    tracked = [p for p in ROOT.rglob("*.json") if ".git" not in p.parts and "node_modules" not in p.parts]
    assert not [p for p in tracked if '"defaultAction"' in p.read_text(encoding="utf-8", errors="replace")], \
        "no seccomp profile may be added without the owner's explicit approval"
    study = ci.split("study: gawk persistent memory under Docker's default seccomp profile")[1].split("\n      - ")[0]
    assert "if: always()" in study and "--security-opt" not in study
    assert "gawk=1:5.2.1-2+b1" in study
    doc = (ROOT / "docs/security/SANDBOX_GAWK.md").read_text(encoding="utf-8")
    assert "**not offered**" in doc and "personality(0x0040000)" in doc
