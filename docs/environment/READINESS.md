# Environment readiness (Gates A–H): how the verdict is produced

- Checklist: `docs/environment/readiness/gates.json`. It has one entry per item of directive section 12. Each entry
  has the status `PASS` / `FAIL` / `UNVERIFIED` and evidence references (a file, test, PR, CI run, or a scan in
  All-hand-private).
- Evaluator: `python -m app.env_readiness` (deterministic, offline, no model). Exit code 0 means READY; 1 means
  NOT READY.
- Owner approval: `docs/environment/readiness/owner-approval.json`. It does not exist today. Only the owner creates
  it, in a reviewed PR, with these fields:
  - `approved_by: reeveero-tech`;
  - `decision: approve-first-real-import`;
  - `approval_ref`;
  - `gates_sha256`, the SHA-256 of the exact gates.json bytes approved. Any later edit to the checklist makes the
    approval stale.
- Enforcement in code: the OSS worker (`app/oss_controller.py`) refuses any task in `import` mode unless the
  evaluator returns `ENVIRONMENT_READY`. A green test suite or a model's opinion cannot open the gate.

## Link to the OSS policy

This gate is the precondition of `docs/ecosystem/OSS_INTEGRATION_POLICY.md`: no real import, no execution of
untrusted OSS, and no integration level above "manifest" without it. The mirror's `egress_guard: dns-check-only`
remains NOT READY. Only `netns-proxy`, proven on the runner host (Gate C), can satisfy Gate C. Mirrors, manifests,
contracts, licences, and restore evidence are kept as the policy requires. Nothing in this work deletes an original
capability of a project.

## Verdict on 2026-12-19

`ENVIRONMENT_NOT_READY`: 43 open items (G "Security/Policy before execution" passed with the OSS runner,
OSS_RUNNER.md). Critical gates B (1 FAIL, 7 UNVERIFIED), C (9 UNVERIFIED) and
D (1 FAIL, 4 UNVERIFIED) are not met, and there is no owner approval.
