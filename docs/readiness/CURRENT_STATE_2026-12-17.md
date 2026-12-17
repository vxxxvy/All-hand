# AGOS current state, 2026-12-17 (Phase 0 re-check)

**STATUS: NOT_READY**

This is a snapshot read from the GitHub API on 2026-12-17 by the executor account `reeveero-tech`. It supersedes nothing: [INTAKE_2026-12-16](../handover/INTAKE_2026-12-16.md) (#584) stays as history. Every claim is tied to an exact SHA. Nothing was merged in this pass.

```text
MAIN_SHA:   32c94377b722e849b065df12f5f3333a4dc51529 (merge of #548), tree c938312b, unchanged
OPEN PRs:   43 (gh pr list --limit 300; no pagination gap)
EXECUTOR:   reeveero-tech      REVIEWER / CODE OWNER: xuuux-voox
```

## 1. Governance facts (VERIFIED via API)

| Item | Live value | Effect |
|---|---|---|
| Ruleset 29704624 | active, `bypass_actors: []`, 1 approval, `require_code_owner_review`, `require_last_push_approval`, `dismiss_stale_reviews_on_push`, `required_review_thread_resolution: false` | Matches the directive |
| Classic protection | required check `test`, **`strict: true`** | A PR must be up to date with `main` before merging |
| `.github/CODEOWNERS` on `main` | **absent** (404) | The code-owner rule enforces nothing until #585 merges |
| CODEOWNERS syntax at #585 head | `codeowners/errors` → `[]` | Valid |
| `supply-chain` | not a required check | Red results are still blockers by policy (directive §7) |

### Merge-order trap (new finding)
`strict: true` combined with `dismiss_stale_reviews_on_push` means that after one PR merges, every other PR is behind `main`. Bringing a PR up to date is a push, and that push dismisses its approval. So among #574, #584 and #585, each approved on its exact head with `behind=0`, only the **first** can merge on its current approval. The other two then need an update and a fresh review on the new SHA.

Recommended order: **#585 first**. It makes the code-owner rule enforceable for everything after it. Then #574 and #584 get updated and re-reviewed. #585 is still a draft, so it must be marked ready first.

## 2. PR inventory and CI on exact heads (2026-12-17)

All 43 head SHAs equal the directive's snapshot, except #573, which this session updated (see §4). `test` is green on every head. `supply-chain` is **red on all 29 heads where it runs**. No head has a green supply-chain gate.

| PR | Base | Head | Draft | Review decision | Checks on head |
|---|---|---|---|---|---|
| #539 | `main` | `bdafac946ca0` | no | CHANGES_REQUESTED | supply-chain=failure test=success |
| #540 | `main` | `d78282c2902f` | no | REVIEW_REQUIRED | test=success |
| #541 | `egress/proxy` | `c3837afd6ce6` | no | — | egress-netns=success test=success |
| #542 | `main` | `e8cf1d0c6dec` | no | REVIEW_REQUIRED | test=success |
| #543 | `readiness/gates` | `4dfb7d18df4e` | no | — | test=success |
| #544 | `main` | `42c6f0527b8c` | no | REVIEW_REQUIRED | test=success |
| #545 | `supply-chain/sbom-vuln-gate` | `761f5f9d38ee` | no | — | offsite=success supply-chain=failure test=success |
| #546 | `fix/image-gate-sbom` | `9ea26a3f9563` | no | — | supply-chain=failure test=success |
| #547 | `fix/vuln-exceptions-strict` | `623be92c0c1f` | no | — | supply-chain=failure test=success |
| #550 | `fix/vault-2.2.2` | `be386e1c529b` | no | — | supply-chain=failure test=success |
| #551 | `ci/browser-container-e2e` | `635e7225dbd8` | no | — | supply-chain=failure test=success |
| #552 | `fix/gate-uncataloged-browsers` | `d4aa45d2d4b9` | no | — | supply-chain=failure test=success |
| #553 | `fix/playwright-1.66` | `b6074e3b36f5` | no | — | supply-chain=failure test=success |
| #554 | `fix/vault-2.2.2` | `6a76c817b91a` | no | — | offsite=success supply-chain=failure test=success |
| #555 | `fix/sftp-alpine` | `f66740a09581` | no | — | offsite=success supply-chain=failure test=success |
| #556 | `fix/minio-silo` | `e172004db944` | no | — | offsite=success supply-chain=failure test=success |
| #557 | `fix/browser-chromium-only` | `5062d712e684` | no | — | supply-chain=failure test=success |
| #558 | `main` | `42e2e606d9a9` | no | REVIEW_REQUIRED | test=success |
| #559 | `fix/browser-worker-fastapi` | `fb2886f35543` | no | — | supply-chain=failure test=success |
| #560 | `fix/offsite-alpine-3.25` | `ceaccc4d1058` | no | — | offsite=success supply-chain=failure test=success |
| #561 | `fix/sandbox-fastapi` | `ef6679cac63a` | no | — | supply-chain=failure test=success |
| #564 | `docs/sandbox-gawk-options` | `b4db1ca6291a` | yes | — | supply-chain=failure test=success |
| #565 | `fix/debian-trixie-security-v2` | `47f5ee1af298` | yes | — | supply-chain=failure test=success |
| #566 | `fix/sandbox-gawk-5.4.2` | `f09273c5ff4a` | yes | — | supply-chain=failure test=success |
| #567 | `ci/supply-chain-evidence` | `d97ebbe386c9` | yes | — | supply-chain=failure test=success |
| #568 | `ci/supply-chain-evidence` | `7e952db5ae26` | yes | — | evidence-attest=success supply-chain=failure test=success |
| #569 | `main` | `9a2b9be50e50` | yes | REVIEW_REQUIRED | test=success |
| #570 | `ci/supply-chain-evidence` | `7c70c60edcb1` | yes | — | supply-chain=failure test=success |
| #571 | `ci/supply-chain-evidence` | `ee44f70f585b` | yes | — | noble-rootfs=success supply-chain=failure test=success trixie-python=success |
| #572 | `main` | `0da6fccb75d1` | yes | CHANGES_REQUESTED | test=success |
| #573 | `main` | `00faee31f255` | yes | CHANGES_REQUESTED | test=success |
| #574 | `main` | `b05865c893a9` | no | APPROVED | test=success |
| #575 | `main` | `437720d53ac1` | yes | REVIEW_REQUIRED | test=success |
| #576 | `ci/supply-chain-evidence` | `a9724651f294` | yes | — | supply-chain=failure test=success toolsmith-runtime=success |
| #577 | `ci/supply-chain-evidence` | `38fccb629c29` | yes | — | supply-chain=failure test=success |
| #578 | `main` | `998c6cd65b1a` | yes | REVIEW_REQUIRED | evidence-attest=success offsite=success supply-chain=failure test=success toolsmith-runtime=success |
| #579 | `main` | `58c90f2dcbce` | yes | CHANGES_REQUESTED | test=success |
| #580 | `main` | `b7efe0019212` | yes | CHANGES_REQUESTED | test=success |
| #581 | `main` | `2df9de9fa606` | yes | CHANGES_REQUESTED | test=success |
| #582 | `main` | `d56223ed7ad2` | yes | REVIEW_REQUIRED | test=success |
| #583 | `sc/toolsmith-snapshot-image` | `053a72c83d6f` | yes | — | supply-chain=failure test=success toolsmith-runtime=success |
| #584 | `main` | `57dd7598277b` | no | APPROVED | test=success |
| #585 | `main` | `0a0f7637d9db` | yes | APPROVED | test=success |

The base-branch DAG is unchanged from INTAKE_2026-12-16 §3. All bases were re-read from `baseRefName`.

## 3. Review state of the P0 PRs

| PR | Latest independent review | On current head? | Blocking |
|---|---|---|---|
| #572 | CHANGES_REQUESTED at `7bbf73b1` | **No**: head `0da6fccb` has no review | Re-review needed |
| #573 | CHANGES_REQUESTED at `00faee31` | Superseded by `43a3f739` | Findings 1–3 addressed; B1 deployed inventory UNVERIFIED; owner tool-admission decision |
| #579 | CHANGES_REQUESTED at `58c90f2d` | Yes | 2 BLOCKER, 2 HIGH: gateway bypasses; depends on #581 |
| #580 | CHANGES_REQUESTED at `b7efe001` | Yes | E1: hosted Supabase staging receipt UNVERIFIED |
| #581 | CHANGES_REQUESTED at `2df9de9f` | Yes | Real Vault KV + Transit UNVERIFIED, or an owner waiver |
| #574 | APPROVED at `b05865c8` | Yes | None, apart from the merge-order trap |
| #540, #542, #544, #558, #569, #575 | no review | — | Review required |

## 4. Work done this session

| Item | Result | Evidence |
|---|---|---|
| #573 findings 1–3 | Commit `43a3f7392b08cbd0ab918a99909162e6b6fe4bce` | VERIFIED_LOCAL: 101 targeted tests pass, 7 new tests, mutation-checked. CI pending. [Comment](https://github.com/vxxxvy/All-hand/pull/573#issuecomment-7811929240) |

Local full suite on Python 3.14: 4 failures. They are environment-only and reproduce on the unmodified `00faee31`: `tests/acceptance/test_phase_a_false_claims.py` (3) and `test_research_manager.py::test_trafilatura_main_text_for_html`. CI on `00faee31` was green with 5377 passed. Pin the local dev Python to CI's version before relying on local full-suite results.

## 5. Execution queue

| # | Item | State |
|---|---|---|
| 1 | #585 merge (after ready-for-review), then update and re-review #574 and #584 | BLOCKED_OWNER: confirm order (DECISIONS_REQUIRED D1) |
| 2 | #573 re-review on `43a3f739` | IN_REVIEW |
| 3 | #573 B1 deployed `--inventory` | BLOCKED_EXTERNAL: needs the deployed instance |
| 4 | #572 re-review on `0da6fccb` | IN_REVIEW: request sent |
| 5 | #579 inventory every outbound path; route through the gateway | READY: next code task |
| 6 | #580 Supabase staging receipt | BLOCKED_OWNER: staging project (D3) |
| 7 | #581 real Vault evidence, or a waiver | BLOCKED_OWNER (D4) |
| 8 | Supply-chain chain #539→… action-pinning fix at #539 | READY |

---

## Update, 2026-12-17 session 2 (after the owner's D1/D3/D4/P0 decisions)

```text
MAIN_SHA:   edbc8644bedc1e45ffc958aec70b05b4ca516e32 (merge of #585, 2026-12-17T16:16:21Z, --match-head-commit)
```

### D1: #585 merged (VERIFIED via API)
- Before merging: ruleset 29704624 active with no bypass actors. Required check `test`, `strict`, `enforce_admins`. `supply-chain` is **not** a required check and does not exist in main's `ci.yml`. It is red on every PR head where it runs (not hidden, not disabled). xuuux-voox approved #585 on its exact head `0a0f7637`. No check was disabled and no protection was bypassed.
- After merging: `.github/CODEOWNERS` is on main (blob `b9cce141`), and `codeowners/errors` returns `[]`.
- #574 was updated to `b9e74879` and #584 to `097af25b` (merge of main only). Re-review was requested at [#574](https://github.com/vxxxvy/All-hand/pull/574#issuecomment-7812413338) and [#584](https://github.com/vxxxvy/All-hand/pull/584#issuecomment-7812413944).
- **Finding:** the API now shows xuuux-voox `APPROVED` with `commit_id` = the new heads, and `mergeable_state: clean`. But the #574 review body is pinned to the old head `b05865c8` and states that any new commit invalidates it, and its `submitted_at` (2026-12-16) predates the new commits (2026-12-17T16:16Z). GitHub carried the old approvals forward over a base-only merge. That is **not** a fresh independent review on the new SHA, so neither PR is merged. Each waits for a new xuuux-voox review on `b9e74879` / `097af25b`.

### D3: Supabase staging: none usable (BLOCKED_OWNER_DECISION)
- The GitHub environment `r161-staging` exists, but it has no secrets. Its required reviewer is the executor `reeveero-tech` itself, with `prevent_self_review: false`.
- `R161_STORAGE_URL` points to `tecghrfscighyahufmga.supabase.co`, which has **no DNS record**. The last deployments were on 2026-10-18.
- Production data was not used and no migration was run.
- **The owner must provide:** a Supabase staging project with no production data; its URL and service key as environment secrets on a staging environment; a required reviewer other than the executor (`prevent_self_review: true`); and approval to apply the #580 migrations **to staging only**.
- **E1 receipt the run must produce for #580:** `/ready` returns 200 when healthy and 503 when not, a stale writer is rejected, a failed first save refuses execution, and probe cleanup never deletes run rows.

### D4: Vault/Transit (VERIFIED_LOCAL with a real Vault, plus CI)
- CI already runs `hashicorp/vault@sha256:4e33b126…` 1.21.4 dev with `AGOS_REQUIRE_KMS_IT=1`. Only the `[double]` variants skip.
- Locally, a GPG-verified Vault 1.21.4 dev server (key fingerprint C874 011F 0AB4 0511 0D02 1055 3436 5D94 72D7 468F) passed 168 tests, including the new `tests/test_receipts_real_vault.py`. These were pushed to #581 as `8a8117f6`, and CI is green ([comment](https://github.com/vxxxvy/All-hand/pull/581#issuecomment-7812537535)).
- **Not equivalent to production:** dev mode has no TLS, no HA and no production policies. `AGOS_ANCHOR` stays off in production. Waiving that requirement is the owner's decision only. #581 LOW findings 1–3 are still open. #581 is now behind main.

### P0 #573
- CI green on `43a3f739` (run 50095265600).
- B1 (run `--inventory` on the deployed instance) is BLOCKED_EXTERNAL: the executor has no access to the deployed instance. Owner runbook: `python scripts/tool_manifest.py --inventory; echo exit=$?`. The output contains only tool names and hashes, no secrets.
- Still waiting for xuuux-voox's review on `43a3f739`.

### P0 #579 (F3)
- Head `8d05d8dd` (commit `8b5f9f0b` plus a merge of main). It adds five registered owner tools and refuses at every choke point. The inventory is machine-checked: `docs/security/outbound_inventory.json` and `OUTBOUND_CALL_INVENTORY.md` list 70 sites in `app/`, and any unclassified site fails `tests/test_outbound_inventory.py`. Deterministic refusal tests are mutation-checked: all 8 guards fail when removed.
- Local full suite: 5270 passed, 0 failed. Deselected: `tests/acceptance/test_phase_a_false_claims.py` and `test_trafilatura_main_text_for_html`, which fail in this sandbox's environment.
- Open: **H3**, which needs the full path integrated with #581 on one SHA. `infra_backend` and `model_egress` need reviewer/owner sign-off (D6).

## Update, session 3 (2026-12-17, after the xuuux-voox reviews)

```text
MAIN_SHA: c6d1a95a997da4f0e5a4b85d7600e8fbd1da637d (#574 merged 17:51:34Z; before it edbc8644 = #585)
```

| PR | Head | Review on that head | CI `test` | State |
|---|---|---|---|---|
| #585 | merged | APPROVE | success | MERGED (`edbc8644`), CODEOWNERS on main |
| #574 | merged | APPROVE 6396949926 on `b9e74879` | success | MERGED (`c6d1a95a`) with `--match-head-commit` |
| #584 | `7d8daf19` (update-branch) | carried-forward approval only; review body pinned to `097af25b` | success | waiting for a fresh review on `7d8daf19`; not merged |
| #572 | `9526fe29` (update-branch) | REQUEST_CHANGES on `0da6fccb` (update + CI) | in progress at check time | waiting for CI and re-review |
| #579 | `e40c1257` | REQUEST_CHANGES on `8d05d8dd` (H1/H2/H3/D6/NIT) | in progress | fixes pushed, see WORK_LOG; H3 (integration with #581) open |
| #573 | being updated | REQUEST_CHANGES on `43a3f739` (F2 second read, LOW env, HIGH behind) | — | F2/LOW fixed locally; B1 BLOCKED_EXTERNAL (D8) |
| #581 | `8a8117f6` | REQUEST_CHANGES (no production-like Vault, no owner D4) | success | BLOCKED_OWNER_DECISION (D4) |

Evidence labels: D3 UNVERIFIED (no staging), D4 UNVERIFIED for production-like (local dev Vault only), #573 B1 UNVERIFIED.

Integration (H3): #573 and #581 conflict in `app/tool_registry.py`, and #581 and #579 in `app/tool_contract.py`. Proposed order: #573 → #579 → #581, each rebased on the previous merge with CI and a fresh review. #581 cannot merge before D4 in any case.
