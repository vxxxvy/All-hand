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
- **Rules that still apply:** no self-approval, no use of the other account's credentials, no
  review published on behalf of the other account. The approving account must have read the
  diff at the exact HEAD it approves.
- **Not changed:** the ruleset, branch protection, repository visibility, Actions policy.
- **Known gap (open):** the ruleset has no required status checks, so a green CI run is not
  enforced by GitHub. Changing that needs a separate owner decision.
- **Verify:** `gh api repos/vxxxvy/All-hand/rulesets/29704624` and `.github/CODEOWNERS` on main.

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
