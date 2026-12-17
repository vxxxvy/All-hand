# Owner decisions required

Living list (directive §15). Each item is recorded once. Silence is not approval. Work that does not depend on an item continues.

| ID | Decision | Evidence | If no decision | Options | Recommendation | Affects | Independent work continues? |
|---|---|---|---|---|---|---|---|
| D1 | Merge order of the three approved PRs | `strict: true` + `dismiss_stale_reviews_on_push`: only the first merge keeps its approval (CURRENT_STATE_2026-12-17 §1) | Nothing merges | (a) #585 first, then update #574/#584 and re-review; (b) another order; (c) do nothing | (a): code-owner enforcement takes effect before anything else lands | #585, #574, #584 | Yes |
| D2 | Which MCP/generated tools are permanently admitted to `app/tool_manifest.json` | #573 review 00faee31, B1 | Manifest stays builtin-only, and every MCP/generated tool is refused at deploy | (a) list the tools to keep; (b) refuse all, in writing | Run `--inventory` on the deployed instance first, then decide | #573 | Yes |
| D3 | Hosted Supabase **staging** project for #580 E1 | #580 review b7efe001 | #580 stays blocked | (a) provide a staging project (no production data); (b) defer | (a) | #580 | Yes |
| D4 | Real Vault KV + Transit for #581, or a written waiver of anchor-off | #581 review 2df9de9f; real-Vault tests skipped in CI | #581 stays blocked | (a) provide a test Vault; (b) a written, risk-accepting waiver | (a): a waiver leaves unkeyed run ledgers forgeable by a full-chain writer | #581 | Yes |
| D5 | Permanent isolated runner host (cost and exposure) | Directive §8; #542 ENVIRONMENT_NOT_READY | No OSS import and no host-level egress evidence | (a) choose a host; (b) defer | Defer until P0 lands | #540–#543 | Yes |
