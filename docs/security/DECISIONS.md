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
  run on every `pull_request` without path filters. `integration_id 15368` is the `github-actions`
  app, so a `test` status from a user token or another app does not count.
- **`strict: true`:** a PR must be up to date with main. Updating the branch is a push, so it voids
  earlier approvals; the other account then approves again (G1).
- **Probe results:** see `docs/operations/CI_GATE_PROBES_2026-12-18.md`. That file is added in a
  follow-up PR, once all probes have finished.
- **Open, not closed by G2:** a workflow inside this repository that is given `statuses: write` or
  `checks: write` can publish `test` through `GITHUB_TOKEN`, attributed to app 15368. Today no
  workflow on main or in an open PR has these permissions, and `/.github/workflows/` needs a
  code-owner review. A CI guard against such permissions is a separate PR.
- **Rollback:** remove only this rule from the current ruleset (do not restore an older copy).
