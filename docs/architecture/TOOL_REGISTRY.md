# Tool registry, permission tiers and MCP

Status: built and tested locally (unit + integration tests against a real MCP server over stdio and HTTP).
Needs a production test after deploy (see "Production test plan"). No money needed, no DB migration.

## What it is

`app/tool_registry.py` is the single list of every tool an agent can call. `app/tools.py::call_tool(name, args,
allowed)` keeps its signature and now delegates to `tool_registry.call`, which decides by tier before anything runs.
The research engine registry (`app/research/registry.py`) is a different thing (search engines) and is unchanged.

Each entry (`ToolSpec`) declares:

| field | meaning |
|---|---|
| `name` | `web_search`, … for builtins; `mcp:<server>.<tool>` for MCP tools |
| `description`, `schema` | shown to the model; JSON Schema of the arguments |
| `source` | `builtin` or `mcp:<server>` |
| `tier` | `auto` (runs directly), `approval` (files an AGOS Request), `forbidden` (always refused) |
| `side_effect` | `read`, `compute`, `write_external`, `money`, `message` |
| `roles` | agent roles that may use it |

Defaults: every existing builtin is `auto` with the roles it had in `app/agents.py`, so behaviour is unchanged.
`request_email` is `message`/`approval` but marked native-approval: calling it only files an `email.send` request (as
before), so it runs directly. Every MCP tool defaults to `approval`.

## Tier enforcement (`tool_registry.call`)

1. Unknown name → refused (audit `unknown`). The role check (`allowed`) is kept.
2. `forbidden` → refused with an audit entry. There is no argument, role or override that executes it; forbidden tools
   are also hidden from the agent prompt.
3. `approval` → `approvals.create("tool.call", …)` stores tool name, exact arguments, their sha256, run id, workspace and
   side effect. The agent gets "بانتظار موافقة المالك (pending owner approval)" plus the request id, not a result. A
   duplicate pending request (same run + tool + args sha) returns the existing one.
4. `auto` → runs (`call_builtin` or MCP `call_tool`).

Approval round trip: the owner approves in Settings → طلبات AGOS. `admin.requests_approve` refuses (409, stays pending)
if the tool became forbidden, then claims the request (pending → approved under the existing lock, so it runs at most
once) and `tool_registry.execute_approved` re-checks that the tool still exists, is not forbidden and that the stored
args still match their sha, then executes exactly those arguments once and records done/failed. The result is shown to
the owner; it is not fed back into the (already finished) run.

## Tool contracts (`app/tool_contract.py`)

The tier says *who* may run a tool; the contract says *how* it runs. Every call (direct, or after the owner approves)
goes through `tool_contract.run` after the tier decision:

1. **Input**: the size limit (`max_input_bytes`), then a deterministic JSON-Schema subset (type, required, properties,
   min/maxLength, pattern, enum, minimum/maximum, items) on the *canonical* input — the exact value the tool receives,
   read the same way `tools.call_builtin` reads it, so every previously accepted form (`{"query": ..}`, a bare string,
   a single other key, a JSON string for object tools) still works. A violation runs nothing and says which field.
2. **Per-run limit** (`max_calls_per_run`), counted per run id and tool.
3. **Timeout** (`timeout_s`, `asyncio.wait_for`), set above the tool's own internal limits.
4. **Retry**: only idempotent tools (`fetch_url`, `world_bank`), only on transient failures (timeout, 429, 5xx,
   connection errors), exponential backoff. Search tools are not retried here: they already fall back across
   providers. MCP tools are never retried (idempotency unknown). Pending approvals and refusals are never retried.
5. **Output verification** (no model): non-text is converted, an empty success is a failure, `write_file` must carry
   the sandbox's write confirmation, output longer than `max_output_chars` is cut and says so. Then, in the agent,
   `gates.post_tool` and `receipts.record` (unchanged).
6. **Usage log**: one entry per call in `tool_usage.jsonl` next to the vault (0600, rotated at 5 MB) and in memory:
   tool, contract version, run, task, agent, status (`ok, error, timeout, invalid_input, limit, refused, pending`),
   attempts, duration, input/output sha256 prefixes and sizes, masked error. Never argument or output values.

`auth` names the credential a tool uses (`TAVILY_API_KEY`, the sandbox token, the owner channel, an approved browser
session, an MCP server's vault entry) — names only.

The **manifest** (`GET /api/admin/tools/manifest`) is every tool with its full contract and a sha256. It is stored in
`tool_manifest.json` at startup and on every manifest read; each difference from the previous snapshot (tool added,
removed, or which fields changed) is written to the tool audit log (`contract_added|removed|changed`).
`GET /api/admin/tools/usage?tool=&limit=` returns the log and per-tool totals (calls, ok, failed, retried, avg ms).

A test fails if a builtin has no contract, if any manifest entry misses one of the required fields, or if a
non-idempotent tool is retried.

## Permanent registration: the tool manifest (review 573-H1)

A tool exists only if `app/tool_manifest.json` lists it with the exact `spec_sha` it runs with
(`tool_registry.spec_sha`, which hashes name, schema, description, source, server, remote name, side effect and
its floor, default tier, roles, native approval and arg, and for an MCP tool the server's identity: `endpoint`).

- **What it is.** The manifest is a versioned file in the repository (`{"schema": "agos-tool-manifest-v1", "version": N, "tools": {...}}`) and ships in the image. It changes only through a pull request, reviewed by the Code Owner.
- **What runtime sources can do.** An MCP refresh (`mcp_client.registered_tools`) or a toolsmith promotion (`toolsmith.registered_tools`) can only propose a tool.
- **Where the check runs.** `tool_registry._live_tools`, `get`, `all_tools` and `freeze` admit a spec only when the manifest lists it as it is. Every path goes through `get`: an agent call (`call`), a data call (`call_data`), an approved call (`execute_approved`) and a run's frozen tool set.
- **Refusal reasons.** A tool is refused as:
  - `unlisted`: the manifest does not name it.
  - `spec_changed`: the manifest names it, but its definition or source has changed since review.
  - `manifest_missing` / `manifest_malformed`: the manifest is absent or broken. Nothing is admitted, builtins included (fail closed).
- **Audit and owner view.** Each refusal is audited once per definition (`tool_not_in_manifest`). The agent gets a message that names the manifest, and no approval is filed. `tool_registry.unlisted()` and `python scripts/tool_manifest.py --unlisted` list the refused tools with their current `spec_sha`, so they can be added in a PR.
- **Builtins.** Builtins are listed too. `python scripts/tool_manifest.py --check` (also run by `tests/test_tool_manifest.py`) fails when a builtin's definition differs from its entry. Changing a builtin therefore requires `--write-builtins` (which bumps the version) in the same PR.
- **Owner overrides.** An owner override (tier, roles) applies only to a registered tool. It cannot admit an unlisted one.
- **Generated tools.** A generated tool's hashed spec carries the full sha256 of its approved code (review 573-L1), so a manifest entry pins the exact code. Execution also re-checks that sha (`toolsmith.execute`).
- **Server identity (review 573-H2).** An MCP tool's spec carries `endpoint = mcp_client.server_identity(server)`: a sha256 of the transport and the normalized URL (scheme and host lowercased, default port dropped, path and query kept) or of the stdio command and its environment. Removing server `mail` and adding it again with the same name and tools at another URL (or another command) changes every `mcp:mail.*` spec_sha, so the manifest entry no longer matches (`spec_changed`) and every grant or pending approval bound to the old sha is refused. Header values (credentials, kept in the vault) are not part of it, so rotating a token needs no PR. Only the digest is hashed in; the URL itself is never written into the manifest. Builtins and generated tools have no endpoint, and their sha is unchanged.
- **Entry consistency (review 573-L3).** An entry whose `source` does not fit its name (`mcp:<server>.x` needs `mcp:<server>`, `gen:x` needs `generated`, anything else `builtin`) makes the manifest `manifest_malformed`: nothing is admitted.
- **Limitation (573-L2).** The hash pins WHERE a server is and what it declares, not how it behaves. A server at the same URL that keeps the same declaration but behaves differently, or whose host now resolves to another machine, is not detected (no TLS fingerprint or `server_info` pinning).
- **Deployment.** An existing deployment with MCP servers or promoted tools will see them refused until a reviewed PR lists them. This is intended: tools are permanent and reviewed, not added on demand.
- **Inventory before deploying (review 573-B1).** Run `python scripts/tool_manifest.py --inventory` on the deployed instance first. It is read-only and prints its MCP servers without secrets: header names only, the URL without its query (`?<redacted>`), a stdio command without its arguments and env values, plus the `endpoint` digest the spec pins, every MCP and generated tool with its current `spec_sha` and whether it is listed, and every pending `tool.call` approval. Copy the entries the owner wants to keep into a PR (`--unlisted` prints them in manifest form).
- **Pending approvals at deploy.** A pending `tool.call` request is not migrated. When the owner approves it after the deploy, `execute_approved` refuses it and runs nothing: `tool_gone` if its tool is not listed, and `spec_changed` if the request has no `spec_sha` or a different one. MCP requests filed before this change always carry the old sha, because the endpoint is new. The agent or the owner has to file it again after the tool is listed. The inventory shows these requests (`has_spec_sha`, `spec_matches`, `tool_listed`).

## Owner overrides

Stored in `tool_policy.json` next to the vault (`AGOS_TOOLS_DIR`, default `dirname(AGOS_VAULT_PATH)` = `/data/vault`),
mode 600, no DB. Rules:

- Tightening (auto → approval → forbidden) is always allowed.
- Loosening to `auto` is blocked for side-effect classes `money` and `message`. `effective()` re-applies this when
  reading, so a hand-edited file cannot make them auto either.
- `side_effect` can only be overridden for MCP tools. A name/description heuristic sets a floor (`money`/`message`
  words) that cannot be reclassified downward.
- Builtin role overrides may only remove roles, never add.
- Reset = `DELETE …/policy`. Removing an MCP server drops its overrides.

Audit: `tool_audit.json` (last 1000 entries: time, tool, tier, decision, run, request id, args sha256 — never the raw
arguments). Visible in the UI and via `GET /api/admin/tools/audit`.

## MCP client (`app/mcp_client.py`)

### Options compared

| option | verdict |
|---|---|
| Official `mcp` Python SDK as runtime client | Works, but pulls in httpx-sse/starlette/sse-starlette, pydantic-settings, pyjwt, jsonschema, opentelemetry into the app image; its stdio client spawns processes in the app container, which we must not do. |
| Minimal JSON-RPC client (chosen) | ~600 lines on `httpx` (already a dependency) + stdlib. Implements only what we need: `initialize`, `notifications/initialized`, `tools/list` (with pagination), `tools/call`, `ping` replies, JSON and SSE responses, `Mcp-Session-Id`, `MCP-Protocol-Version`, session DELETE. |
| SDK in tests only (chosen) | `mcp==2.3.0` in `requirements-dev.txt`; `tests/mcp_fixtures/server.py` is a real SDK server, so the client is tested against the reference implementation, not a mock. |

Protocol: the client offers `2025-11-25` and accepts any version the server answers from 2024-11-05 … 2025-11-25.
The stateless 2026-07-28 revision is not implemented (future work). Each operation is one short session (initialize →
op → DELETE), so there is no long-lived state to leak between runs; cost is one extra round trip per call.

### Transports and the secrets rule

- Streamable HTTP: runs in the app. URL rules: link-local/metadata (169.254.0.0/16, fe80::/10, fd00:ec2::/32,
  100.100.100.200) always blocked; private and loopback addresses only with `AGOS_MCP_ALLOW_PRIVATE=1`; public servers
  must be `https`. DNS is resolved once and the connection is pinned to that IP (Host header + SNI), no redirects,
  2 MB response cap, 30 s timeout.
- stdio: never spawned by the app. The app sends the session script to the sandbox worker's new endpoint
  `POST /mcp/stdio` (HMAC-signed like the other sandbox calls). The worker runs the command in its own sandbox workspace
  `mcp-<server>` (the sandbox's per-workspace uid) with no network, a clean environment (no app secrets exist in that container anyway), CPU/memory/time
  limits, and kills the uid afterwards (`sandbox_worker/mcp_stdio.py`). Without a configured sandbox, adding a stdio
  server returns 409 `stdio_needs_sandbox`. Env vars whose names look like secrets are rejected; stdio servers get no
  headers. Limitation: the server program must already exist in the sandbox image (python3/bash today; no npx, no
  network to fetch packages).

Server configs: `mcp_servers.json` next to the vault (mode 600) holds names, URLs, commands and header *names*. Header
values (tokens) go into the vault as `MCP_<SERVER>_H<n>` and are read only when the request is sent.

### Tool import checks

On add/refresh, tools are listed and validated: ≤100 tools per server, name `[A-Za-z0-9_.-]{1,64}`, description ≤2000
chars, schema must be an object, ≤16 KB serialized, depth ≤12, ≤600 nodes, no remote `$ref`. Invalid tools are skipped
and reported. Registered names are `mcp:<server>.<tool>`; the `mcp:` prefix means an MCP tool can never shadow a builtin
name, and `register()` refuses any collision. Arguments are checked against the stored schema (types, required) before a
call. Tool results are wrapped with an "untrusted external content" marker before reaching the model.

Classification: name/description heuristic (`pay`, `transfer`, `invoice`, `send`, `email`, `sms`, …) → `money` /
`message`; annotations only lower the class to `read` when `readOnlyHint: true` and `openWorldHint: false`; otherwise
`write_external`. Default tier stays `approval` regardless.

## Discovered tools (`app/tool_loader.py`)

Tools on the owner's disk join the registry by themselves: `local:<name>` (one-file tools in `<tools dir>/local/`),
`oss:<project>.<tool>` (imported projects in `<tools dir>/oss/`, run only on the private runner), `pip:<dist>.<tool>`
(entry point group `agos.tools`, installed in the private runner image and run only there), and MCP servers. The repository manifest still governs builtins. A discovered tool
is admitted by the runtime admission list `tool_discovery.json` and pinned by its `spec_sha` (code hash included).
A tool whose code changes is refused until the owner accepts it. Default tiers: `auto` for read/compute,
`approval` otherwise; the owner's own overrides always win. Discovery runs at start-up and through
`POST /api/tools/discover`. After each discovery, `tool_contract.snapshot()` rewrites `tool_manifest.json` with every
tool's description, schema and source. Full guide: [`docs/TOOLS_IMPORT.md`](../TOOLS_IMPORT.md). The isolated
executor is described in [`docs/PRIVATE_RUNNER.md`](../PRIVATE_RUNNER.md).

## Admin API (owner code, `X-Admin-Code`)

Report 9, H-4: in production the code without a Telegram session is accepted only from the server itself (loopback peer, no Cloudflare or proxy headers: `docker compose exec app ...`). From the internet the owner signs in with Telegram; the `curl $BASE` examples below are for a development server.

```
GET    /api/admin/tools                       list: name, source, default and effective tier, side effect, roles
GET    /api/admin/tools/audit?limit=100       audit entries
PUT    /api/admin/tools/{name}/policy         {"tier"?, "side_effect"? (MCP only), "roles"?}
DELETE /api/admin/tools/{name}/policy         reset to defaults
GET    /api/admin/mcp/servers                 servers (header names only)
POST   /api/admin/mcp/servers                 {"name","transport":"http"|"stdio","url"|"command","env"?,"headers"?,"roles"?}
POST   /api/admin/mcp/servers/{name}/refresh  re-list tools
DELETE /api/admin/mcp/servers/{name}          remove server, its vault headers and overrides
```

UI: Settings → حساب AGOS → «الأدوات والصلاحيات»: tool list with a tier selector per tool, MCP server list with
refresh/remove, add-server form, and the audit list. `tool.call` requests show tool, side effect and exact arguments in
طلبات AGOS with «موافقة وتشغيل» / «رفض».

## Owner-initiated external actions: the mail self-test

`POST /api/admin/mail/test` (owner only) used to call Gmail directly: no registry, no ledger, no receipt, and a
retry after a lost answer sent a second message. It now runs as an owner-authorized external action:

- **Registry:** the builtin `owner_mail_self_test` (`side_effect=message`, tier `approval`, native approval: the
  owner's authenticated click is the approval). No agent role has it, so `tool_registry.call` refuses it for every
  agent. If the owner sets the tier to `forbidden`, the endpoint refuses (409) and sends nothing.
- **Contract:** `tool_contract.BUILTIN["owner_mail_self_test"]`: the input schema (`to`, `idempotency_key`), never
  retried (`idempotent=False`), a timeout of 40 s, and the usage log.
- **Effects ledger:** the call runs under `effects.CHAIN = "owner-mail-test:" + sha256(Idempotency-Key)[:40]`:
  - A finished send under the same key is **replayed** with its stored receipt, so no second message goes out. This
    holds across a restart.
  - An **unknown outcome** (a transport error after the request left, or a crash mid-send) is **held** (409
    `in_doubt`, plus a review in AGOS Requests). It is never resent.
  - The same key with another recipient (the account changed) is a **conflict** (409). Nothing is sent.
  - If the ledger cannot record the intent, nothing is sent (503).
  - **Which Gmail answers allow a retry.** Only answers that prove nothing was accepted:
    - the access token could not be obtained, whether as a refusal or a network error (no request was sent). The
      token is taken once, before the send, and passed to `gmail_send`, so a token failure can never happen after
      the request might have left;
    - the connection was never made (`ConnectError`, `ConnectTimeout`);
    - a definite refusal: HTTP 400, 401, 403, 404, 413 or 429 (`admin.GMAIL_DEFINITE_REFUSAL`).
    These are recorded as failed, so the same key may try again.
  - **Every other answer is unclear.** This covers 5xx, 408, 409 and other statuses, a timeout or a broken
    connection after the request left, and a 200 without an id. Gmail may have kept the message, so AGOS looks it
    up by its own `Message-ID`. Each key has one fixed id, `<agos-mt-…@agos.invalid>`, sent as a header. The lookup
    is `messages?q=in:sent rfc822msgid:<id>`. A Message-ID is chosen by whoever writes a message, so an incoming
    message can carry the same one; a hit is therefore only a candidate. It counts as evidence only if every check
    of `admin.sent_proof_problems()` passes (deterministic, no LLM): exact `Message-ID`, `From` is the connected
    account, `To` is exactly the intended recipient, the token's mailbox (`users/me/profile`) is the connected
    account, and the `SENT` label is present (read with `format=metadata`, headers only, never the body):
    - Exactly one verified sent message resolves it: `state="confirmed"`, `resolved_by="in:sent rfc822msgid"`,
      `unclear_answer`, and a `proof` object with the checked fields.
    - Candidates that fail a check are never a receipt (roadmap P0: incoming Message-ID collision, wrong sender,
      recipient or mailbox). More than one verified match is also **unknown**: it means a duplicate.
    - Uniqueness is decided on **all** search results, not on the ones that pass (review of #511): every hit is
      read back (`admin.sent_candidates`), and the lookup resolves only if there is exactly one candidate in total
      and it passes every check. One valid plus one invalid candidate with the same Message-ID is **unknown**.
    - The search asks for `maxResults=MAIL_LOOKUP_MAX` (10). An answer with a `nextPageToken`, or a full page, means
      the results may be incomplete: inconclusive (`GmailBadResponse`), never a verdict.
    - Malformed 200 answers (invalid JSON, not an object, or missing/mistyped fields) from the profile, the search or
      the metadata read-back, and a read-back of another message id, raise `GmailBadResponse`. They are
      inconclusive: never `failed`, never a resend. Any other error while reconciling is inconclusive too.
    - The lookup always runs **all** three times, waiting 0, 2 and 5 s (`MAIL_LOOKUP_DELAYS`), because Gmail's
      search index can lag: a second message with the same Message-ID may appear only in a later lookup. It never
      stops at the first hit (owner re-review of `6dd8b143`). The total stays far below the contract's 40 s timeout.
    - It resolves only if every lookup completed, no lookup saw more than one candidate, all lookups together saw
      exactly **one** message id, the last lookup still sees it, and it passed every check in every lookup.
    - Otherwise the outcome is **unknown** (409 `in_doubt`): not found, a failed or malformed lookup (it ends the
      window at once: a gap is never a verdict), two candidates in one lookup or across lookups, a candidate gone
      in the last lookup, or a check failed in any lookup. The same key is never resent, even after a restart.
    - Limit: if Gmail does not keep the supplied `Message-ID`, an accepted message cannot be found, and the outcome
      stays in doubt. That is the safe direction: no duplicate, and the owner reviews it.
    - This rule comes from the owner's review of PR #506. Before it, any non-200 counted as a refusal, so a 500
      after acceptance allowed a second send.
- **Run id:** each request has its own run id, so the per-run call limit counts that request, not every retry of
  the key. Without this, the fourth retry would have been refused instead of replayed. A regression test covers it.
- **Receipt** (JSON, keyed `mac` = `effects.mac`; it stores a hash of the key, never the key itself):
  - `state="accepted"`: Gmail returned a message id, but the read-back could not be done (`confirm_error`). The
    provider's id is the only evidence; it is never upgraded without the read-back.
  - `state="confirmed"`: the message was read back (by id, or found as above) and passed every check of
    `sent_proof_problems()`; the receipt carries `proof`.
  - A read-back that **contradicts** the send (no `SENT` label, another Message-ID, sender, recipient or mailbox)
    is not a note on an accepted receipt any more: the outcome is **unknown** (409 `in_doubt`) and the key is held.
- **Clients:** the web UI and the v4 UI keep one `Idempotency-Key` per intended test until a receipt arrives. If
  no key is sent, the server issues one and returns it.
- **Tests:** `tests/test_mail_test_ledger.py` uses a mock Gmail transport, so it sends no real message. It covers
  replay, restart, unknown outcome, definite refusals (4xx) versus unclear answers (5xx after
  acceptance, found or not found by Message-ID, lookup failure), incoming Message-ID collision, wrong sender,
  recipient or mailbox, multiple matches, a read-back without `SENT`, refusal, concurrency on the same key, account change, ledger down, forbidden
  tier, key validation, authentication, and that no agent can reach the tool.

## Approved `mail.send` requests: through the effects ledger (roadmap phase 1.5)

Every approved `mail.send` request (`approvals` → `admin._execute_mail_request`) sends through the registry, the
tool contract and the effects ledger. There is no other path to Gmail.

- **Registry:** the builtin `approved_mail_send` (`side_effect=message`, tier `approval`, native approval). No agent
  role has it. Calling it through the registry only refuses (`خطأ`).
- **Contract:** `tool_contract.BUILTIN["approved_mail_send"]`: input `request_id` and `payload_sha` (sha256 of the
  stored payload), never idempotent, so it is never retried.
- **Ledger:** `effects.CHAIN = admin.mail_request_chain(req_id)` (`"mail-request:" + sha256(id)[:40]`), task
  `mail_request`, step 1. The key comes from the **request id**, not the attempt (`admin.mail_request_effect_key`).
  The ledger records the intent (`started`) **before** Gmail is called, then the proven result:
  - `done`: Gmail returned an id (`accepted`, or `confirmed` by a verified read-back), or an unclear answer was
    resolved by exactly one verified sent message. The receipt (schema `agos-mail-request-v2`) carries
    `request_id`, `effect_key`, `message_id_header`, `verification` and its `mac`. The same receipt is stored on the
    approval request, so the two are linked.
  - `failed`: only with evidence that nothing was sent (the request is not executing, the payload hash differs, no
    account, a token failure before the send, a connection never made, a status in `GMAIL_DEFINITE_REFUSAL`, or the
    ledger unavailable before the send → 503).
  - `unknown` → the request is **`in_doubt`**: every other answer (5xx after the send, 408/409, a lost answer, a
    200 without an id, an inconclusive or contradicting lookup, an exception, the execution timeout).
- **Same request again** (a restored/rolled-back requests file, a second approval, two concurrent executions): the
  ledger slot is the request's. `done` is **replayed** with its receipt and never resent. `started`/`unknown` stays
  `in_doubt` (an `effect.review` request is filed). Other content under the same request id is a conflict and is
  never sent. A replayed receipt must carry the same `request_id`.
- **Reconciliation:** `POST /api/admin/requests/{id}/reconcile` (owner only), for an `in_doubt` `mail.send` only. It
  looks the message up by its `Message-ID` with the same verified lookup (sender, recipient, mailbox, `SENT`
  label). Exactly one verified match → the ledger row and the request become `done` (`effects.reconcile_done`,
  `approvals.reconcile`, which keeps `in_doubt_result`). Otherwise → 409, still `in_doubt`. It **never sends**.
- **Gate:** `admin.gmail_send` calls `_mail_gate()` first. It sends only inside a ledger slot of a mail tool
  (`effects.ACTIVE`, set by `tool_contract.run`, in `admin.LEDGER_MAIL_TOOLS`: `owner_mail_self_test`,
  `approved_mail_send`, `monitor_alert_mail`). The out-of-ledger register `tool_registry.UNLEDGERED_EFFECTS` is
  **empty** since roadmap 1.7, so `admin.unledgered_mail(name)` refuses every name today; a future exception would
  have to be declared there, listed in `/api/admin/tools` and audited (`unledgered_send`). Anything else raises
  `MailOutsideLedger` before a message is built. A static test checks every `gmail_send` call site.
- **Crash safety** (`app/approvals.py`, from #511): claim (pending → approved, lease) → `start()` (approved →
  `executing`, fsynced, fail closed with `store_not_durable`) → the ledger slot → Gmail. `recover_stale()` closes
  stale requests (approved v2 never executing → `failed` sent:false; executing → `in_doubt`). A late `finish()`
  keeps the recovered status.
- **Tests** (mock Gmail transport, no real message): `tests/test_mail_send_ledger.py`,
  `tests/test_approvals_mail_outcome.py`, and `tests/test_approvals_mail_crash.py`. The crash test kills a separate
  process (SIGKILL) after the claim, before the send, after Gmail accepted, after the ledger result but before
  `finish()`, and after Gmail accepted but before the ledger result. It restarts, restores the request to pending,
  approves again, and checks that nothing is ever sent twice.

### Monitor alert mail (roadmap phase 1.7)

- `app/monitor.py` `check_once()` gives each batch of changes one **alert id** (`monitor.alert_id(check time,
  changes)`). `_notify()` queues the Telegram notice in the durable Telegram outbox under `monitor:<alert id>`
  (de-duplicated there) and sends the mail only through `admin.send_monitor_alert` → `tool_contract.run` →
  builtin `monitor_alert_mail` (`message` / native approval, no agent role), under
  `effects.key(monitor_alert_chain(alert id), "monitor_alert", "monitor_alert_mail", 1)`.
- The recipient is **not an input**: always the connected account itself. The builtin refuses to send unless the
  current chain is its own alert's chain (so even a slot named `monitor_alert_mail` in another run cannot send).
- Outcomes (`send_monitor_alert`, never raises): `sent` / `replayed` (receipt `agos-monitor-alert-v1`: `alert_id`,
  `effect_key`, `Message-ID`, `verification` accepted|confirmed, `mac`), `failed` (evidence nothing was sent; the same
  alert may be tried once more), `in_doubt` (unknown; never re-sent under that key), `refused` (ledger down, tool
  forbidden, bad id: nothing sent), `skipped` (no account). The last outcome is in `/api/admin/health` →
  `monitor.last_alert` (owner only).
- Tests (mock Gmail, no real message): `tests/test_monitor_alert_ledger.py` (slot and receipt, replay,
  concurrency, unclear answers, refusals, timeout, ledger down, forbidden, no side path, check_once, SIGKILL before
  the send / after Gmail accepted / before the ledger result → restart → never resent). Mutation: 9/9 killed.

Not covered yet:
- Recovery covers every request kind (`approvals.RECOVER_KINDS = KINDS`, see "Crash recovery for every request
  kind" below). Not proven against live services: WhatsApp (Meta Graph) and MCP tools are tested with mocks only.
- Reconciliation relies on Gmail keeping the supplied `Message-ID`. If it does not, the request stays `in_doubt`
  and the owner decides.

## Crash recovery for every request kind

Every kind that executes records `executing` durably (`approvals.start(req_id, lease_s)`) before it acts
(`admin._execute_other_request`). The lease is the execution budget (`admin.exec_budget`: the contract's full run for
`tool.call`, else 240 s) plus 60 s, so a live execution is never recovered under it. If the store is not durable,
nothing executes. `recover_stale()` (startup + every minute) closes a stale request per kind and never executes it again:

| left as | kind | recovered as |
|---|---|---|
| approved (claim_v 3) | any | failed, `executed: false` (execution starts only after `executing`) |
| approved / executing | `effect.review` | done (`reviewed`, `executed: false`) |
| executing (or approved by older code) | `browser.session_read`; `tool.call` read/compute in the request **and** the registry | failed, `external_effect: false` |
| executing (or approved by older code) | `mail.send`, `whatsapp.send`, `account.register`, `tool.promote`, any other `tool.call` | in_doubt (owner decides) |

Live outcomes: an approved `tool.call` runs in the effects ledger under the request's slot (`approved_call_chain`):
guarded tools are replayed, never repeated, and an unknown outcome is in_doubt. `whatsapp.send`: ConnectError /
ConnectTimeout / 4xx → failed (`sent: false`); a dropped answer after connecting, 5xx, 408 → in_doubt
(`sent: "unknown"`); a 200 is a send. Unexpected errors or timeouts after `start`: in_doubt if an external effect is
possible, else failed. Tests: `tests/test_approvals_recovery_all_kinds.py` (incl. SIGKILL).

## Tests

- `tests/test_tool_registry.py`: tier enforcement, forbidden refusal + audit, overrides (tighten, blocked loosening for
  money/message, hand-edited file, role subset), approval round trip (pending → approve → executes stored args once,
  second approve refused, sha mismatch refused, forbidden-after-filing refused), email flow unchanged.
- `tests/test_mcp.py`: real SDK server over streamable HTTP (JSON and SSE modes) and stdio (direct and through a mock
  sandbox transport), list/register/call, default tier approval, no shadowing of builtins, oversized/deep/remote-ref
  schemas rejected, URL rules (metadata, private, http), secret headers go to the vault, admin endpoints.
- Full suite: run `python -m pytest -q`.

## What the owner must do

Nothing to keep current behaviour. Optional: choose tiers per tool in the UI; add an MCP server (an owner decision:
which server and which token to trust). Any MCP tool stays «بموافقة المالك» until the owner changes it.

## Costs

None. No new production dependency, no paid service. MCP servers the owner adds may have their own costs.

## Production deploy

1. Rebuild and restart the `app` and `sandbox` images (sandbox Dockerfile now copies `mcp_stdio.py`). No migration,
   no compose change required.
2. Optional env on the app: `AGOS_TOOLS_DIR` (default = vault dir), `AGOS_MCP_ALLOW_PRIVATE=1` only if an MCP server
   runs on the internal compose network. stdio needs the existing `SANDBOX_SOCKET` and `SANDBOX_SECRET`.

## Production test plan

```
export BASE=https://agos.waslareev.dpdns.org ADMIN=<owner code>
curl -s $BASE/health
curl -s -H "X-Admin-Code: $ADMIN" $BASE/api/admin/tools | head -c 600     # builtins, all "auto" except request_email
curl -s -X PUT -H "X-Admin-Code: $ADMIN" -H 'Content-Type: application/json' \
     -d '{"tier":"approval"}' $BASE/api/admin/tools/calculate/policy        # tighten one tool
# run a task that uses calculate → a «تشغيل أداة» request appears in طلبات AGOS; approve it → result shown once
curl -s -X DELETE -H "X-Admin-Code: $ADMIN" $BASE/api/admin/tools/calculate/policy
curl -s -H "X-Admin-Code: $ADMIN" "$BASE/api/admin/tools/audit?limit=5"
# optional, owner decision: add a public https MCP server
curl -s -X POST -H "X-Admin-Code: $ADMIN" -H 'Content-Type: application/json' \
     -d '{"name":"docs","transport":"http","url":"https://<server>/mcp"}' $BASE/api/admin/mcp/servers
```

Not yet tested in production: the sandbox `/mcp/stdio` endpoint under the real uid/jail setup (tested locally through
the session script and a mock sandbox transport only).

## Remaining risks

- Classification is heuristic; a money tool with an innocuous name is `write_external` (still `approval` by default).
- MCP descriptions and results are untrusted; they are marked, but prompt injection is not prevented.
- Approved results are not returned to the waiting run.
- 2026-07-28 stateless protocol not supported; per-call session adds latency.
