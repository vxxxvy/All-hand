# Work log (append-only)

## 2026-12-17, session 1 (executor reeveero-tech)
- Re-checked live state: main `32c94377`, 43 open PRs, ruleset 29704624 active, CODEOWNERS absent on main, protection `strict: true`.
- Found the merge-order trap (strict + stale-review dismissal) → D1.
- #573: pushed `43a3f7392b08cbd0ab918a99909162e6b6fe4bce` fixing review findings 1–3. Requested review from xuuux-voox.
- Requested re-review of #572 at `0da6fccb`.
- Nothing merged.
- **Next action:** start #579 by inventorying every outbound and side-effect call (`docs/security/OUTBOUND_CALL_INVENTORY.md`) on `fix/f3-side-effect-gateway`. Check CI run 50095265600 on #573.

## 2026-12-17, session 2 (executor reeveero-tech)
- D1: verified the ruleset, protection and supply-chain status (not required, red, not hidden). xuuux-voox approved #585 on `0a0f7637`; merged with `--match-head-commit` → main `edbc8644`. CODEOWNERS confirmed on main with no errors.
- #574 → `b9e74879` and #584 → `097af25b` (merge of main). GitHub carried the old approvals forward; the review body is pinned to the old SHA, so they are not counted. Not merged.
- D3: searched for staging and found none usable (see CURRENT_STATE §D3). No production data touched.
- D4: real Vault 1.21.4 (GPG-verified) passes 168 tests; pushed to #581 as `8a8117f6`; CI green.
- #573: CI green on `43a3f739`. B1 BLOCKED_EXTERNAL (D8).
- #579: `8b5f9f0b` + merge of main → `8d05d8dd`. Outbound inventory (70 sites, AST-checked), 5 owner tools, refusal tests (8/8 mutations caught), OTP codes kept out of receipts. Local suite 5270 passed.
- Nothing changed in protection, rulesets, secrets or production.
- CI on `8d05d8dd`: run 50106242984 success (5547 passed). Review requested: https://github.com/vxxxvy/All-hand/pull/579#issuecomment-7813937201
- **Next action:** wait for xuuux-voox reviews on #579 `8d05d8dd`, #574 `b9e74879`, #584 `097af25b`, #573 `43a3f739`, #572 `0da6fccb`, #581 `8a8117f6`. Then wait for reviews on #574/#584/#573/#572/#581.

## 2026-12-17, session 3 (executor reeveero-tech)
- After the xuuux-voox reviews: merged #574 on its approved head `b9e74879` (`--match-head-commit`). Main is now `c6d1a95a`. CI was green, and the approval was fresh, on that SHA.
- #584 → `7d8daf19` and #572 → `9526fe29` (update-branch). #584's approval was carried forward automatically and is not counted. Re-review requested; not merged.
- #579 → `e40c1257`, then `5370384e`. H1: structural guard proof, pinned guards, a counterfeit corpus, and a refusal test for every choke point with a transport-level recorder. H2: per-site pins in the test, with JSON as documentation only. H3: one scanner over app/, browser_worker/, sandbox_worker/ and scripts/, with an evasion corpus that includes passing a primitive by reference. A gap the review missed was found and fixed: `IMAP_FACTORY or imaplib.IMAP4_SSL`. D6: allowlists for model destinations (`MODEL_HOSTS`/`MODEL_EGRESS_HOSTS`) and substrate destinations (`app/egress.py`), with refusal tests. NIT: the robotparser check. 11/11 mutations caught. Local suite: 5326 passed. CI run 50122878815 on `e40c1257`: 4 failures. A Postgres test probed an unconfigured endpoint, which was the new refusal working as intended; the test now configures `INFRA_EGRESS_HOSTS`, as in `5370384e`.
- #573 → `6ec051c0`. F2: each store is read once. LOW: an unset store env makes the inventory incomplete. Merged main. Local suite: 5116 passed. B1 is still BLOCKED_EXTERNAL (D8).
- Added D9 (free provider default) and the owner configuration notes to DECISIONS_REQUIRED.
- Nothing changed in protection, rulesets, secrets or production.
- CI: #579 `5370384e` run 50125111144 success (5602 passed). #573 `6ec051c0` run 50125114947 success (5392 passed). #572 `9526fe29` success. Independent review requested on all three, and on #584 `7d8daf19`.
- **Next action:** wait for xuuux-voox reviews on #584 `7d8daf19`, #572 `9526fe29`, #579 `5370384e` and #573 `6ec051c0`. Merge only after a fresh approval on the exact SHA. Order for the conflicting PRs: #573 → #579 → #581 (#581 after D4).
