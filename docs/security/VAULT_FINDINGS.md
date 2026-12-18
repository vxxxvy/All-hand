# Vault image: findings by layer (BASELINE finding 5.5)

Status: **CI-only image, still FAIL under docs/security/VULN_POLICY.md section 2.** No exception exists or is proposed
as active; Go findings stay blockers until upstream ships fixes.

## 1. What the repository runs

Since the owner decision of 2026-12-18 no CI step runs `hashicorp/vault` (CI uses `agos-vault-v2`,
[VAULT_V2.md](VAULT_V2.md)); this file records why. Until then `hashicorp/vault` was used only by the `test` job. It runs as a throwaway dev-mode Transit
server on loopback for `tests/test_key_authority.py` (ADR-0001). It is not a production image: production key
authority is an owner decision.

| | before (until this change) | after |
|---|---|---|
| reference | `hashicorp/vault@sha256:4e33b126…` (no tag) | `hashicorp/vault:2.2.2@sha256:dfa48c2f…` (index digest of tags `2.2.2`, `2.2`, `latest` on Docker Hub, 2026-11-12) |
| Vault | v1.21.4, Go 1.25.7 (from the SBOM) | v2.2.2, Go 1.27.4 |
| OS | Alpine 3.23 | Alpine 3.24 |
| blocking (Critical, or High with a fix) | **156** (80 Alpine apk + 76 Go modules in `/bin/vault`) | **27** (21 Alpine apk + 6 Go modules) |
| KEV | **1**: GO-2026-6888 `github.com/andybalholm/brotli` v1.2.0 (CVE-2026-111497, CISA KEV 2026-10-27) | **0** |

Earlier reports said "Vault 2.2.2: 27 findings, 21 Alpine + 6 Go". That count is reproduced here, but it described
2.2.2, not the 1.21.4 image the repository actually pinned. The baseline count of 141 (run 49091957312, older DB)
became 156 with the 2026-12-15 DB.

## 2. Measurement

Syft 1.57.2, then Grype 0.122.1 on the Syft SBOM (`grype sbom:`). DB schema v6.1.10, built 2026-12-15T06:25:18Z,
platform linux/amd64, run locally on 2026-12-15. The SBOM was bound to the digest by `app/vuln_gate.py --image`.

| file (not committed: the public repo publishes summaries only, VULN_POLICY section 5) | sha256 |
|---|---|
| `vault222.syft.json` | `a087037c36f993408c5d586ee8a91cb74a1955b5fe6a51c3a5ee01864be3fe72` |
| `vault222.grype.json` | `caac15530768543a48cf1685978cbd60f0c854292c9509528b8a504ca1085bac` |

## 3. Remaining blockers on 2.2.2, by layer

### 3.1 Alpine packages (21): fixed upstream in Alpine, not yet in the HashiCorp image

| CVE | packages (version) | fixed in |
|---|---|---|
| CVE-2026-140044 | busybox, busybox-binsh, ssl_client (1.37.0-r31) | 1.37.0-r32 |
| CVE-2026-88823, -95691, -95692, -107496 | libcrypto3, libssl3 (3.5.9-r0) | 3.5.9-r1 |
| CVE-2026-107493, -124709 | libcrypto3, libssl3 | 3.5.9-r2 |
| CVE-2026-84786, -107494, -121482 | libcrypto3, libssl3 | 3.5.10-r0 |

### 3.2 Go modules compiled into `/bin/vault` (6): need a HashiCorp rebuild

| advisory | module (version) | fixed in |
|---|---|---|
| CVE-2026-63772, -66055, -82458, -83663, -94637 | github.com/apache/thrift v0.24.0 | 0.25.0 |
| CVE-2026-87993 | github.com/hashicorp/consul-template v0.42.2-0.20260928065529 | 0.43.0 |

OS and Go findings are separate problems. Upgrading Alpine packages does not touch the Go binary, and the reverse is
also true.

## 4. Compatibility of the upgrade (tested)

The official `vault_2.2.2_linux_amd64.zip` was verified against `vault_2.2.2_SHA256SUMS` from releases.hashicorp.com
(SHA-256 only; the GPG signature of the sums file was not checked). It was run as `vault server -dev` on
127.0.0.1:8200, and then:

`AGOS_REQUIRE_KMS_IT=1 pytest tests/test_key_authority.py tests/test_anchor.py`: **129 passed, 4 skipped**. The skips
are the same four as in CI run 49091957312: one "double"-backend variant and three tests that need a shared external
Vault KV. With `-k transit`: **35 passed** against the real Transit engine. The CI step now also asserts
`"version":"2.2.2"` from `/v1/sys/health`. The container itself was not run here (no Docker in this environment);
the next CI run is the check for that.

## 5. Options for the remaining 27 (not done here)

1. **Wait for HashiCorp** to publish a 2.2.x image with Alpine `-r32`/`3.5.10` and thrift 0.25.0, then bump the
   digest. This is the default.
2. **CI-only derived image** (`FROM hashicorp/vault:2.2.2@…` plus `apk upgrade` of the listed packages). This would
   clear the 21 Alpine findings only. It is not done because Alpine removes superseded package versions from its
   mirrors, so the build is not byte-reproducible without a pinned package mirror, and the 6 Go findings would keep
   the gate red anyway.
3. **Owner exception** for the 6 Go findings in scope `ci` only, on this exact digest. This is an owner decision under
   VULN_POLICY section 4, and is not proposed as active here.
