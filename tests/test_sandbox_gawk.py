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


STRFTIME_PATCH = ROOT / "sandbox_worker/gawk_patches/0002-strftime-race-guard.patch"
GUARD_CHECK = COMPAT / "strftime_guard_check.sh"


def test_strftime_race_guard_patch_is_pinned_test_only_and_keeps_the_assertion():
    """R17-2 (run 53263183563): gawk's strftime test failed with date one second ahead of strftime(). strftime() reads
    time() (glibc coarse clock), date reads clock_gettime(CLOCK_REALTIME); the upstream guard compares two time()
    reads only. The patch adds date's line to the guard, changes nothing in gawk itself and drops no test."""
    import hashlib
    data = STRFTIME_PATCH.read_bytes()
    build = stages()[0]
    want = re.search(r"^ARG GAWK_STRFTIME_PATCH_SHA256=([0-9a-f]{64})$", build, re.M).group(1)
    assert hashlib.sha256(data).hexdigest() == want
    assert "COPY gawk_patches/0002-strftime-race-guard.patch gawk_compat/strftime_guard_check.sh /build/" in build
    assert "cp test/strftime.awk /build/strftime.orig.awk" in build            # original kept for the control
    assert "grep -q 'before == after && sd == after' test/strftime.awk" in build
    text = data.decode()
    assert re.findall(r"^\+\+\+ b/(\S+)", text, re.M) == ["test/strftime.awk"]   # test suite only
    code = lambda sign: [l[1:].strip() for l in text.splitlines()
                         if l.startswith(sign) and not l.startswith(sign * 3) and not l[1:].strip().startswith("#")]
    assert code("-") == ["if (before == after) {"] and code("+") == ["if (before == after && sd == after) {"]
    # the guard runs before the suite, and the suite condition is unchanged
    assert build.index("strftime_guard_check.sh ./gawk /build/strftime.orig.awk test/strftime.awk") \
        < build.index("make check NEED_PMA=")
    assert "grep -qx 'ALL TESTS PASSED' /build/check.log" in build and "continue-on-error" not in build


def test_gawk_suite_failure_names_the_failing_tests_and_prints_their_diffs():
    build = stages()[0]
    assert 'echo "gawk failing tests:"' in build and 'diff -u "$b.ok" "$f"' in build
    assert 'echo "gawk test suite failed" >&2; exit 1; }' in build


def test_strftime_guard_check_reproduces_the_race_and_still_fails_a_wrong_strftime(tmp_path):
    """Runs the guard check with any awk that has strftime() against the release's original test and the patched one.
    Case 1 reproduces the CI failure, case 2 is the fix, case 3 shows the patched test still fails a wrong clock."""
    import shutil
    import subprocess
    import pytest
    awk = shutil.which("gawk") or shutil.which("awk")
    if not awk or subprocess.run([awk, "BEGIN{exit strftime(\"%Y\")>0?0:1}"], capture_output=True).returncode:
        pytest.skip("no awk with strftime(); the Docker build runs this check with the built gawk")
    orig = tmp_path / "a/test/strftime.awk"
    orig.parent.mkdir(parents=True)
    orig.write_text(ORIG_STRFTIME_AWK, encoding="utf-8")
    patched_dir = tmp_path / "b"
    shutil.copytree(tmp_path / "a", patched_dir)
    subprocess.run(["patch", "-p1", "--forward", "-i", str(STRFTIME_PATCH)], cwd=patched_dir, check=True,
                   capture_output=True)
    # relative paths from another directory, as the Docker build calls it (./gawk, test/strftime.awk): run
    # 53274721824 failed all three cases because the check ran them from its temporary directory
    build = tmp_path / "build"
    (build / "test").mkdir(parents=True)
    shutil.copy(patched_dir / "test/strftime.awk", build / "test/strftime.awk")
    shutil.copy(orig, build / "strftime.orig.awk")
    (build / "gawk").symlink_to(awk)
    for argv, cwd in (([awk, str(orig), str(patched_dir / "test/strftime.awk")], None),
                      (["./gawk", "strftime.orig.awk", "test/strftime.awk"], build)):
        r = subprocess.run(["sh", str(GUARD_CHECK), *argv], capture_output=True, text=True, timeout=60, cwd=cwd)
        assert r.returncode == 0, r.stdout + r.stderr
        assert "case 1 original+racing: FAIL (expected)" in r.stdout
        assert "case 2 patched+racing: PASS (expected)" in r.stdout
        assert "case 3 patched+wrong: FAIL (expected)" in r.stdout


def test_strftime_guard_check_errors_when_awk_does_not_run(tmp_path):
    """A control that 'fails as expected' because nothing ran is vacuous: a missing or broken awk is exit 2."""
    import subprocess
    t = tmp_path / "t.awk"
    t.write_text("BEGIN { }", encoding="utf-8")
    missing = subprocess.run(["sh", str(GUARD_CHECK), str(tmp_path / "no-gawk"), str(t), str(t)],
                             capture_output=True, text=True, timeout=60)
    assert missing.returncode == 2 and "not" in missing.stderr
    silent = subprocess.run(["sh", str(GUARD_CHECK), "/bin/true", str(t), str(t)],
                            capture_output=True, text=True, timeout=60)
    assert silent.returncode == 2 and "not written" in silent.stderr


# test/strftime.awk from gawk-5.4.2.tar.xz (sha256 above), verbatim, so the control runs without the tarball
ORIG_STRFTIME_AWK = '# strftime.awk ; test the strftime code\n#\n# input is the output of `date\', see Makefile.in\n\nBEGIN {\n\tmaxtries = 10\n\t# On DOS/Windows, DATECMD is set by the Makefile to point to\n\t# Unix-like \'date\' command.\n\tdatecmd = DATECMD\n\tif (datecmd == "")\n\t    datecmd = "date"\n\tfmt = "%a %b %e %H:%M:%S %Z %Y"\n\n\t# loop until before equals after, thereby protecting\n\t# against a race condition where the seconds field might have\n\t# incremented between running date and strftime\n\ti = 0\n\twhile (1) {\n\t\tif (++i > maxtries) {\n\t\t\tprintf "Warning: this system is so slow that after %d attempts, we could never get two sequential invocations of strftime to give the same result!\\n", maxtries > "/dev/stderr"\n\t\t\tbreak\n\t\t}\n\t\tbefore = strftime(fmt)\n\t\tdatecmd | getline sd\n\t\tafter = strftime(fmt)\n\t\tclose(datecmd)\n\t\tif (before == after) {\n\t\t\tif (i > 1)\n\t\t\t\tprintf "Notice: it took %d loops to get the before and after strftime values to match\\n", i > "/dev/stderr"\n\t\t\tbreak\n\t\t}\n\t}\n\tprint sd > "strftime.ok"\n\tprint after > OUTPUT\n}\n'
