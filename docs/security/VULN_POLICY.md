# Vulnerability and SBOM policy (supply chain gate)

Status: **in force in CI as job `supply-chain`** (not yet a required check: adding it to the branch rules is an owner
decision, see section 7). Implementation: `app/vuln_gate.py`, tests: `tests/test_vuln_gate.py`.

## 1. What is produced, for which bytes

| Artefact | Tool (pinned) | Bound to |
|---|---|---|
| SBOM of the source dependencies (`requirements*.txt`, `ui/package-lock.json`, workflow actions), CycloneDX JSON | Syft 1.57.2, SHA-256 checked | `commit` = `github.sha` |
| Vulnerability report of that SBOM | Grype 0.122.1, SHA-256 checked | same commit, SBOM SHA-256 |
| Syft JSON SBOM of every registry image in `security/scan-targets.json` (base and direct-use alike) | Syft | the image `@sha256:` digest (`repoDigests`) |
| Syft JSON SBOM of every image built here (`built_images`: all-hand, agos-sandbox, agos-browser, agos-offsite) | Syft `docker:` | commit + local image id (`docker image inspect .Id`) |
| Vulnerability report of each image SBOM (`grype sbom:`): **the gate decides on this** | Grype | SBOM SHA-256; `vuln_gate` refuses it unless imageID, manifestDigest and repoDigests equal the SBOM's and every matched package is in the SBOM |
| Direct scan of the same image (`grype registry:` / `docker:`): cross-check | Grype | must find nothing the SBOM scan missed, otherwise exit 2 (measured 2026-12-15: the SBOM scan is a superset on all six registry images) |
| Each browser binary Syft did not catalog (`--component NAME=PATH=EVIDENCE=REPORT`): evidence `agos.component-evidence/v1` read from one `--network none` container of that image (image id, sha256 of the binary, raw `--version` output), and the Grype report of CPE `google:chrome:<version>` | Grype `cpe:` | the gate lists every known browser binary in the SBOM's file list that no package claims; each must be covered. The evidence image id must be the SBOM's, its sha256 must be the SBOM's digest of that file (Syft with `SYFT_FILE_METADATA_SELECTION=all`), the gate parses the version from the raw output itself and the CPE must carry exactly that version; any mismatch exits 2. Findings count for the image |
| Scanner provenance of every report above (source, image SBOM, direct, component) | `--scanner-version "$GRYPE_VERSION" --scanner-db db-status.json` (required) | each report's `descriptor` must be Grype at exactly that version, its DB `valid` with the same schemaVersion, `built` and `from` (URL + checksum) as `grype db status -o json` of this job (`GRYPE_DB_AUTO_UPDATE=false` after one `grype db update`), and its configuration unfiltered: `only-fixed`/`only-notfixed` false, `ignore-wontfix` empty, no `exclude`, no VEX, and the `ignore` list byte-equal (canonical sha256) to Grype's built-in defaults measured for that version. A hand-written JSON with an empty `matches` exits 2. This is consistency with one pinned scanner and DB in this job, not a cryptographic signature: a party able to run code in the job could still forge it |
| Redacted summary (counts, blocking ids, exceptions used) | `python -m app.vuln_gate` | commit, invocation (argv), report SHA-256 and per-report Grype receipt (source type/target, timestamp), scanner version, DB status and its sha256 |

The scanners are downloaded from their GitHub releases and verified against a SHA-256 written in `ci.yml`
(the same pattern as gitleaks). No GitHub Action from a third party runs in this job. The vulnerability database is
fetched at scan time; its build date is recorded in the summary (it cannot be pinned without losing new advisories).

Why the component row exists: Syft 1.57.2 (latest release) does not catalog Chrome 153 or later
([anchore/syft#5600](https://github.com/anchore/syft/issues/5600)). Measured on 2026-12-15: the SBOM of
`mcr.microsoft.com/playwright/python:v1.66.1-noble` lists `/ms-playwright/chromium-1260/chrome-linux64/chrome` as a
file, but no package, so its scan shows 0 blocking findings whatever Chromium contains. The same gap applies to
`chrome-headless-shell`. Without the component check, a Playwright upgrade would turn the gate green by hiding the
browser. WebKit and FFmpeg builds bundled by Playwright are not cataloged by any tool used here, so their status in
the Playwright image is **UNVERIFIED** (section 7). agos-browser does not ship them: it copies only
`/ms-playwright/chromium-1260` from that image (build stage) onto `ubuntu:noble` pinned by digest, and the build fails if
anything else is under `/ms-playwright`. The Playwright image is still scanned as a target of its own.

## 2. Deterministic rejection rule

| Severity | `source` target (our own dependencies) | `image` target (OCI images) |
|---|---|---|
| Critical | **blocks** (fixed or not) | **blocks** (fixed or not) |
| High | **blocks** (fixed or not) | **blocks when a fix exists** (`fix.state == fixed`); reported otherwise |
| Medium / Low / Negligible / Unknown | reported | reported |

Reason for the High-without-fix difference: in an upstream distribution image a High with no published fix cannot
be remediated by this project except by changing the base image; it is counted in every summary and reviewed at each
base-image bump. In our own dependency list we choose every version, so any High blocks.

What PASS means (report 7, H-7): no Critical (unless waived by a dated exception) and no High that has a published fix.
It does not mean «no High»: an image can pass with dozens of High findings that have no fix (all-hand had 62 at
57000fc0). The gate summary therefore states this next to the verdict and counts the High and Critical findings with
no fix as «reported, not blocking»; that number is the one to watch at each base-image bump. Blocking every High in
images is the stricter option; it is an owner decision, left as is, and would keep the gate red until the upstream
distributions publish fixes.

The verdict is a pure function of (reports, `security/vuln-exceptions.json`, `security/vuln-approvers.json`, date).
No language model participates in the decision; an LLM review may add commentary but can never turn FAIL into PASS.
Malformed input (bad report, bad exceptions file, unknown target kind) exits 2: **fail closed**.

## 3. Scope

`security/scan-targets.json` (schema 2) lists every registry image with its role (`base`: a Dockerfile builds on it;
`direct`: run as is), its consumers (the files that use it) and why, plus every image built here. Policy: **every
registry image is a target on its own, whatever its role**, and every built image is a target too, so a base image is
scanned both alone and through each image derived from it; updating a derived image never removes its base target.

`python -m app.image_inventory` (run first in the `supply-chain` job, and by `tests/test_image_inventory.py`) reads
every tracked file, parsing JSON, TOML and YAML so that only real values count, and fails on: a used image missing
from the targets, a target used nowhere, declared consumers that differ from the real uses, a Dockerfile `FROM` that
is not a `base` target, or a built image without a Dockerfile. `vuln_gate --require-targets` then refuses a run in
which any target was not scanned.

## 3a. Base images: build-only versus run directly (owner decision 2026-12-16)

A base image is **never** removed from the scan: it keeps its own SBOM and Grype report, and its counts and blocking
list stay in every summary (column `counted`, section "base images"). Its blocking findings are left out of the
verdict **only** when the gate proves all of the following in the same run (`app/base_policy.py`, enabled in CI by
`vuln_gate --base-policy <repo root>`, which requires `--require-targets`; without the flag every finding counts):

1. **Never run directly.** Its role in `scan-targets.json` is exactly `["base"]`, `python -m app.image_inventory` is
   clean, and a search of every tracked file finds the image (its `@sha256:` ref, or its `repository:tag` with or
   without a `docker.io/` / `docker.io/library/` prefix) only in Dockerfiles of declared built images, and there
   only as the image of a `FROM` line or the source of `COPY/ADD --from=`. Any other mention is a direct use, reported
   as `path:line`: Python (e.g. `app/toolsmith.py` `DEFAULT_IMAGE`), workflows (`docker run`, `docker pull`,
   `services:`), shell and restore scripts, compose files, tests (including `tests/integration/`), a `RUN` or
   continuation line of a Dockerfile, or a Dockerfile that is not a declared built image. Comment lines run nothing
   and are ignored (the inventory's rule). In Markdown, a line counts when it looks like a command or config
   (`docker`, `podman`, `nerdctl`, `kubectl`, `image:`, `FROM`, `services:`); prose does not.
2. **Every final image built from it proves it.** Each declared built image whose Dockerfile builds on it is in this
   run, bound to its image id (`NAME@sha256:<id>`, `bind_image`), with **0 blocking and 0 waived** findings (a final
   image that is clean only through an exception does not count as clean).
3. **The affected packages are gone.** No (package, version) of the base's blocking findings is in any of those final
   images' SBOMs.

If any point is not proven the base's findings stay blocking and the summary lists why. This does not change a
threshold (section 2), create an exception (section 4) or remove a target (section 3). Negative tests:
`tests/test_base_policy.py` (direct use by digest, by tag, with a registry prefix, in Python, a workflow step, a
workflow service, a restore script, compose, an integration test, a Markdown command, a Dockerfile `RUN` or
continuation line, an undeclared Dockerfile; a final image not scanned, not bound to its digest, with blocking
findings, clean only by an exception, without SBOM, or still containing the affected package; a `direct` role).

Since the owner decision of 2026-12-18 the Python base is no longer run directly: `app/toolsmith.py` runs the built
`agos-toolsmith` (`--pull never`) and CI builds it instead of pulling the base, so the base is judged by rules (a)-(c).
Any new direct use makes it counted again (`tests/test_base_policy.py::test_real_repo_python_slim_is_now_build_only`).

## 4. Exceptions (time-bound, human-approved, one finding on one image)

An entry in `security/vuln-exceptions.json` waives one finding only if **all** hold (enforced by
`app/vuln_gate.py`, `validate_exception` and `exception_status`; tests in `tests/test_vuln_gate.py`):

- every field is present: `id`, `package`, `version`, `target`, `scope`, `reason`, `compensating_controls`, `owner`,
  `created`, `review_by`, `expires`, `approved_by`, `approval_ref` (a missing field is malformed input: exit 2);
- `id`, `package` and `version` equal the finding's exactly;
- `target` is `source` or **one image with its full `@sha256:` digest**, equal to the scan-target name. `null`, `""`,
  `image`, a tag without digest or any wildcard is refused as malformed (exit 2): there is no blanket exception. A
  built image is named by its local image id, so an exception for it lapses at the next rebuild;
- `scope` lists the environments it applies to (`ci`, `staging`, `production`); the gate runs with `--scope`
  (default `ci`) and an exception outside that scope does not apply;
- `reason`, `compensating_controls` and `owner` are non-empty;
- `approved_by` is a login listed in `security/vuln-approvers.json` (today: the owner `vxxxvy` only). That file also
  lists, under `never_approve`, the execution account `reeveero-tech` (it writes the changes, including exception
  entries) and any automation account; the gate refuses to run if a login is in both lists (case-insensitive), so
  the author of a change can never approve its exception. `approval_ref` is `owner/repo#N`, the reviewed PR that added it;
- `created <= review_by <= expires`, `expires - created <= 90` days, `created <= today <= expires`, and
  `today <= review_by` (an overdue review deactivates it).

Anything else is reported as inactive (`not-approved`, `expired`, `review-overdue`, ...) and the finding blocks.
An expired exception is not renewed silently: a new entry with a new approval is required.

The approval is a reviewed pull request protected by CODEOWNERS; it is **not** a cryptographic signature. Whether to
require signed approvals (and with which key) is an owner decision (section 7). No exception exists today, and an
automation account may propose one only in a pull request that leaves it inactive until the owner approves it.

## 5. Where the reports live

- Public repository (`reeveero-tech/All-hand`): **only** the redacted Markdown summary in the job summary. No SBOM,
  scanner JSON or artefact is uploaded from this public repository.
- Private evidence repository (`reeveero-tech/All-hand-private`): the full SBOM and scanner reports per commit,
  under `scans/<commit-sha>/`, with retention as stated in that repository's `RETENTION.md`.

## 6. Baseline measured on 2026-12-13

Local run (before this policy) and CI run 49089664119, job `supply-chain`, commit `cc1997f0` (same pinned tools):

| Target | Critical | High | Blocking under section 2 | Verdict |
|---|---|---|---|---|
| source, `cryptography==44.0.0` (local, before the bump) | 0 | 7 | 7 | FAIL; fixed here by `cryptography==51.0.1` |
| source after the bump (CI) | 0 | 0 | 0 | PASS |
| `python:3.12-slim@5b5fe805...` | 0 | 89 | 31 | FAIL |
| `alpine:3.22@49340b34...` | 1 | 21 | 22 | FAIL |
| `mcr.microsoft.com/playwright/python:v1.49.1-noble@42e251ec...` | 652 | 2083 | 2728 | FAIL |
| `pgvector/pgvector:pg17@5b07d56d...` | 1 | 98 | 9 | FAIL |
| `hashicorp/vault@4e33b126...` (CI only, Vault 1.21.4; replaced by 2.2.2 on 2026-12-15, see VAULT_FINDINGS.md) | 17 | 137 | 141 | FAIL |
| `all-hand` built image | 0 | 89 | 31 | FAIL (inherits python:3.12-slim) |
| `agos-sandbox` built image | 2 | 97 | 36 | FAIL |

Total blocking: 2998. Most of them sit in the playwright base image, which is a two-year-old release (v1.49.1).

2026-12-15: the playwright base moves to `v1.66.0-noble@sha256:3bf4f79e...` (Chromium 160.0.8195.19, Firefox 162.0,
WebKit 27.2). Measured locally with the same pinned tools (Grype DB 2026-12-15T06:25Z): v1.49.1 had 2770 blocking
matches (2757 unique ids, 13 KEV); v1.66.0 has 0 blocking (Critical 0, High 7 without a fix, Medium 2574, Low 52),
counting the Chromium binaries Syft does not catalog through the component check of section 1. The CI run of the
upgrade PR is the evidence that counts; this local figure is not.

The image failures are real and are **not** waived: no exception was created, because only the owner can approve
one. Remediation options (owner decision): move to newer base digests / newer distribution releases, rebuild with
the distribution's security updates, or approve time-bound exceptions entry by entry.

## 7. Owner decisions

1. Add `supply-chain` to the required status checks of `main` once the image findings are resolved or excepted.
2. Choose the remediation route for the base-image findings (section 6).
3. Approve the private evidence workflow that archives the detailed reports.
4. Decide whether exception approvals must be cryptographically signed (today: reviewed PR + CODEOWNERS only).
5. WebKit (`/ms-playwright/webkit-*`) and FFmpeg builds bundled by the Playwright image are not cataloged by
   Syft or Grype, so their vulnerability status is **UNVERIFIED** in that image. Proposed (PR, not merged):
   agos-browser ships Chromium only (`chromium-1260` copied from the digest-pinned Playwright image onto a
   digest-pinned `ubuntu:noble`), so WebKit, Firefox, FFmpeg and the headless shell are absent from the final image.
   The Playwright image remains a scanned build-stage target; its WebKit/FFmpeg stay UNVERIFIED there, and that is
   not evidence of safety.

2026-12-22: the playwright base moves to `v1.66.1-noble` (digest `1d5f6a90…`, pinned in browser_worker/Dockerfile)
(Chromium 161.0.8219.4, revision 1260). Reason: the node 26.15.0 runtime bundled in the playwright 1.66.0 wheel carries
Critical CVE-2026-143945 (fixed in 26.15.1, bundled by 1.66.1). Grype on the 1.66.1 wheel: 0 Critical, 0 High.

## 8. Python dependencies without a fixed release (report 9, M-5 and L-1)

Every Python package of the image, direct or transitive, is pinned with its hashes in `requirements.lock` and installed
with `--require-hashes --no-deps` (Dockerfile). Two builds on different days get the same packages.

| Package | Advisory | Status | Why it is accepted until a fix ships |
|---|---|---|---|
| fpdf2 2.8.5 | CVE-2026-114609, CVE-2026-114610 | **fixed**: pinned to 2.8.9 (2026-12-28) | — |
| pillow 13.0.0 | CVE-2026-137940 (`INT32_MIN / -1` in ImageMath through a crafted TIFF) | **no fixed release** | Pillow comes in through fpdf2, python-pptx, pdfplumber and fastembed. The app never imports `PIL` itself and never calls `ImageMath` (`grep -rn "PIL\|ImageMath" app/` is empty, guarded by `tests/test_audit9.py`). Uploaded documents are opened only in the isolated child of `app/research/documents.py` (CPU, memory and time limits), so a crash there ends that child, not the app. Re-checked by `pip-audit -r requirements.lock` in the private evidence scan; upgrade the pin the day a fixed release exists. |
