# Vault V2 (source build) and V1 (signed release binary)

Status: **CI only.** Owner decision 2026-12-18: CI's Vault is `agos-vault-v2` (the `test` job's sandbox key authority
and the `supply-chain` job's tests); no CI step runs the official image any more and it left `security/scan-targets.json`.
**`agos-vault-v1` was removed on 2026-12-19 (decision G4, section 10): V2 is the only Vault image.** The V1 rows and
measurements below are kept as history.
Using either image outside CI (production key authority) is a separate owner decision. Owner decision recorded in the task:
**V2 is the primary path, V1 the fallback.** Background: [VAULT_FINDINGS.md](VAULT_FINDINGS.md) (27 blocking findings in
the official image: 21 Alpine, 6 Go modules).

Every statement below marked **UNVERIFIED** has no CI run or test output behind it. Section 8 lists the CI runs; the
CI evidence below is from run 49739273118 (commit `3a2207fb`).

| image | Dockerfile | what it is |
|---|---|---|
| `agos-vault-v2` | `deploy/vault/Dockerfile` | Vault 2.2.2 built here from the official source tag, only `apache/thrift` → v0.25.0 and `hashicorp/consul-template` → v0.43.0, on `alpine:3.25` |
| `agos-vault-v1` (removed 2026-12-19, G4) | `deploy/vault/Dockerfile.v1` (deleted) | HashiCorp's own `vault_2.2.2_linux_amd64.zip` (GPG + SHA-256 verified), unchanged, on `alpine:3.25` |
| official | (registry) | `hashicorp/vault:2.2.2` at digest `dfa48c2f…7ad6`: comparison reference of the earlier runs only, no longer run or scanned (2026-12-18) |

The two built images are in `security/scan-targets.json`: under `built_images` (built, SBOM'd with Syft,
scanned with Grype and gated by `app/vuln_gate.py` in the `supply-chain` job), their bases
`golang:1.27.5-alpine3.25@sha256:8a75a689…` and `alpine:3.25@sha256:deacde40…` as registry targets with role `base`
(scanned on their own).

## 1. Source evidence (V2)

| item | value | how it was checked |
|---|---|---|
| repository | https://github.com/hashicorp/vault | |
| tag | `v2.2.2` | `gh api repos/hashicorp/vault/git/ref/tags/v2.2.2` |
| tag type | **lightweight** (the ref points at a commit, not a tag object) | same call: `"object": {"type": "commit"}` |
| tag signature | **none exists**: a lightweight tag cannot carry a signature | recorded as "no tag signature" |
| commit | `c56e7e670bd8c79104c27b6c10138226538a6db2` ("This is an automated pull request to build all artifacts for a release (#32197)", 2026-11-11T18:53:02Z) | |
| commit signature | GitHub: `verified: true`, `reason: valid` (PGP signature by GitHub's web-flow key, committer `GitHub <noreply@github.com>`, author `Vault Automation`) | `gh api repos/hashicorp/vault/commits/c56e7e67…` `.commit.verification`. This proves the commit was made through GitHub's UI/API, not who authorised it. Not verified locally with `git verify-commit`. |
| same commit in the official binary | `vault version` of the official 2.2.2 binary prints `(c56e7e670bd8c79104c27b6c10138226538a6db2)`; its `go version -m` ldflags carry `GitCommit=c56e7e67…` | local run of the signature-verified release binary (2026-12-16) |
| source archive | https://github.com/hashicorp/vault/archive/refs/tags/v2.2.2.tar.gz | |
| archive sha256 | `ba50caa0697675ae2e68eb62eef162c782a72e8de6c756ac339d3def1579eee1` (12 649 552 bytes) | downloaded 2026-12-16; pinned in the Dockerfile (`sha256sum -c`) |
| archive ↔ commit | the archive's pax header `comment=` is `c56e7e67…`; the build fails otherwise | Dockerfile |
| go.mod / go.sum as released | sha256 `5e8d11ed…b262` / `02f97d21…9276` | Dockerfile, before the patch |

Residual risk: GitHub-generated archives are not signed by HashiCorp. The binding is: pinned archive sha256 → embedded
commit id → that commit is GitHub-verified and is the commit HashiCorp's signed release binary reports.

## 2. Dependency patch

`deploy/vault/vault-2.2.2-deps.patch` (sha256 `8aa757246d5fac22dfd2ae14dbec9e865b720d23feb4851c27950d3df37027c1`)
changes exactly two `require` lines and adds their four `go.sum` lines. It is a zero-context diff (`git diff -U0`,
applied with `git apply --unidiff-zero` in the build stage; `git` exists only there): with context, a `go.sum` context
line (`consul/api … h1:…`) is a gitleaks `generic-api-key` false positive. The after-patch sha256 of go.mod and go.sum
are pinned, so a misapplied hunk fails the build.

| module | 2.2.2 | patched | go.sum `h1:` |
|---|---|---|---|
| github.com/apache/thrift (indirect) | v0.24.0 | v0.25.0 (tag commit `27e8a425…`, 2026-09-24) | `6LLlvoPjy8Cc/0b5TYRcTR3RZa2W0at3WQRcOkDwVGs=` |
| github.com/hashicorp/consul-template | v0.42.2-0.20260928065529-0a3d8a62f7ab | v0.43.0 (tag commit `47984bdf…`, 2026-09-10) | `YS+bHJH/reyu9/ROta0fIVKV7LY0reUCSfsU+fnH3zw=` |
| golang.org/x/net | v0.62.0 | v0.64.0 (tag commit `65c284c7…`, 2026-12-08; GO-2026-7051/7052) | see patch |
| golang.org/x/crypto, x/sys, x/term, x/text, x/sync, x/tools, x/mod, x/telemetry | v0.58.0, v0.49.0, v0.47.0, v0.43.0, v0.24.0, v0.51.0, v0.41.0, 2026-09-24 | v0.60.0, v0.50.0, v0.48.0, v0.44.0, v0.25.0, v0.52.0, v0.42.0, 2026-10-09 (required by x/net v0.64.0 / MVS) | see patch |

Produced with `go get github.com/apache/thrift@v0.25.0 github.com/hashicorp/consul-template@v0.43.0` (Go 1.27.5,
GOPROXY=proxy.golang.org, GOSUMDB=sum.golang.org). Minimal version selection changed no other module. Then
`go get golang.org/x/net@v0.64.0` (GO-2026-7051/7052 in the V2 scan of run 49770237985), which raised only the
golang.org/x modules listed above. Patched go.mod / go.sum sha256: `1459c25d…220d` / `4ba9ad00…8c07` (patch
`bc4c144d…3e6d`), checked after the patch, after `go mod download` and after the build. Locally `go mod verify` passed and
`go list -deps .` resolved every package with `-mod=readonly`; the full compile was left to CI (disk limit).

Note on consul-template: the pinned pseudo-version is a commit of 2026-09-28, later than the v0.43.0 tag (2026-09-10).
v0.43.0 is higher in semver, so Go accepts it, but it may not contain that later commit. Locally, `go list -deps .`
resolved and the consul-template consumers (`./command/client/agent/...`, `./command/client/proxy/...`,
`./command/server/agent/...`) compiled with `-mod=readonly`. Vault's Agent/Proxy templating (which is where
consul-template is used) is **not** exercised by the functional test: **UNVERIFIED at runtime**.

Module integrity: `GOFLAGS=-mod=readonly` (nothing can be added to go.mod/go.sum), `GOSUMDB=sum.golang.org` (every new
hash checked against the checksum database), `GOPROXY=https://proxy.golang.org` with no `direct` fallback,
`GONOSUMDB`/`GOPRIVATE`/`GOINSECURE` empty, `go mod verify` after download, `GOPROXY=off` during the build,
`GOTOOLCHAIN=local`.

## 3. Reproducibility (V2)

Flags: `CGO_ENABLED=0 GOOS=linux GOARCH=amd64 GOAMD64=v1`, `-trimpath -buildvcs=false`, ldflags
`-buildid= -X …/version.GitCommit=c56e7e67… -X …/version.BuildDate=2026-11-11T13:53:02Z -X …/version.Version=2.2.2
-X …/version.VersionMetadata=` (the official binary's own ldflags, from its `go version -m`, plus `-buildid=`).

The Dockerfile builds the binary twice: the second time from a copy of the tree at another path
(`/rebuild-at-another-path`) after `go clean -cache`. The build fails unless both sha256 match; the
`reproducible-build:` line of the build log is printed by the CI step "vault: V2 binary built twice with the same
sha256". Result (run 49739273118): `build1 sha256=285ffb02d7b811444d0fa32f0d1dd5b5d875de52ca0dea845d1d2ee58e923782`
= `build2`, and the functional test reports the same sha256 for `/bin/vault` in the final image. Not yet checked:
a rebuild on another runner or day (**UNVERIFIED**). Limits: both builds run on the same runner with the same
module cache and Go toolchain image; this proves path and cache independence, not independence from the builder.
The image (not the binary) is not byte-reproducible: the `adduser` layer has build-time timestamps.

## 4. Findings: base vs final (Critical, or High with a fix = blocking)

From the gate summary of run 49739273118 (same Grype DB for every row). The gate stays red overall (453 blocking
findings, most in pre-existing targets plus V1 and the official image); no exception was added.

| target | blocking | of which OS (apk) | of which Go | notes |
|---|---|---|---|---|
| `golang:1.27.5-alpine3.25` (base of V2 build stage) | 0 (High 9, none with a fix) | 0 | 0 | not shipped |
| `alpine:3.25` (runtime base of V1 and V2) | 0 (High 9, none with a fix) | 0 | 0 | |
| `agos-vault-v2` (final) | **0** (High 10, Medium 6, none with a fix) | 0 | 0 | thrift, consul-template fixed |
| `agos-vault-v1` (final) | **6** (High 16, Medium 6) | 0 | 6 | thrift v0.24.0 ×5 (fix 0.25.0), consul-template ×1 (fix 0.43.0) |
| official `hashicorp/vault:2.2.2` | 27 (High 28, Medium 19) | 21 | 6 | |

V1 cannot be clean: it ships HashiCorp's binary unchanged, so the 6 Go findings stay until HashiCorp rebuilds. No
exception is proposed (`security/vuln-exceptions.json` stays empty), so a V1 with Go findings keeps the gate red.

## 5. Capabilities: what differs from the official image

| | official image | V1 | V2 |
|---|---|---|---|
| Vault binary | HashiCorp's, Go 1.27.4, tag `ui` | HashiCorp's (same binary as the zip) | built here, Go 1.27.5, **no build tags** |
| Web UI (`ui = true`) | yes | yes | **no**: the UI needs the Ember/Node build (`make static-dist`, tag `ui`), not done. API and CLI are unaffected. |
| thrift / consul-template | 0.24.0 / 0.42.2-pre | 0.24.0 / 0.42.2-pre | 0.25.0 / 0.43.0 |
| `-trimpath`, `-buildid=` | no | no | yes |
| base | Alpine 3.24 (+`apk upgrade` at HashiCorp's build time) | alpine:3.25 pinned, no package added | alpine:3.25 pinned, no package added |
| extra packages | `su-exec`, `dumb-init`, `tzdata` (+zlib upgrade) | none | none |
| entrypoint | `docker-entrypoint.sh` (dumb-init, su-exec; default `server -dev`) | `/bin/vault`, default `version` | same as V1 |
| user | `vault` (system user) | `vault` uid/gid 10001 | same |
| mlock | possible with `--cap-add IPC_LOCK` (as the `test` job does) | not possible as non-root: set `disable_mlock = true` (recommended with raft anyway) | same |
| time zones | `tzdata` | none: Vault logs in UTC; only matters for features that take a zone name | same |
| `VAULT_*` env conveniences of the entrypoint (`VAULT_LOCAL_CONFIG`, `VAULT_DEV_*` via `-dev`) | yes | `VAULT_LOCAL_CONFIG` no; Vault's own env vars (incl. `VAULT_DEV_ROOT_TOKEN_ID`) yes | same |
| licence file | `/usr/share/doc/vault/` | `/usr/share/doc/vault/LICENSE` | same |

Plugins: Vault's built-in plugins are compiled in for all three; external plugins work the same way (not tested).

## 6. Functional tests (`tests/integration/vault_functional.sh`)

Run in the `supply-chain` job on the very images it built and scanned (and on the official image), after the gate,
`if: always()`, each step failing the job on its own. Non-dev server, integrated raft storage on a tmpfs, listener on
127.0.0.1 only, `--read-only`, `--cap-drop ALL`, `no-new-privileges`, the image's own non-root user, no privileged
container, no Docker socket. TLS is off on loopback (test scope).

Proved per image: default user non-root; `vault version` is 2.2.2 at commit c56e7e67; init + unseal; AppRole login with
a limited policy; 403 outside the policy (other kv path read and write, policy write, key rotate, raft snapshot);
kv-v2 write/read/versions/metadata; Transit encrypt/decrypt/sign/verify (good and tampered)/rotate with v1 ciphertext
still opening; `vault operator raft snapshot save`; restore with `vault operator raft snapshot restore -force` into a
fresh server (new storage, new init): it seals itself and opens only with the **original** unseal key, then kv v1+v2,
AppRole login, pre-backup Transit ciphertext (v1 and v2) and the policy are all there. Then `tests/test_key_authority.py`
runs against `agos-vault-v2` in dev mode with the same env vars as the `test` job (`AGOS_REQUIRE_KMS_IT=1`).

Secrets: unseal key, root token, AppRole secret_id and client tokens are generated by Vault per run, stored in mode-600
files, masked with `::add-mask::`, never echoed, never on a command line (curl reads header and body files; the CLI gets
`VAULT_TOKEN` by inherited environment).

Local dry run (2026-12-16, no Docker here): the script was run against the signature-verified official 2.2.2 binary
through a local stand-in for `docker`: **9 checks passed**, nothing secret in the output. Locally also:
`AGOS_REQUIRE_KMS_IT=1 pytest tests/test_key_authority.py` against that binary in dev mode passed. Neither proves the
images; the CI run does. Run 49739273118: `RESULT [V2]: 9 checks passed`, `RESULT [V1]: 9 checks passed`,
`RESULT [official]: 9 checks passed`; `tests/test_key_authority.py` against `agos-vault-v2`: 73 passed, 1 skipped.

## 7. V1 vs V2

| | V1: signed release binary | V2: source build |
|---|---|---|
| security: provenance | strongest: HashiCorp's GPG signature on SHA256SUMS (primary key `C874 011F 0AB4 0511 0D02 1055 3436 5D94 72D7 468F`, signing subkey `374E C75B 4859 1360 4A83 1CC7 C820 C6D5 CD27 AB87`) + pinned zip sha256 | pinned source archive sha256 + commit id; tag unsigned (lightweight); commit GitHub-verified; modules via go.sum + sum.golang.org |
| security: known vulnerabilities | 6 blocking Go findings remain (needs HashiCorp) | the 6 fixed: 0 blocking (run 49739273118) |
| security: who to trust | HashiCorp's build system | HashiCorp's source + Go toolchain image + our Dockerfile + the two upstream modules |
| compatibility | identical binary to the official image | same source; two newer modules; consul-template v0.43.0 may lack one later commit (section 2); Agent/Proxy templates untested |
| capabilities | everything incl. UI | no UI (section 5) |
| maintenance | bump version + zip sha256 per release; no code to carry | per release: new archive sha256, re-create the patch (or drop it when upstream bumps), check build reproducibility; ~10 min CI build, twice |
| exit path | adopt the official image once HashiCorp fixes it | same |

## 8. CI evidence

| run | commit | result |
|---|---|---|
| 49736190779 | `136adc23` (superseded) | failed: gitleaks false positives, image inventory (full digest in this doc); fixed by amending |
| 49736952605 | `7b49b285` | `test` green; V2 build failed at the archive commit-id check (busybox `tr`); official functional test passed |
| 49739273118 | `3a2207fb` | `test` green; `supply-chain`: all steps green except the gate (red: 453 blocking, V2 0, V1 6, official 27) |

Artifact of run 49739273118: `supply-chain-evidence-e9bc1237eaaa572a5070034c16400251343b9b6c-run49739273118-1`
(SBOMs, scans, gate summary, evidence manifest). Image ids scanned: `agos-vault-v2@sha256:4093e7f9…`,
`agos-vault-v1@sha256:8397728a…`.

Still **UNVERIFIED**: Agent/Proxy templating with consul-template v0.43.0; the V2 build reproducing on another
runner; the Web UI (not built in V2).

## 9. Licence (for the owner; not a legal conclusion)

Vault ≥ 1.15 is under the **Business Source License 1.1** (`LICENSE` at commit c56e7e67, licensor IBM Corp.; both
images ship it at `/usr/share/doc/vault/LICENSE`). The Additional Use Grant allows production use provided it is not
"offering the Licensed Work to third parties on a hosted or embedded basis in order to compete with IBM Corp's paid
version(s)"; it states that "Hosting or using the Licensed Work(s) for internal purposes within an organization is not
considered a competitive offering". Each version converts to MPL 2.0 four years after publication.

Building from source and patching two dependencies (V2) produces a modified Licensed Work under the same licence; BUSL
permits copying, modification and redistribution subject to the grant. Points to flag for the owner: (1) whether any
AGOS product exposes Vault functionality to paying third parties (the "competitive offering" test); (2) redistribution
of the images (they are built in CI and not published today); (3) HashiCorp's licence FAQ
(https://www.hashicorp.com/license-faq) is named in the licence as binding interpretive guidance. **Owner / counsel
decision; nothing here is a legal opinion.**

### 9.1 What the CI switch to agos-vault-v2 changes (2026-12-18)

- Same licence as before: the official image is also Vault ≥ 1.15 under BUSL-1.1 (same `LICENSE`, sha256
  `45f5550c3bf6df29cd3bd8811857dcd8fbb266d319736a11939c32b60d67da64` at
  https://raw.githubusercontent.com/hashicorp/vault/v2.2.2/LICENSE, licensor IBM Corp.). The switch adds no new
  licence and removes none.
- CI use is non-production use, which BUSL grants without the Additional Use Grant ("copy, modify, create derivative
  works, redistribute, and make non-production use").
- New with V2: AGOS now builds a **modified** copy (four Go modules bumped). BUSL allows derivative works; any copy
  must keep the licence displayed: the image ships it at `/usr/share/doc/vault/LICENSE` and is labelled
  `org.opencontainers.image.licenses="BUSL-1.1"`. The images are not published (CI-local); publishing them would be
  redistribution, which BUSL permits with the licence attached, and is a separate owner decision.
- Not changed by this switch and still open for the owner/counsel: any production use, and whether an AGOS offering
  could be a "competitive offering" (point 1 above). An MPL-2.0 alternative (e.g. OpenBao) would be a separate
  evaluation; none was done here.

## 10. agos-vault-v1: rebuild or removal plan (no silent exclusion)

V1 is HashiCorp's signed `vault_2.2.2_linux_amd64.zip`, unchanged. Its blocking findings (CI run 50261381050, grype DB
2026-12-18) are all inside HashiCorp's binary: `github.com/apache/thrift` v0.24.0 (5), `github.com/hashicorp/consul-template`
(1), `golang.org/x/net` v0.62.0 (2), Go stdlib 1.27.4 (4) = 12. They stay counted: V1 remains a `built_images` target,
`security/vuln-exceptions.json` stays empty, and no VEX statement exists. While V1 is not clean its base
`alpine:3.25` is counted too (base policy rule b).

Rebuild path (preferred while a signed-binary fallback is wanted):
1. Trigger: a Vault Community Edition release whose binary carries thrift ≥ 0.25.0, consul-template ≥ 0.43.0,
   x/net ≥ 0.64.0 and Go ≥ 1.27.5. As of 2026-12-18 the latest CE release is 2.2.2 (2026-11-12,
   https://api.releases.hashicorp.com/v1/releases/vault?license_class=oss): none qualifies yet.
2. Change: `deploy/vault/Dockerfile.v1` `VAULT_VERSION` + zip sha256 (GPG check of SHA256SUMS unchanged); the
   functional test's expected version/commit.
3. Proof before review: `supply-chain` shows V1 at 0 blocking on the exact head, `vault functional: V1` passes.

Removal path (if the owner decides V2 is the only Vault image): delete `deploy/vault/Dockerfile.v1`, its
`built_images` entry, the `vault functional: V1` CI step and the V1 rows of this file, in one reviewed PR that states
the decision. Until one of the two lands, V1's findings keep the `supply-chain` gate red, by design.

### Done: removal path taken (2026-12-19, decision G4)

`deploy/vault/Dockerfile.v1`, its `built_images` entry, the `vault functional: V1` CI step and V1's place in the
evidence manifest were removed in one PR. No exception and no VEX were added: the 12 findings left with the image.
`alpine:3.25` stays a target as the base of agos-offsite and agos-vault-v2. A signed-binary fallback can be reintroduced
through the rebuild path above once a qualifying Vault CE release exists.
