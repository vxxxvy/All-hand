# agos-sandbox: gawk 5.4.2 from the GNU release (CVE-2026-40468 / CVE-2026-40469)

Status: **PARTIALLY_READY**. The owner decided to keep gawk (no switch to mawk) and build a fixed 5.4.x from a
pinned source (owner review of #562/#563). This document records how that is done and what evidence closes it.
Nothing here is an exception or a suppression. The image stays blocking until a CI run of the final SHA shows
`agos-sandbox` at 0 with the gawk components and canaries in the gate summary.

## Facts (checked 2026-12-15)

| Item | Evidence |
|---|---|
| Debian's gawk | trixie `gawk 1:5.2.1-2+b1`. CVE-2026-40468 (integer overflow in `builtin.c`, heap metadata overwrite) and CVE-2026-40469 (`do_sub()`, documented for 32-bit builds) affect gawk ≤ 5.4.0; Debian marks both `<no-dsa>` and no suite has a fix ([Debian tracker](https://security-tracker.debian.org/tracker/CVE-2026-40468), [CVE-2026-40469](https://security-tracker.debian.org/tracker/CVE-2026-40469)). |
| Upstream fix | gawk 5.4.1 and later (`ChangeLog` 2026-04-04/06). Release used: **5.4.2**. |
| Source | `https://ftp.gnu.org/gnu/gawk/gawk-5.4.2.tar.xz`, then `https://mirrors.ocf.berkeley.edu/gnu/gawk/gawk-5.4.2.tar.xz`, then GNU's redirector `https://ftpmirror.gnu.org/gawk/gawk-5.4.2.tar.xz` (directive 10, E3: `sandbox_worker/fetch_pinned.py` keeps only bytes matching the pin), sha256 `b95e4909533b5f988c6b5e5539b3b3ddf76e7d7df02ca2e5b5b7d6f62db78e6a`. Its detached signature `gawk-5.4.2.tar.xz.sig` verifies with the GNU keyring against Arnold Robbins, `D1967C63788713177D861ED7DF597815937EC0D2`. The Dockerfile checks the sha256 and refuses anything else. |
| Who can run it | User code: a bash job in the sandbox (no network, per-run uid, rlimits) can call `awk`/`gawk`. No AGOS code calls gawk. |
| Correction | The previous version of this document listed `--csv` as a gawk 5.2.1 feature. It was added in **5.3.0**: Debian's 5.2.1 rejects it (case `csv-mode` in the corpus). |

## Scanner visibility: two CPE vendors

A binary built from source is in no package database, so Syft does not catalog it and a plain scan would show the
image clean. `app/vuln_gate.py` therefore lists `*/bin/gawk` (and `gawk-X.Y.Z`) files that no package claims as
gaps, like the Chrome binaries of #551, and requires a component report for **each** CPE gawk is known under. NVD
files gawk's CVEs under two vendors, measured with Grype 0.122.1 on the pinned DB:

| CPE | Matches |
|---|---|
| `cpe:2.3:a:gnu:gawk:5.1.0` | CVE-2023-4156 |
| `cpe:2.3:a:gnu:gawk:5.2.1` | none: the 2026 CVEs are not under `gnu` |
| `cpe:2.3:a:fossies:gawk:5.4.0` | CVE-2026-40467, -40468, -40469, -40553 |
| `cpe:2.3:a:fossies:gawk:5.4.2` | none |
| `cpe:2.3:a:gnu:gawk:5.4.2` | none |

A scan of `gnu:gawk` alone would therefore have reported Debian's vulnerable 5.2.1 as clean. The gate requires both,
and per CPE a **canary**: the scan of a version with known CVEs (`KNOWN_VULNERABLE`: `gnu:gawk:5.1.0`,
`fossies:gawk:5.4.0`, `google:chrome:100.0.4896.60`) in the same DB must match at least one CVE. Otherwise a clean
component scan could only mean that the CPE matches nothing (renamed vendor, empty DB), and the gate exits 2. The
version is parsed by the gate itself (`--parse-version`) from the first line of `gawk --version`
(`GNU Awk X.Y.Z, API ...`); the CI helper has no regex of its own. Symbolic links (`/usr/bin/gawk`) are not gaps,
because their target is scanned. Hard links are still gaps.

## Build (sandbox_worker/Dockerfile)

1. Stage `gawk`: same `python:3.12-slim` digest and the same Debian snapshot (`20261215T210359Z`) as the image, with
   exact `-dev` versions (`libgmp-dev 2:6.3.0+dfsg-3`, `libmpfr-dev 4.2.2-1`, `libreadline-dev 8.2-6`).
2. Download, check the sha256, `./configure --prefix=/usr/local --with-mpfr --with-readline` with
   `SOURCE_DATE_EPOCH` set to the mtime of the release's `configure` file, then `make`.
3. `make check` must print `ALL TESTS PASSED` (gawk's own suite, with the locales it needs: en_US, el_GR UTF-8 and
   ISO-8859-7, fr_FR, ja_JP, ru_RU). Locally, without those locales, 5 tests failed (case-check, greek-equiv,
   greek-utf, gsubnulli18n, unicode1). With them, the result was ALL TESTS PASSED.
4. `make install-strip`. The duplicate `gawk-5.4.2` hard link and the man/info pages are dropped.
5. Final image: no Debian `gawk` package (the build fails if one is installed). It has `/usr/local/bin/gawk`, the
   `awk -> gawk` link, the extensions in `/usr/local/lib/gawk`, the awk library in `/usr/local/share/awk` and the
   translations. `/usr/bin/awk` is gawk via Debian alternatives (priority 10, gawk's own, over mawk's 5), and
   `/usr/bin/gawk` exists. The runtime libraries are pinned exactly: `libgmp10`, `libmpfr6`, `libreadline8t64`.
   The version line must be `GNU Awk 5.4.2, API 4.1, PMA Avon 8-g1, (GNU MPFR 4.2.2, GNU MP 6.3.0)`.

## Compatibility (sandbox_worker/gawk_compat)

60 deterministic cases (`cases.py`) cover fields, `FPAT`/`patsplit`, `gensub`/`match` groups, sorting
(`asort`, `asorti`, `sorted-in`), `strftime`/`mktime` in UTC, bitwise functions, `typeof`, `BEGINFILE`/`ENDFILE`,
`getline`, `RS` as a regex and in paragraph mode, `IGNORECASE`, Arabic text (length, substr, regex), exit codes,
`-M` (MPFR), `@load` (`ordchr`, `intdiv`, `readfile`, `filefuncs`), `@include` from AWKPATH (`join`, `round`), and
17 `re-*` cases: intervals, classes, UTF-8 `[[:alpha:]]`, GNU operators (`\<`, `\s`, `\w`, ...), longest
alternation, POSIX submatch, empty star matches, bracket specials, anchors in `gsub`, dynamic regexes, and
backreference-like text in patterns. The
expected outputs were recorded from three binaries:

| Label | Binary |
|---|---|
| `5.2.1` | Debian's `gawk 1:5.2.1-2+b1` (the one shipped until now) |
| `5.4.2` | GNU 5.4.2, default matcher (MinRX) |
| `5.4.2-gnu` | the same with `GAWK_GNU_MATCHERS=1` (the old GNU regex matchers) |

Results:

- `5.4.2` and `5.4.2-gnu` are identical on all 60 cases: no MinRX regression on these regexes.
- `5.2.1` differs from `5.4.2` only on the two cases in `REVIEWED`:
  - `csv-mode`: `--csv` exists in 5.4.2 and not in 5.2.1. This is a capability gained.
  - `intdiv0-parse-time`: a constant division by zero is now reported at parse time (NEWS 5.4.1).
- Any new difference fails `run.py check`.

The final image runs `run.py check` for `/usr/local/bin/gawk` (`5.4.2` and `5.4.2-gnu`) and for `/usr/bin/awk`, with
the shipped libraries. The corpus is bind-mounted and is not left in the image.

## Persistent memory (PMA): refused in the sandbox, fails closed (owner decision, directive 2.1)

Status: gawk's persistent memory (`GAWK_PERSIST_FILE`) is **not offered** by agos-sandbox and is not advertised as a
sandbox capability. PMA stays in the shipped binary (`PMA Avon 8-g1`) and works wherever the kernel lets gawk disable
ASLR (CI step with `seccomp=unconfined`, `pma_check.sh`). No seccomp profile is widened or added, the binary stays
PIE, gawk is not replaced.

### The exact syscall

`posix/gawkmisc.c`, `os_disable_aslr()` in gawk 5.4.2: when `GAWK_PERSIST_FILE` is set and
`GAWK_PMA_REINCARNATION` is not, gawk sets `GAWK_PMA_REINCARNATION=true`, calls
`personality(PER_LINUX | ADDR_NO_RANDOMIZE)`, that is `personality(0x0040000)`, and then `execv("/proc/self/exe")`.
Upstream, if the call fails it prints `warning: personality: Operation not permitted` and **execs anyway**. Docker's
default seccomp profile allows `personality` only for 0x0, 0x8, 0x20000, 0x20008 and 0xffffffff, not 0x0040000
(https://github.com/moby/profiles/blob/main/seccomp/default.json, checked 2026-12-16). gawk 5.2.1 has no
`os_disable_aslr()` and never makes the call.

### The fix: `sandbox_worker/gawk_patches/0001-pma-fail-closed.patch`

Pinned by SHA-256 in the Dockerfile (`GAWK_PMA_PATCH_SHA256`), applied with `patch -p1 --forward` before configure,
and it changes only `os_disable_aslr()`:

1. `personality(ADDR_NO_RANDOMIZE)` refused: `gawk: fatal: persistent memory (GAWK_PERSIST_FILE) is not available
   here: personality(ADDR_NO_RANDOMIZE) was refused (Operation not permitted)`, exit 2. Nothing is mapped; the heap
   file is not touched.
2. `execv("/proc/self/exe")` failed: the same kind of message, exit 2. Upstream would continue with ASLR on.
3. In the re-exec'd process, `personality(0xffffffff)` (a query the default profile allows) must show
   `ADDR_NO_RANDOMIZE`. Otherwise: `... address space randomization is still on`, exit 2. A caller cannot skip the
   check by setting `GAWK_PMA_REINCARNATION` itself.

Why in the binary and not in the jail: the jail's environment is fixed (`server.py _env`), but code inside a job can
set any variable for its own children (shell `export`, `env`, Python `subprocess`, gawk `system()`). Every one of
those paths ends in the same `os_disable_aslr()` code, so the decision is made there, deterministically.

### Measured (2026-12-16)

| Binary | personality(0x0040000) | Result |
|---|---|---|
| GNU 5.4.2 unpatched (PIE) | refused (Docker default in CI, run 49678184244; LD_PRELOAD stub locally) | **SIGSEGV** (rc 139) on reuse of the heap file |
| GNU 5.4.2 + `0001-pma-fail-closed.patch` (shipped) | refused (stub that mimics the default profile's rules) | exit 2 with the message, every run; `pma_refusal_check.sh`: PASS |
| same, unpatched, same script (negative control) | refused | FAIL: rc 0 then 139 |
| GNU 5.4.2 + patch | allowed (host) | PMA works: 1, 2, 3 on one heap file; `make check` (pma included): ALL TESTS PASSED |
| Debian 5.2.1 (`1:5.2.1-2+b1`, shipped before) | never called | works under the default profile (CI, `pma-study.json`) |

`gawk_compat/pma_refusal_check.sh` runs in CI on the shipped image under the default profile (gating). It covers:
- the binary as `/usr/local/bin/gawk`, `/usr/bin/gawk`, `/usr/bin/awk`, `awk` and `gawk`, three times each on the
  same file;
- a missing file, an empty value and a relative path;
- a forged `GAWK_PMA_REINCARNATION` (two values);
- a shell `export`, a Python subprocess, a nested gawk `system()`, `-f` script files and `--persist`;
- the heap file left untouched;
- plain gawk, `-M` and `--csv` still working.

### Threat analysis of allowing personality(0x0040000) (not done)

What it grants: the process (and what it execs) runs with ASLR off. That is exactly a weaker mitigation for the
untrusted code the sandbox runs: addresses of the binary, libraries, stack and heap become predictable, which makes
memory-corruption exploits (gawk has had them: CVE-2026-40467/-40468/-40469) much easier. The personality is inherited
across `fork`/`exec`, so any job could call it once and run every later program without ASLR, not only gawk.
Seccomp rules are per value, so an allow rule could be limited to 0x0040000; it would still disable ASLR for the whole
job. No kernel privilege, capability or namespace escape is involved. The cost is defence in depth, not isolation.
The patch adds no capability: it only turns an upstream fall-through (crash) into a refusal.

Rejected by the owner: a non-PIE build, which worked in a local test but takes ASLR away from gawk's code for every
job; widening seccomp; removing PMA; mawk.

The runtime seccomp profile of the production sandbox container is defined on the server, not in this repository:
it is UNVERIFIED here and assumed to be Docker's default. With any other profile the patch still fails closed.

## strftime test race: `sandbox_worker/gawk_patches/0002-strftime-race-guard.patch` (R17-2, 2027-01-02)

Observed: CI run 53263183563 (`main@fa1e90ca`, job `test`, image build) printed `1 TESTS FAILED`. The diff in the
same log: `strftime.ok` (from `date`) `Sat Jan  2 07:33:35 GMT 2027`, `_strftime` (from gawk) `07:33:34`. The same
build passed on `bb34177d` (run 53254223437).

Cause, from source: `do_strftime()` with no timestamp calls `time()` (`builtin.c:857` in gawk-5.4.2), which glibc
serves from the coarse realtime clock; `date` reads `clock_gettime(CLOCK_REALTIME)`. Measured on glibc 2.43:
`time()` called after `clock_gettime()` returned the previous second at `.003464304` past the boundary (3 of
3,032,902 iterations). The upstream guard in `test/strftime.awk` loops until two `strftime()` reads agree, so it cannot
see `time()` lagging `date`.

Fix: the guard also requires `sd == after` (date's line equals strftime's). Only `test/strftime.awk` changes; no
gawk source, no test removed, `ALL TESTS PASSED` still required. A strftime that is really wrong never matches date,
so after `maxtries` the test still fails. `gawk_compat/strftime_guard_check.sh` runs in the build before the suite
with the built gawk: original test + replayed race FAIL, patched + replayed race PASS, patched + date one day ahead
FAIL. On a suite failure the build now prints the failing test names and every diff.

## Closure evidence (to be filled from CI of the final SHA)

| Condition | Evidence |
|---|---|
| Official source, sha256 | Dockerfile `GAWK_SHA256` (above) |
| Reproducible build | pinned base digest, snapshot, exact package versions, `SOURCE_DATE_EPOCH`; binary sha256 printed by the build and recorded by the gate's component evidence |
| Binary scanned in the final image | gate summary: `agos-sandbox` components `gnu:gawk:5.4.2` and `fossies:gawk:5.4.2` plus their canaries |
| Binary hash, SBOM, scan, image digest, commit | gate summary JSON (component `sha256`, `sbom_sha256`, `report_sha256`, image id, `commit`) |
| Compatibility and MinRX tests | `run.py check` steps in the build; `tests/test_sandbox_gawk.py` |
| No exception or suppression | `security/vuln-exceptions.json` unchanged |
