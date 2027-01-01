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
    assert build.startswith("python:") and "@sha256:" in build.split(" ", 1)[0] and " AS gawk\n" in build.split("\n", 1)[0] + "\n"
    assert build.split(" ", 1)[0] == final.split("\n", 1)[0]               # same base digest in both stages
    assert "ARG GAWK_VERSION=5.4.2\n" in build and f"ARG GAWK_SHA256={GAWK_SHA256}\n" in build
    # directive 10, E3: two fixed sources and GNU's redirector, the same pinned SHA-256 for all (fetch_pinned.py)
    assert 'RUN fetch_pinned "$GAWK_SHA256" gawk.tar.xz \\\n' in build
    for u in ("https://ftp.gnu.org/gnu/gawk/", "https://mirrors.ocf.berkeley.edu/gnu/gawk/", "https://ftpmirror.gnu.org/gawk/"):
        assert f'"{u}gawk-${{GAWK_VERSION}}.tar.xz"' in build, u
    assert "fetch_pinned" not in stages()[-1]                                # build stage only, not the shipped image
    assert "grep -qx 'ALL TESTS PASSED' /build/check.log" in build        # gawk's own suite must pass
    assert "SOURCE_DATE_EPOCH" in build
    # only the persistent-memory test is left out of the build (seccomp), and CI runs it on the shipped binary
    assert "make check NEED_PMA= >" in build and build.count("NEED_PMA") == 2
    ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert 'docker run --security-opt seccomp=unconfined "${opts[@]}" agos-sandbox /gawk_compat/pma_check.sh /usr/local/bin/gawk' in ci
    # and under the default profile the shipped binary must refuse persistent memory cleanly (gating, no override)
    assert '          docker run "${opts[@]}" agos-sandbox /gawk_compat/pma_refusal_check.sh\n' in ci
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


PATCH = ROOT / "sandbox_worker/gawk_patches/0001-pma-fail-closed.patch"


def test_pma_fail_closed_patch_is_pinned_applied_and_minimal():
    """Directive 2.1: PMA stays in the binary, GAWK_PERSIST_FILE is refused with a clear error instead of SIGSEGV when
    ASLR cannot be disabled. One reviewed patch, pinned by SHA-256, touching only os_disable_aslr()."""
    import hashlib
    data = PATCH.read_bytes()
    build = stages()[0]
    want = re.search(r"^ARG GAWK_PMA_PATCH_SHA256=([0-9a-f]{64})$", build, re.M).group(1)
    assert hashlib.sha256(data).hexdigest() == want
    assert "COPY gawk_patches/0001-pma-fail-closed.patch /build/" in build
    assert '| sha256sum -c -' in build and "patch -p1 --forward" in build and "patch=2.8-2+deb13u1" in build
    text = data.decode()
    files = re.findall(r"^\+\+\+ b/(\S+)", text, re.M)
    assert files == ["posix/gawkmisc.c"]                       # nothing else in gawk (PMA itself) is changed
    added = [l[1:] for l in text.splitlines() if l.startswith("+") and not l.startswith("+++")]
    removed = [l[1:] for l in text.splitlines() if l.startswith("-") and not l.startswith("---")]
    assert any("// do the exec anyway..." in l for l in removed)  # the upstream fall-through is gone
    assert sum("exit(EXIT_FATAL);" in l for l in added) == 3      # refused, exec failed, ASLR still on
    assert any("personality(0xffffffff)" in l for l in added)     # query only: allowed by the default profile
    assert any("ADDR_NO_RANDOMIZE) == 0" in l for l in added)     # forged GAWK_PMA_REINCARNATION is refused
    assert not any("seccomp" in l for l in added)


def test_pma_refusal_check_covers_every_way_a_job_can_set_the_variable():
    sh = (COMPAT / "pma_refusal_check.sh").read_text(encoding="utf-8")
    assert (COMPAT / "pma_refusal_check.sh").stat().st_mode & 0o111
    for path in ("/usr/local/bin/gawk", "/usr/bin/gawk", "/usr/bin/awk"):
        assert path in sh
    for label in ("run 1 run 2 run 3", "empty value", "relative path", "forged GAWK_PMA_REINCARNATION",
                  "exported in a shell", "from python subprocess", "nested: gawk system()", "script file with -f",
                  "--persist option", "heap file untouched", "plain gawk", "gawk -M", "gawk --csv"):
        if label == "run 1 run 2 run 3":
            assert "for run in 1 2 3" in sh
        else:
            assert label in sh, label
    assert 'want_rc' in sh and "expect " in sh and 'exit 1' in sh
