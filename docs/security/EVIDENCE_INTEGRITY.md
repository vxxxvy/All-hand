# Supply-chain evidence: what is proven and what is not (directive 2.6)

The `supply-chain` job keeps every SBOM, every Grype report, the component evidence, db-status.json, the gate summaries
and the build logs as one artifact (`supply-chain-evidence-<sha>-run<id>-<attempt>`, kept 90 days), with
`run-manifest.json`. Starting with this change, the separate `evidence-attest` job signs build provenance for every
file in it.

## Three different things

| Mechanism | What it proves | What it does not prove |
|---|---|---|
| `run-manifest.json` `files_sha256` (checksum) | that a downloaded file matches the manifest of the same artifact | authenticity: anyone who can change the files can change the manifest too. This is **not** a signature and **not** an attestation |
| upload-artifact `artifact-digest`, checked again by `evidence-attest` | that the zip `evidence-attest` signed is exactly the zip `supply-chain` uploaded in this run | nothing about how its contents were made |
| `actions/attest-build-provenance` (Sigstore, GitHub OIDC) in `evidence-attest` | that the file was signed by this repository's `ci` workflow, at this commit, in this run, by a job that held no other privilege. Verify with `gh attestation verify <file> --repo vxxxvy/All-hand` | that the reports are true. A writer of this repository can change the workflow, so this is not independent of repository writers. Independence would need a signer outside the repository (owner decision) |

## Privilege separation

- `supply-chain` builds images and runs scanners and repository code. Its permissions are `contents: read` and nothing
  else: no OIDC token, no attestation write, and no `secrets.` (tests/test_vuln_gate.py).
- `evidence-attest` holds the signing privileges and nothing else: `actions: read`, `id-token: write`,
  `attestations: write`.
  - It runs no repository code: no checkout and no pip. It uses one action, pinned by full commit SHA, plus a
    short shell and Python block written in the workflow.
  - Before signing, it re-checks the zip digest, checks that every file matches `run-manifest.json` (with no file
    missing or extra), and checks that the manifest names this run, attempt and commit.
- Fork pull requests do not get an OIDC token, so the job is skipped for them.

## Public exposure

The repository is public, so the artifact and the Sigstore entry (public Rekor transparency log) are public.

The artifact of run 49678184244 (82 files, about 120 MB unpacked) was searched on 2026-12-16. The search covered
GitHub tokens, private keys, AWS keys, JWTs, internal host names (server, tunnel), the owner's identifiers, private
IP ranges and e-mail addresses. It found none.

The only hits were:
- a base64 file digest that contains "GhP_" (false positive);
- public CVE contact addresses from the Grype database;
- the generic GitHub runner paths `/home/runner/...`;
- public package names.

The job holds no secret, so no secret can reach a log or report.
