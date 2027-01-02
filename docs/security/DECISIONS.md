# AGOS security and governance decisions

Owner decisions that change security or governance. Each entry gives the date, who decided, what
changed, and how to verify it. No secrets or personal data in this public repository.

## G1: two-account code-owner review (2026-12-18)

- **Decided by:** repository owner, in the executive-agent session of 2026-12-18.
- **Context:** `.github/CODEOWNERS` listed only `@xuuux-voox`. On 2026-12-17 that account pushed
  code commits to PRs it also reviews (#573 `d9c556f1`, `6ec051c0`; #579 `f971182f`, `e40c1257`,
  `5370384e`) and update-branch merges to #572 (`9526fe29`) and #584 (`7d8daf19`). The owner
  stated these pushes were made by mistake. With a single code owner, a PR the reviewer had
  pushed to could not get a valid approval (require_last_push_approval), and the reviewer's own
  code had no independent reviewer.
- **Decision:** `@reeveero-tech` and `@xuuux-voox` are both code owners of every path. One
  approving code-owner review is enough. It must come from the account that did not create the
  work. Approval from both accounts is not required.
- **How it is enforced (unchanged ruleset 29704624):**
  - GitHub never lets a PR author approve their own PR.
  - `require_last_push_approval: true`: the account that pushed the latest commit cannot approve.
  - `dismiss_stale_reviews_on_push: true`: a new commit voids earlier approvals.
  - `require_code_owner_review: true`, `required_approving_review_count: 1`, `bypass_actors: []`.
  - `require_extra_approval_for_unattributed_changes: true`: changes GitHub cannot attribute to a
    PR participant need an extra approval.
- **Rules that still apply:** no self-approval, no use of the other account's credentials, no
  review published on behalf of the other account. The approving account must have read the
  diff at the exact HEAD it approves.
- **Not changed:** the ruleset, branch protection, repository visibility, Actions policy.
- **Known gap (closed by G2):** the ruleset had no required status checks.
- **Verify:** `gh api repos/vxxxvy/All-hand/rulesets/29704624` and `.github/CODEOWNERS` on main.

## G2: required CI check `test` (2026-12-18)

- **Decided by:** repository owner, 2026-12-18 (conditional approval: add this one rule only).
- **Change:** ruleset 29704624 gained one rule, applied 2026-12-18T02:26:49Z. No other rule,
  condition, enforcement or bypass actor changed (before/after JSON compared field by field).

  ```json
  {"type": "required_status_checks",
   "parameters": {"strict_required_status_checks_policy": true,
                  "do_not_enforce_on_create": false,
                  "required_status_checks": [{"context": "test", "integration_id": 15368}]}}
  ```
- **Source of the check:** job `test` in `.github/workflows/ci.yml` (workflow `ci`, id 307665230),
  run on every `pull_request` without path filters. The rule binds the check by **name + app**
  (context `test`, `integration_id 15368` = the `github-actions` app), **not** by workflow file.
  A `test` status from a user token or another app does not count, but any job named `test` in
  any workflow run by GitHub Actions, including a new workflow file added by a PR, produces a
  `test` check from app 15368 that satisfies the rule. On 2026-12-18 only `ci.yml` has a job named
  `test` (main and all open PRs checked). The remaining control is the code-owner review of
  `/.github/workflows/` (G1).
- **`strict: true`:** a PR must be up to date with main. Updating the branch is a push, so it voids
  earlier approvals and makes the updater the last pusher (`require_last_push_approval`).
  Therefore **only the PR author updates the branch** (merge or rebase from main); the `test`
  check must pass again on the new HEAD, and then the other account approves that exact HEAD.
  The reviewer must not click "Update branch": the author cannot approve their own PR and the
  reviewer cannot approve their own push, so nobody could approve (deadlock).
- **Probe results:** pending. A probe report is planned for a follow-up PR; no probe file exists on
  main yet, and this record will link it only once that PR is merged.
- **`GITHUB_TOKEN` scope (evidence, 2026-12-18):** `GET /repos/vxxxvy/All-hand/actions/permissions/workflow`
  returns `default_workflow_permissions: "read"` and `can_approve_pull_request_reviews: false`;
  the "Set up job" log of CI run 50209692504 shows `Contents: read, Metadata: read, Packages: read`.
  On main, `ci.yml` and `offsite-backup.yml` had no `permissions:` block, so they relied entirely
  on that repository default. Across all open PRs the only explicit write scopes were
  `id-token: write` and `attestations: write` (job `evidence-attest`, #568 and #578); no workflow
  had `statuses`, `checks` or `write-all`, and none used `pull_request_target`, `workflow_run` or
  `repository_dispatch`.
- **Open, not closed by G2:** a workflow given `statuses: write` or `checks: write` can publish
  `test` through `GITHUB_TOKEN`, attributed to app 15368. Either repository admin can switch the
  repository default to `write` without any PR or code-owner review, and every workflow without
  a `permissions:` block would then get those scopes; the code-owner review of
  `/.github/workflows/` does not cover that path. Mitigation is a separate PR that pins an
  explicit top-level `permissions: contents: read` in every workflow (so the repository default
  no longer matters) and adds a CI guard against `statuses`/`checks`/`write-all`.
- **Rollback:** remove only this rule from the current ruleset (do not restore an older copy).

## D9: Pollinations keyless model provider stays default-on (2026-12-18)

- **Decided by:** repository owner, in the executive-agent handover of 2026-12-18 ("Pollinations default-on is
  explicitly accepted by the owner, including the risk of the external connection. Do not send secrets,
  credentials or sensitive memory to external services."). Recorded by the executor account `reeveero-tech`;
  the reviewer should confirm the wording with the owner before approving.
- **What stays:** `FREE_LLM_ENABLED` defaults to `"1"`, `FREE_BASE` defaults to
  `https://text.pollinations.ai/openai`, and `text.pollinations.ai` stays in `MODEL_HOSTS`
  (`app/llm.py:27-28,252`, `app/providers.py:127,152`).
- **Risk accepted by the owner:** task context, tool results, memory excerpts and documents sent in a prompt
  reach a keyless third-party service with no data-processing agreement. `model_destination` restricts only the
  destination, not the content.
- **Conditions that still apply (not waived):**
  - no secrets or credentials: every message is passed through `vault.redact` before any provider request
    (`app/llm.py`, `LLM.chat`);
  - no credentials in any prompt, whatever their source (task text, memory, tool results): every message is
    also passed through `sensitive.scrub_for_model` (well-known key shapes, labelled passwords / keys / tokens,
    one-time codes next to a credential) in `app/llm.py` `scrub_messages`, for every provider; checked on the
    bytes sent (`tests/test_model_prompt_scrub.py`).
  - **residual risk, accepted by this decision:** memory has no sensitivity label, so non-credential personal or
    business content in a prompt (names, emails, documents) still reaches the provider. Closing it needs a
    memory classification field and a per-provider policy; not implemented.
- **How to reverse:** set `FREE_LLM_ENABLED=0` in the deployment (no code change), or change the default in code
  through a reviewed PR.
- **Verify:** `grep -n FREE_LLM_ENABLED app/llm.py app/providers.py`; this entry.

## G3: one-time suspension of ruleset 29704624 for the launch merge (2026-12-19)

- **Decided by:** repository owner, 2026-12-19, in the executor session (explicit choice "suspend the rule
  temporarily" for release PR #599; full authority to complete the launch and merge all open work into main).
- **Why:** #599 is opened and pushed by `reeveero-tech`; under G1 only `xuuux-voox` could approve it.
- **Change:** ruleset 29704624 `enforcement` set to `disabled` only for the merge of #599, after the required check
  `test` passed on its exact HEAD; then set back to `active`. No rule, condition or bypass actor was edited. Classic
  branch protection (required `test`, strict, `enforce_admins: true`) stayed on throughout.
- **Verify:** `gh api repos/vxxxvy/All-hand/rulesets/29704624` shows `enforcement: active` with the same rules as
  before (JSON compared before/after by the executor); the merge commit of #599 on main.
- **Not a precedent:** every later PR follows G1 and G2 again.

## G4: agos-vault-v1 removed, V2 is the only Vault image (2026-12-19)

- **Decided by:** repository owner, 2026-12-19 (full authority for the launch, executor session), taking the removal
  path already written in `docs/security/VAULT_V2.md` section 10.
- **Why:** V1 is HashiCorp's unchanged release binary; its 12 blocking findings (thrift, consul-template, x/net, Go
  stdlib) are inside that binary and no qualifying Vault CE release exists. While V1 was not clean, `alpine:3.25` was
  counted as well (9). V2 (source build) passes the same functional suite and is what CI's key authority runs.
- **Change:** `deploy/vault/Dockerfile.v1`, its `built_images` entry and its CI step removed. No exception, no VEX.
- **How to reverse:** the rebuild path of `VAULT_V2.md` section 10, in a reviewed PR.

## G5: ruleset suspension authorized for the 2026-12-19 launch session (2026-12-19)

- **Decided by:** repository owner, 2026-12-19 ("suspend for this session"), extending G3 to the fix PRs of the same
  executor session (first: #600).
- **Procedure (each PR):** the required check `test` passes on the exact HEAD; ruleset 29704624 `enforcement` is set to
  `disabled` only for that merge (`--match-head-commit`), then back to `active`; the before/after JSON is compared.
  Classic branch protection stays on. Each merged PR is listed here.
- **Merged under G5:** #600, #601 (OSS runner and durable nonces; test, egress-netns and toolsmith-runtime green before merge), #602 (agos-sftp-it replaces atmoz/sftp; offsite round trip and test green before merge), #603 (per-task cgroup scope and post-step reap; test and egress-netns green before merge), #604 (per-task disk quota: own ext4 filesystem nosuid,nodev,noexec; test and egress-netns green before merge).
- **Ends:** with that session. Later PRs follow G1 and G2.

## G6: `@all-us` replaces `@xuuux-voox` as code owner (2026-12-30)

- **Decided by:** repository owner, 2026-12-30, in the adversarial-audit executor session ("replace xuuux-voox with
  all-us; all-us is the approved reviewer").
- **Change:** every rule in `.github/CODEOWNERS` now lists `@all-us @reeveero-tech` instead of
  `@xuuux-voox @reeveero-tech`. The G1 model is otherwise unchanged: one code-owner approval from the account that
  did not author or last push the work. Ruleset 29704624 is not edited (it names no users; it requires a code-owner
  review). `all-us` has admin permission on the repository (`gh api repos/vxxxvy/All-hand/collaborators/all-us/permission`).
- **Effect:** PRs opened by `reeveero-tech` (the executor) need `all-us`'s approval. `xuuux-voox` no longer counts
  as a code owner once this change is on main. This PR itself is judged against the CODEOWNERS on main, so it still
  needs approval from `xuuux-voox`.
- **Verify:** `tests/adversarial/test_D0044.py` pins `@all-us` on the `*` rule; `grep -c xuuux .github/CODEOWNERS`
  prints 0.
- **Not done (R15-2, REVIEW_15 §3, 2027-01-02):** the role of `xuuux-voox` was not changed. It still holds
  `admin` on All-hand, All-hand-private, All-hand-evidence and All-hand-docs
  (`gh api repos/vxxxvy/<repo>/collaborators`), so it can still author a PR that a single code-owner approval
  from `reeveero-tech` would satisfy. Only the owner changes roles; the executor does not (owner task, §5-1).

## D10: the global login quotas count only real codes; strangers' IDs get the same quotas (2026-12-30, option 4 since D-0085)

- **Context:** review of #637 by `all-us` (D-0066), point 3: "if the global quota still tells the owner's ID to
  anyone with 10 or more networks, write the trade-off down, do not leave it implicit." Then a second review
  (approval of `a680c7f9`) proposed a fourth option, not studied in the first version of this entry.
- **Measured on `a680c7f9` (first version, option 3):** 20 requests for one candidate ID from 10 /24 networks
  (`IP_LIVE` = 2 each), then one request for any other ID from an 11th network. 429 if the candidate is the owner's
  ID, 200 for any other. `DAY_MAX` behaved the same with 100 requests. Logged as D-0085.
- **Options:**
  1. Count decoys in the global `MAX_LIVE` / `DAY_MAX` (the D-0058 fix as first written). Random IDs from ten
     networks kept the owner at 429 for a day without knowing the ID (D-0066). Rejected.
  2. Drop the global quotas. Rejected: they bound the guessing budget (`DAY_MAX` × `CODE_TRIES` against 10^8) and
     the Telegram messages sent to the owner.
  3. Global quotas for real codes only, checked before the branch on the ID (`a680c7f9`). Superseded: it tells the
     owner's ID to ten networks (D-0085).
  4. option 4 (chosen, proposed by `all-us`): `MAX_LIVE` / `DAY_MAX` apply to the owner's ID only (real codes), and
     every other ID has its own decoy counters with the same numbers (`_ID_SENT`, and live decoys tagged with the
     hashed ID). Any ID answers 429 after the same 20 live / 100 daily requests, so the owner's does not stand out,
     and nobody fills the owner's quota without the owner's ID. The guessing budget is unchanged: it is bound to
     real codes, which only the owner's ID gets.
- **Result of option 4 (D-0085, `8f0b0d76`):** the residual of option 3 is gone. The owner's ID answers like any
  other ID (`tests/adversarial/test_D0085.py::test_d10_option_4_the_owners_id_answers_like_any_other`, and the
  daily total, the burnt tries, another form of the same ID, a wrong admin code and the byte-identical 429). The
  test that pinned the old residual (`test_D0066.py::test_documented_residual_d10`, `_probe(OWNER) == 429`) was
  removed with all-us' approval (review of #639, round 2, item 4.3), because it asserted the defect.
- **What is left (measured in `tests/adversarial/test_D0085.py` and `tests/adversarial/test_D0066.py`):**
  - Evicting a stranger's daily counter from the bounded table (`ID_TABLE_MAX` = 16384, oldest dropped) brings the
    `DAY_MAX` signal back for that ID. It needs 16384 other IDs within the day; at `IP_DAY` = 10 per /24 that is
    about 1640 networks.
  - Evicting a stranger's live decoys (`DECOY_MAX` = 2000 live, oldest dropped) brings the `MAX_LIVE` signal back.
    It needs 2000 decoys within one code lifetime (5 minutes); at `IP_LIVE` = 2 per /24 that is 1000 networks.
  - Someone who already knows the owner's ID can still keep the owner at 429 (20 codes the owner receives on
    Telegram); that was already true on `main@19c6dc65`. The owner's admin code passes every quota.
- **Not covered:** a Telegram user ID is not a secret on Telegram itself (any bot the owner messaged sees it).
- **Revisit if:** `IP_LIVE`, `IP_DAY`, `MAX_LIVE`, `DAY_MAX`, `DECOY_MAX` or `ID_TABLE_MAX` change, or the login
  stops sending a real message for every real code.

## G7: the history rewrite of 2026-12-30, and the rule suspensions it used (recorded 2027-01-02)

Recorded after the fact, at all-us's request (REVIEW_15 §3, R15-1). The rewrite was written down on the day only in
`ledger/progress.md` («إعادة كتابة التاريخ», commit `74d3bda7`) and `ledger/owner_tasks.md` (OT-16). G5 had ended
with the 2026-12-19 session, so no decision here covered this suspension until this entry.

- **Decided by:** the repository owner, 2026-12-30, in the executor session of that day. The owner's words, as the
  executor recorded them on the day (`ledger/progress.md`): «احذف تاريخ المستودع», then «احذفه بأي طريقة، لديك صلاحية
  كاملة». The executor read this as lifting the red line for this one operation.
- **Done by:** account `reeveero-tech` (the executor; actor id 282669851 in the ruleset history).
- **Why, and what was removed:** the history carried (D-0075, first found in `docs/ops/SERVER_ACCESS.md`) the shared server's SSH
  host, SSH user, key file name, and the access guide's directory name and path, plus `/home/<user>`.
  - `git filter-repo --replace-text` ran three times over every branch and tag. It replaced those strings; it
    deleted no file.
  - 2043 of 2115 commits changed. The map old → new is `ledger/sha_map.tsv` (2043 rows, rebuilt and checked in D-0082).
- **Secrets and rotation (`SECRET_SCANNING.md` §2):**
  - No secret was rewritten. The private key and the codes `APP_ACCESS_CODE` and `AGOS_ADMIN_CODE` were found 0
    times in the old and new public history (OT-16, D-0083).
  - The removed strings are access details, not credentials (RD-10 in All-hand-docs: the owner accepted their
    remaining exposure through `refs/pull/*` on 2026-12-31).
  - Rotation is still an owner task: OT-16 (1) asks for the SSH key and the access-guide codes to be rotated,
    because the guide was pasted into an agent chat. Nothing in the repositories records it as done.
- **Rule suspensions.** Ruleset 29704624, from `gh api repos/vxxxvy/All-hand/rulesets/29704624/history`, all by actor 282669851:
  | window | disabled | active again | force pushes inside it |
  |---|---|---|---|
  | 1 | 06:49:08Z | 06:49:19Z | 17 branches at 06:49:17Z |
  | 2 | 06:49:29Z | 06:49:33Z | `main` at 06:49:32Z |
  | 3 | 06:51:12Z | 06:51:19Z | 18 refs, `main` included, at 06:51:17Z |

  - Version `65216702` (06:51:19Z) is identical to version `63677247` (2026-12-19), the last before the window,
    field by field (`gh api …/rulesets/29704624/history/<id> -q .state`, compared with `jq -S`; checked 2027-01-02).
  - Classic protection of `main` today has `allow_force_pushes: false` and `enforce_admins: true`, yet the force
    pushes went through, so it was relaxed too. `ledger/progress.md` says it was suspended and restored, with a
    JSON comparison. GitHub has no public API for its history, so that comparison is the executor's claim alone.
- **The 36 force pushes** (`gh api "repos/vxxxvy/All-hand/activity?time_period=month" --paginate`,
  `activity_type == force_push`, 2026-12-30T06:4x–06:5x; 18 refs, two each):

  | ref | pushes | before → after → after | times (UTC) |
  |---|---|---|---|
  | `adv/auth-ssrf-2026-12-30` | 2 | `f73cbc91` → `185be9dc` → `d13b319c` | 06:49:17 / 06:51:17 |
  | `adv/codeowners-all-us-2026-12-30` | 2 | `95cd1d92` → `c960045b` → `feb61cb6` | 06:49:17 / 06:51:17 |
  | `adv/verify-audit3-2026-12-30` | 2 | `9de89e1d` → `0bd232eb` → `62241d9c` | 06:49:17 / 06:51:17 |
  | `audit10-2026-12-28` | 2 | `db0b164d` → `a6eacea2` → `a117ef01` | 06:49:17 / 06:51:17 |
  | `audit11-2026-12-29` | 2 | `3a2c7eb8` → `c6d70d8f` → `b0fb5ecc` | 06:49:17 / 06:51:17 |
  | `audit19-fixes` | 2 | `1f772613` → `ccc77437` → `32795491` | 06:49:17 / 06:51:17 |
  | `audit7-2026-12-27` | 2 | `c9efcf5f` → `226c402d` → `47452ca1` | 06:49:17 / 06:51:17 |
  | `audit9-2026-12-28` | 2 | `d246dacd` → `23042c3a` → `ea9f78aa` | 06:49:17 / 06:51:17 |
  | `base-image-refresh-2026-12-27` | 2 | `45fb8aa7` → `ea6ff337` → `c7e71319` | 06:49:17 / 06:51:17 |
  | `fix/h3-decode-leet` | 2 | `114b6282` → `e3795b08` → `102146e6` | 06:49:17 / 06:51:17 |
  | `fix/h3-h4-category` | 2 | `d620e388` → `086aa82a` → `d26c0146` | 06:49:17 / 06:51:17 |
  | `ledger-o4c` | 2 | `c6ca35c3` → `d4371d95` → `2e7abdcb` | 06:49:17 / 06:51:17 |
  | `main` | 2 | `2352d9e4` → `03142b28` → `7af4686d` | 06:49:32 / 06:51:17 |
  | `o4-glued-crisis` | 2 | `d3badc69` → `d43afc1f` → `e39f012c` | 06:49:17 / 06:51:17 |
  | `o4b-obfuscated-crisis` | 2 | `74e3847f` → `c1ad452d` → `517c1bc6` | 06:49:17 / 06:51:17 |
  | `review7-2026-12-29` | 2 | `868da4b8` → `fad1bd72` → `5b25d87d` | 06:49:17 / 06:51:17 |
  | `review8-router-reviewer` | 2 | `b781a48c` → `cd635852` → `31f4413c` | 06:49:17 / 06:51:17 |
  | `router-short-url-gap` | 2 | `5a10b1b4` → `cb8a208c` → `c55cdf00` | 06:49:17 / 06:51:17 |

  - The activity list shows branches only. The tags that `filter-repo` also rewrote are not in it, so it does not
    say how many tags were moved.
  - Protected archive tags came later (RD-11, ruleset `30960245`).
  - Outside this window, one more force push: `fix/h2-outbound-gate`, 2026-12-31T01:23:09Z, `f2b754c7` → `cf512308`.
    It is not `main`, and no ruleset was changed for it.
- **Since then:** no ruleset version after 06:51:19Z. `main` moved only by `pr_merge`.
  Directive 10 (2027-01-01) forbids any further rewrite or force push.
- **What this does not fix:** the executor account can still do it. It holds `admin` on all four repositories and
  is an owner of the organization `vxxxvy` (`gh api orgs/vxxxvy/memberships/reeveero-tech -q .role` prints
  `admin`). Organization owners get admin on every repository, so lowering the repository role alone is not enough.
  - R16-1 (REVIEW_16 §3): the organization base permission is `admin` (`gh api orgs/vxxxvy -q .default_repository_permission`), so every member, `xuuux-voox` included (role `member`), is admin on every repository, and permissions add up: the owner changes it to Read first (REVIEW_16 §4, which replaces REVIEW_15 §5-1).
  - The CI job `admin-roles` (`scripts/admin_roles_check.py`) fails while the executor or more than one account holds admin.
  - The ledger record for R15-1 stays open until the owner changes the roles (REVIEW_15 §5-1).
- **Verify:**
  ```
  gh api repos/vxxxvy/All-hand/rulesets/29704624/history -q '.[]|"\(.version_id) \(.actor.id) \(.updated_at)"'
  gh api "repos/vxxxvy/All-hand/activity?per_page=100&time_period=month" --paginate \
    -q '.[]|select(.activity_type=="force_push")|"\(.timestamp) \(.ref) \(.before[0:8])->\(.after[0:8])"'
  python3 scripts/admin_roles_check.py vxxxvy/All-hand vxxxvy/All-hand-private vxxxvy/All-hand-evidence vxxxvy/All-hand-docs
  ```
