# AGOS current state — 2026-12-18 (live, verified)

Status: **NOT_READY**. This file records what was read from GitHub on 2026-12-18 by the executor account
`reeveero-tech`. It is a snapshot: re-verify before acting. Nothing here claims production or staging evidence.

## 1. Repository

| Item | Value (live) |
|---|---|
| Repository | `vxxxvy/All-hand`, visibility **PUBLIC** |
| Default branch | `main` |
| main HEAD | `86d379c24757cabb3be98e4734fa2591c4c76a30` (merge of #586, 2026-12-18 04:17 +03) — unchanged from the handover snapshot |
| Open PRs at intake | 42 (same set as the handover list); #592 opened during this session |
| Executor account | `reeveero-tech` (all pushes/comments in this session) |

Governance incident at intake: the sandbox CLI was first authenticated as `xuuux-voox` (reviewer / code owner).
Only read operations ran (`git fetch`, `gh repo view`, `gh api user`); no write. The owner switched the session to
`reeveero-tech` before any further action.

## 2. Controls (live)

- **Ruleset 29704624 "Protect main branch"**: `active`, `bypass_actors: []`, target `~DEFAULT_BRANCH`. Rules:
  `deletion`, `non_fast_forward`, `pull_request` (1 approval, `require_code_owner_review`,
  `require_last_push_approval`, `dismiss_stale_reviews_on_push`, `require_extra_approval_for_unattributed_changes`,
  merge methods merge/squash/rebase), `required_status_checks` (`test`, integration 15368, `strict: true`).
- **Classic branch protection on main**: required check `test` strict; `enforce_admins: true`; 0 required reviews
  (reviews are enforced by the ruleset).
- **CODEOWNERS**: every path owned by `@xuuux-voox @reeveero-tech` (decision G1). The approver must be the account
  that neither opened nor last pushed the PR.
- **Actions**: `enabled`, `allowed_actions: all`, `sha_pinning_required: true`,
  `default_workflow_permissions: read`, `can_approve_pull_request_reviews: false`.
- **Workflows on main**: `ci.yml` (job `test`), `offsite-backup.yml` (job `offsite`). Neither had a `permissions:`
  block → fixed by #592.

## 3. Dependency graph (git merge-base / merge-tree, PR heads vs main `86d379c2`)

Method: `git fetch origin '+refs/pull/*/head:refs/remotes/pr/*'`, then for each PR
`git rev-list --count` (ahead/behind) and `git merge-tree --write-tree --name-only` against `origin/main`
(git 2.53.0). "CONFLICT" lists files that do not merge cleanly into current main.

```
#539	base=main(#main)	head=bdafac94	ahead=5	behind_main=14	vs_main=CONFLICT:.github/CODEOWNERS
#540	base=main(#main)	head=d78282c2	ahead=1	behind_main=14	vs_main=CLEAN
#541	base=egress/proxy(#540)	head=c3837afd	ahead=5	behind_main=14	vs_main=CLEAN
#542	base=main(#main)	head=e8cf1d0c	ahead=2	behind_main=14	vs_main=CLEAN
#543	base=readiness/gates(#542)	head=4dfb7d18	ahead=2	behind_main=14	vs_main=CLEAN
#544	base=main(#main)	head=42c6f052	ahead=1	behind_main=14	vs_main=CLEAN
#545	base=supply-chain/sbom-vuln-gate(#539)	head=761f5f9d	ahead=7	behind_main=14	vs_main=CONFLICT:.github/CODEOWNERS
#546	base=fix/image-gate-sbom(#545)	head=9ea26a3f	ahead=8	behind_main=14	vs_main=CONFLICT:.github/CODEOWNERS
#547	base=fix/vuln-exceptions-strict(#546)	head=623be92c	ahead=9	behind_main=14	vs_main=CONFLICT:.github/CODEOWNERS
#550	base=fix/vault-2.2.2(#547)	head=be386e1c	ahead=10	behind_main=14	vs_main=CONFLICT:.github/CODEOWNERS
#551	base=ci/browser-container-e2e(#550)	head=635e7225	ahead=15	behind_main=14	vs_main=CONFLICT:.github/CODEOWNERS
#552	base=fix/gate-uncataloged-browsers(#551)	head=d4aa45d2	ahead=17	behind_main=14	vs_main=CONFLICT:.github/CODEOWNERS
#553	base=fix/playwright-1.66(#552)	head=b6074e3b	ahead=18	behind_main=14	vs_main=CONFLICT:.github/CODEOWNERS
#554	base=fix/vault-2.2.2(#547)	head=6a76c817	ahead=10	behind_main=14	vs_main=CONFLICT:.github/CODEOWNERS
#555	base=fix/sftp-alpine(#554)	head=f66740a0	ahead=11	behind_main=14	vs_main=CONFLICT:.github/CODEOWNERS
#556	base=fix/minio-silo(#555)	head=e172004d	ahead=12	behind_main=14	vs_main=CONFLICT:.github/CODEOWNERS
#557	base=fix/browser-chromium-only(#559)	head=5062d712	ahead=21	behind_main=14	vs_main=CONFLICT:.github/CODEOWNERS
#558	base=main(#main)	head=42e2e606	ahead=7	behind_main=8	vs_main=CLEAN
#559	base=fix/browser-worker-fastapi(#553)	head=fb2886f3	ahead=20	behind_main=14	vs_main=CONFLICT:.github/CODEOWNERS
#560	base=fix/offsite-alpine-3.25(#556)	head=ceaccc4d	ahead=17	behind_main=14	vs_main=CONFLICT:.github/CODEOWNERS
#561	base=fix/sandbox-fastapi(#557)	head=ef6679ca	ahead=22	behind_main=14	vs_main=CONFLICT:.github/CODEOWNERS
#564	base=docs/sandbox-gawk-options(#561)	head=b4db1ca6	ahead=23	behind_main=14	vs_main=CONFLICT:.github/CODEOWNERS
#565	base=fix/debian-trixie-security-v2(#564)	head=47f5ee1a	ahead=27	behind_main=14	vs_main=CONFLICT:.github/CODEOWNERS
#566	base=fix/sandbox-gawk-5.4.2(#565)	head=f09273c5	ahead=29	behind_main=14	vs_main=CONFLICT:.github/CODEOWNERS
#567	base=ci/supply-chain-evidence(#566)	head=d97ebbe3	ahead=30	behind_main=14	vs_main=CONFLICT:.github/CODEOWNERS
#568	base=ci/supply-chain-evidence(#566)	head=7e952db5	ahead=30	behind_main=14	vs_main=CONFLICT:.github/CODEOWNERS
#569	base=main(#main)	head=9a2b9be5	ahead=1	behind_main=8	vs_main=CLEAN
#570	base=ci/supply-chain-evidence(#566)	head=7c70c60e	ahead=33	behind_main=14	vs_main=CONFLICT:.github/CODEOWNERS
#571	base=ci/supply-chain-evidence(#566)	head=ee44f70f	ahead=35	behind_main=14	vs_main=CONFLICT:.github/CODEOWNERS
#572	base=main(#main)	head=9526fe29	ahead=4	behind_main=2	vs_main=CLEAN
#573	base=main(#main)	head=6ec051c0	ahead=11	behind_main=2	vs_main=CLEAN
#575	base=main(#main)	head=437720d5	ahead=1	behind_main=8	vs_main=CLEAN
#576	base=ci/supply-chain-evidence(#566)	head=a9724651	ahead=31	behind_main=14	vs_main=CONFLICT:.github/CODEOWNERS
#577	base=ci/supply-chain-evidence(#566)	head=38fccb62	ahead=31	behind_main=14	vs_main=CONFLICT:.github/CODEOWNERS
#578	base=main(#main)	head=998c6cd6	ahead=93	behind_main=6	vs_main=CONFLICT:.github/CODEOWNERS
#579	base=main(#main)	head=5370384e	ahead=12	behind_main=2	vs_main=CLEAN
#580	base=main(#main)	head=b7efe001	ahead=8	behind_main=8	vs_main=CLEAN
#581	base=main(#main)	head=8a8117f6	ahead=14	behind_main=8	vs_main=CLEAN
#582	base=main(#main)	head=d56223ed	ahead=27	behind_main=6	vs_main=CLEAN
#583	base=sc/toolsmith-snapshot-image(#576)	head=053a72c8	ahead=32	behind_main=14	vs_main=CONFLICT:.github/CODEOWNERS
#584	base=main(#main)	head=7d8daf19	ahead=4	behind_main=2	vs_main=CLEAN
#591	base=main(#main)	head=e76031c0	ahead=2	behind_main=0	vs_main=CLEAN
#572 x #573: CLEAN
#572 x #579: CLEAN
#572 x #580: CLEAN
#572 x #581: CLEAN
#573 x #579: CLEAN
#573 x #580: CONFLICT app/orchestrator.py
#573 x #581: CONFLICT app/tool_registry.py
#579 x #580: CONFLICT app/store.py
#579 x #581: CONFLICT app/tool_contract.py
#580 x #581: CONFLICT app/tool_contract.py
```

### Stacks

```mermaid
graph LR
  main --> 539 --> 545 --> 546 --> 547
  547 --> 550 --> 551 --> 552 --> 553 --> 559 --> 557 --> 561 --> 564 --> 565 --> 566
  566 --> 567 & 568 & 570 & 571 & 576 & 577
  576 --> 583
  547 --> 554 --> 555 --> 556 --> 560
  main --> 540 --> 541
  main --> 542 --> 543
  main --> 544 & 558 & 569 & 575 & 584 & 591 & 592
  main --> 572 & 573 & 579 & 580 & 581
  main -.integration only.-> 578 & 582
```

Finding: the whole supply-chain stack (#539 and everything on top of it, 27 PRs) conflicts with main **only on
`.github/CODEOWNERS`** (main changed it in #586, decision G1). Resolving it once at the root (#539, keep main's
two-account file) and cascading the rebase up the stack is the unblocking step. SBOM/scan results recorded on the
old heads are **not** evidence for the rebased heads; every final image must be rescanned on its final digest.

### P0 pairwise (merge-tree of PR heads)

```
#572 x #573: CLEAN
#572 x #579: CLEAN
#572 x #580: CLEAN
#572 x #581: CLEAN
#573 x #579: CLEAN
#573 x #580: CONFLICT app/orchestrator.py
#573 x #581: CONFLICT app/tool_registry.py
#579 x #580: CONFLICT app/store.py
#579 x #581: CONFLICT app/tool_contract.py
#580 x #581: CONFLICT app/tool_contract.py
```

Implied merge order (subject to review): #572 (clean with all) → #573 and #579 (clean with each other) → #580
(rebase over #573/#579: `app/orchestrator.py`, `app/store.py`) → #581 last (rebase over #573/#579/#580:
`app/tool_registry.py`, `app/tool_contract.py`; semantic resolution, not "ours/theirs").

## 4. P0 status (live)

| PR | HEAD at intake | CI `test` on that HEAD | Review | Open blocker |
|---|---|---|---|---|
| #572 deterministic verification | `9526fe29` (pushed by reviewer) | success, run 50118903810 | COMMENT (cannot approve own push) | Author push needed → **done**: `50d003de` (merge of main, diff fingerprint `e8b3bca62b47f939` unchanged); CI running; needs re-review |
| #573 registry spec pinning | `6ec051c0` | success, run 50125114947 | CHANGES_REQUESTED | Production inventory evidence (`scripts/tool_manifest.py --inventory` on the deployed build) — needs deployed environment access; conflicts with #580, #581 |
| #579 side-effect gateway | `5370384e` | success, run 50125111144 | CHANGES_REQUESTED | Scanner accepts fake guards; COVERS by test name; bypass variants; aliases |
| #580 durable run state | `b7efe001` | success, run 49893227829 | CHANGES_REQUESTED | Staging receipt evidence bound to a new SHA |
| #581 central receipt | `8a8117f6` | success, run 50099561135 | CHANGES_REQUESTED | Conflicts with #573/#579/#580; real Vault-stop failure tests; anchor decision D4 (owner) |
| #591 decision G2 docs | `d23ebb30` | success, run 50209692504 | CHANGES_REQUESTED (4 findings) | Fixed in `e76031c0`; CI running; needs re-review |
| #592 least-privilege permissions | `7775ea56` (new) | running | none yet | Needs code-owner review |
| #578, #582 | — | — | — | **DO_NOT_MERGE** (integration measurements only) |

A green `test` is necessary, not sufficient: none of the P0 PRs is mergeable until the reviewer approves the exact
HEAD.

## 5. Unverified / not claimed

- No production or staging environment was accessed; deployed build, `/ready`, Vault, anchor and store state are
  unverified.
- Organization-level Actions policy (`orgs/vxxxvy/...`) not readable; repository value used.
- Independent runner: not provisioned; hosting undecided; paid Hetzner not approved.
- OSS acceptance levels (L0–L7) not re-assessed in this pass.

## NEXT_ACTION

After `test` completes on `50d003de` (#572), `e76031c0` (#591) and `7775ea56` (#592), request independent review of
those exact HEADs; in parallel, start #579 scanner hardening (adversarial tests first).
