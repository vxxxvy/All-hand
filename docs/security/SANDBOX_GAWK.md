# agos-sandbox: gawk CVE-2026-40468 / CVE-2026-40469 (options, no change made)

Status: **NOT_READY**. These two findings keep `agos-sandbox` blocking. No exception has been created, gawk has not been
removed, and nothing in this document changes the image. The choice belongs to the owner.

## Facts (checked 2026-12-15)

| Item | Evidence |
|---|---|
| Where gawk comes from | `sandbox_worker/Dockerfile` installs it explicitly (`apt-get install ... gawk ...`, since #459). The base `python:3.12-slim@sha256:5b5fe805...` already ships `mawk 1.3.4.20250131-1` as `awk`. |
| Installed version | Debian trixie `gawk 1:5.2.1-2` |
| Who can run it | User code: the sandbox runs `python` or `bash` (`sandbox_worker/jail.py` `LANGUAGES`) in a no-network container, with a per-run uid and `RLIMIT_AS`/`CPU`/`FSIZE`/`NPROC`. A bash job can call `gawk` directly. |
| AGOS's own use | No AGOS code, test or script calls `gawk` (`rg gawk app tests sandbox_worker deploy`: only the Dockerfile line). |
| CVE-2026-40468 | Integer overflow in `builtin.c`: memory exhaustion, and heap metadata overwrite with attacker-controlled bytes. Affects gawk ≤ 5.4.0. Debian: trixie `<no-dsa>` (Minor issue); unstable is unfixed ([Debian tracker](https://security-tracker.debian.org/tracker/CVE-2026-40468)). |
| CVE-2026-40469 | Integer overflow in `do_sub()`; documented as affecting **32-bit builds**. The image is amd64. Same Debian status ([Debian tracker](https://security-tracker.debian.org/tracker/CVE-2026-40469)). |
| Upstream fix | In gawk 5.4.1 and later (`ChangeLog` 2026-04-04/06, `builtin.c (do_sub)`). Latest release is 5.4.2 (2026-11-16). |
| Debian fix | None in any suite (bookworm, trixie, forky and sid are all vulnerable), so an `apt-get upgrade` or a newer python-slim digest does not help. |

## Options

| # | Option | Effect on findings | Behaviour risk | What it needs |
|---|---|---|---|---|
| A | Keep gawk 5.2.1 and wait for Debian | 2 Critical stay; the image stays blocking | none | nothing; the gate stays red |
| B | Drop gawk; bash jobs get the base image's `mawk` as `awk` | 0 | gawk-only features (`gensub`, `strftime`, `asort`, `--csv`, `@include`, `BEGINFILE`, ...) are no longer available to user code | owner decision (it changes the sandbox's capabilities) |
| C | Build gawk 5.4.2 from GNU source (signature-verified) into `/usr/local` | Fixes both CVEs upstream. **The scanner no longer sees gawk**: Syft does not catalog it outside a package, so this would hide it unless the gate is extended (as for Chrome, #551) to require a `cpe:gnu:gawk:<version>` component report | 5.4 changed the default regex matcher to MinRX (NEWS 5.4.0, item 1): a behaviour change for user regexes | gate extension + owner decision |
| D | Backport the two upstream commits onto Debian's 5.2.1 and rebuild the .deb | Fixes the code, but Debian's data marks every version vulnerable, so the scanner keeps reporting it; the gate stays red without an exception | small | not useful without an exception, so **not proposed** |

Recommendation for the owner: **B** if no user workflow needs gawk extensions (AGOS itself does not use them).
Otherwise **A**, keeping the image blocking until Debian ships a fix. **C** is possible, but only together with a gate
extension that makes the new binary visible, never as a way to make the scanner quiet.
