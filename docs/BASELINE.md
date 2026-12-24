# AGOS — Phase 0 baseline (code on main, 2026-12-04)

Built from the code, tests and CI on `main` (`e979a76e`, after #516–#519), not from older docs.
Every "works" below names the test that proves it. "Mock" means the external service is replaced by a fake in the
tests; nothing here is a live integration unless stated. Production runs `68a976e1`; none of this is deployed.

Legend: **Connected** = reached from an entry route in the running app. **Proven** = a test exercises the real code
path end to end (external services faked). **Gap** = what is missing or unverified.

## 1. Entry routes (`app/main.py` + routers)

| Route group | Path | Consumers | Goes through the orchestrator? | Proven by |
|---|---|---|---|---|
| Runs | `POST /api/runs`, `/plan`, `/clarify`, `/answer`, `/cancel`, `/events`, `/export`, `/evidence` (`app/main.py:387–736`) | UI (`ui/src`), Telegram | yes: `main.create_run` → `Orchestrator(run).execute()` (`main.py:547`) | `tests/test_core.py`, `test_lifecycle.py`, `test_plan_approval.py`, `test_resume.py` |
| Telegram | `POST /api/telegram/webhook`, `/api/admin/telegram/*` (`app/telegram.py:239–352`) | owner's bot | yes: `_launch_once` → `main.create_run` (`telegram.py:974`) | `test_tg_crash.py`, `test_tg_restart_process.py`, `test_tg_state*.py`, SIGKILL restart tests |
| WhatsApp | `GET/POST /api/whatsapp/webhook`, `/api/admin/whatsapp/*` (`app/whatsapp.py:467–571`) | Meta webhook, owner | inbound is stored as an inbox; outbound only as an approval request (`whatsapp.request`) | `tests/test_whatsapp.py` — **mock Graph API** |
| Owner admin | vault, Google/Gmail, requests, health (`app/admin.py`, 18 routes) | UI admin pages | owner actions, not agent tasks (approval executor) | `test_approvals_recovery_all_kinds.py`, `test_admin_vault.py` |
| Accounts/Operations | 18 routes (`app/accounts.py`) | UI | owner actions; signups only via approval | `test_operational_*`, `test_registration_approval_outcome.py` |
| Browser sessions | 18 routes (`app/browser_sessions.py`) | UI, agents' `read_with_session` (approval) | owner actions / approved reads | `test_browser_sessions.py` — **mock worker** |
| Tool admin | 10 routes (`app/tool_admin.py`) | UI tools page | owner sets tiers; MCP servers | `test_tool_registry.py` |
| Code exec tokens | 5 routes (`app/exec_guard.py`), 404 unless `ALLOW_CODE_EXEC=1` | owner | — | `test_exec_guard.py`, `test_exec_guard_abuse.py` |
| Auth | 6 routes (`app/auth.py`) | UI login (Telegram one-time code) | — | `test_auth.py` |
| Memory | `GET/PATCH/DELETE /api/memory*` (`main.py:779–831`) | UI memory panel | owner corrections | `test_memory*.py` |

No agent-task path bypasses the orchestrator: the only constructor of `Orchestrator` in `app/` is `main.py:547`,
and Telegram reaches it through `main.create_run`. One bypass of the **tool registry** inside the orchestrator was
found and fixed (B-25, research manager).

## 2. Orchestrator (`app/orchestrator.py`, 1813 lines)

Trace of one request: `POST /api/runs` → `Run` + `Orchestrator.execute()` (`:750`) → `_await_clarification` →
`check_prior` / `recall` (memory) → `orchestrate()` (plan via LLM, `_sanitize_plan`, depth-limited delegation /
sub-teams) → `_await_approval` (plan approval) → `research()` (research manager, B-25) → `run_dag()` /
`_dag_loop` (dependency DAG, concurrent tasks) → `run_task` → `_attempt` → `agents.run_agent` (tool loop through
`tools.call_tool` → `tool_registry.call` → `tool_contract.run`) → `review`/`verify` (independent verifier + arithmetic
and table audit) → `synthesize` / `build_report` → `final_verdict` → `deliver` → `remember` (memory write) →
`_persist_final`. State is persisted per step (`persist`, `store`), receipts in a hash-chained ledger
(`receipts.Ledger`, `:658`), resume via `app/resumer.py` and `_reuse_plan`/`_delta_plan`.

Proven: `test_core.py` (DAG, delegation, budget, tool loop), `test_resume.py`, `test_a4_resume_gaps.py`,
`test_final_review_sections.py`, `test_arithmetic_audit.py`, `test_agents_roles_e2e.py` (9 roles under one run).
Gap: real-model behaviour is only covered by `tests/integration` (network, skipped in CI) — **UNVERIFIED live**.

## 3. Agents (`app/agents.py`) — 9 roles

Each role is data (prompt + tools); every subtask spawns a fresh `run_agent` loop (max 6 steps).

| Role | Registered tools | Proven: task → registered tool → result → receipt |
|---|---|---|
| researcher | web_search, research_sources, fetch_url, world_bank, read_with_session, browser_handoff, account_register, ask_owner | `test_agents_roles_e2e.py` (web_search) |
| analyst | calculate, run_python, web_search, fetch_url, world_bank, toolsmith, ask_owner | same (calculate) |
| coder | run_python, run_shell, write_file, read_file | same (run_python, real sandbox) |
| writer | calculate, request_email, ask_owner | same (calculate) |
| strategist | web_search, fetch_url, world_bank, calculate, run_python, ask_owner | same (calculate) |
| teacher | run_python | same (run_python) |
| designer | web_search, fetch_url, ask_owner (**new, B-26**) | same (fetch_url) |
| translator | fetch_url, web_search, ask_owner (**new, B-26**) | same (fetch_url) |
| assistant | web_search | same (web_search) |

All 9 together under the orchestrator: every task `done`, 9 tool results each with a receipt, ledger chain verifies.
A role refused a tool it does not hold is tested (4 cases). Gap: `ask_owner`, `read_with_session`,
`browser_handoff`, `account_register`, `request_email` per-role paths are covered in their own module tests, not in
the 9-role test. Quality of real-model answers per role: **UNVERIFIED** (needs a live model run).

## 4. Tools — 18 builtins (`app/tools.py` `TOOLS`, policy `app/tool_registry.py` `BUILTIN_POLICY`)

11 auto / 7 approval. Side effects: read 8, compute 5, message 4, write_external 1. `approved_mail_send`,
`monitor_alert_mail`, `owner_mail_self_test` belong to no role (owner/system only). One gate:
`tool_registry.call` (name + role + effective tier) → `tool_contract.run` (schema, limits, timeout, retry, output
check, usage log). Approval tiers file an AGOS Request; `execute_approved` runs the stored args once through the
effects ledger. MCP tools (`mcp:<server>.<tool>`) default to approval and can never shadow a builtin; generated tools
(`gen:`) only after owner promotion (`toolsmith`).

Proven: `test_tool_registry.py`, `test_tool_contract.py`, `test_operational_toolsmith.py`, `test_mcp.py` (**mock MCP server**).

## 5. Effects ledger, approvals, operations, receipts

- `app/effects.py`: at-most-once external effects keyed by a derived idempotency key; unknown outcome → in_doubt,
  never re-executed. Proven: `test_effects_race.py`, `test_effects_replay_conflict.py`, `test_effects_review_recovery.py`.
- `app/approvals.py`: request lifecycle `pending → approved → executing → done|failed|in_doubt`, claim v3, recovery for
  every kind (`RECOVER_KINDS`), `account.register` resolved from its operation (B-24). Proven:
  `test_approvals_recovery_all_kinds.py`, `test_registration_approval_outcome.py` (SIGKILL).
- `app/operations.py`: durable multi-step operations with sealed steps (`step()` at most once). Proven:
  `test_operational_*`.
- `app/receipts.py`: per-run hash-chained (optionally keyed) ledger of tool calls and gate refusals. Proven:
  `test_operational_receipts.py`, `test_verification_chain.py`, `test_agents_roles_e2e.py`.

## 6. Memory — Graph + Vector (`app/memory.py`, `app/memory_hybrid.py`)

Write: `memory.extract_and_save` (after a run) → `MemoryStore.add` → `Hybrid.index` (vectors + entities + typed
edges, then `verify`). Recall: `Orchestrator.recall` → `Hybrid.signals` (vector match + graph neighbours ≤3 hops)
fused with lexical BM25 in `memory.recall`, each hit with its "why". Update: `PATCH /api/memory/{id}` → re-embed +
relink (**B-27 fixed: old text links were kept**). Conflicts: `conflicts_with` edges, shown to the planner; supersede
keeps history. Isolation: entity ids and every row carry the space hash. Backends: Postgres+pgvector via PostgREST
(durable) or process memory (dev/tests, `/health` says not durable).

Proven: `test_memory_hybrid.py` (write, recall, 2-hop graph, conflict, supersede, delete, isolation, edit),
`test_memory_hybrid_postgres.py` (real Postgres+pgvector+PostgREST in CI: migration, grants, RPCs, isolation,
edit relink, **restart survival**), `test_memory_idempotency*.py`, `test_memory_provenance.py`,
`test_memory_quality.py`, `test_memory_safety.py`, real-model ranking test (CI requires the model).
Gap: recall quality at production scale and on the production database — **UNVERIFIED**.

## 7. External integrations

| Integration | Code | Status |
|---|---|---|
| Telegram | `app/telegram.py`, `app/tg_state.py` | connected in production (owner uses it); tests mock the Bot API |
| WhatsApp (Meta Graph) | `app/whatsapp.py` | code + mock tests only — **UNVERIFIED live** |
| Gmail (AGOS Mail) | `app/admin.py` `gmail_send`, OAuth | mock tests only — **UNVERIFIED live** |
| MCP | `app/mcp_client.py`, `sandbox_worker/mcp_stdio.py` | mock server tests only — **UNVERIFIED live** |
| Browser worker | `browser_worker/` (separate image) | built in CI; tests use `MockWorker` — **UNVERIFIED live** |
| Sandbox worker | `sandbox_worker/` (separate image), `app/sandbox.py` | built in CI; local `run_python` runs for real in tests |
| LLM providers | `app/llm.py`, `app/providers.py` (OpenRouter) | faked in tests; live in production |

## 8. File and format generation

`app/formats.py` (`FORMATS`, `build`, `available`): docx, xlsx, pptx, pdf (Arabic font), csv, md. Consumers:
`GET /api/runs/{id}/export` (`main.py:617`), Telegram document reply (`telegram.py:1280`). Proven: CI builds every
format inside the Docker image (`ci.yml` step "the image can build every report format"), `test_formats.py`.

## 9. UI

`ui/` (Vite + React + Tailwind) is built into `web/v4` (committed build, served at `/`) and calls `/api/runs*`, `/api/memory*`, `/api/admin/*`, `/api/accounts*`,
`/api/auth/*`, `/api/formats`; the classic page (`web/index.html`, `/classic`) was retired on 2026-12-24. Gap: CI neither builds nor tests `ui/`, and nothing checks that the committed `web/v4` matches `ui/src` — **UNVERIFIED** behaviour in the browser.

## 10. Docker, CI, ops, backup

- `Dockerfile` (app; bakes the embedding model, `AGOS_EMBED_WARM=1`), `browser_worker/Dockerfile`,
  `sandbox_worker/Dockerfile`.
- `.github/workflows/ci.yml`: gitleaks (history + files), Postgres + pgvector + PostgREST, rclone/age, Vault Transit
  dev, `pytest -q` (~1580 passed / 10 skipped), image build + format build + offline embedder check, both workers
  built. `offsite-backup.yml`.
- `deploy/`: db backup, offsite backup/restore (rclone + age), restore checks, P1-1 production checks.
- Gap: the compose file used on the server (`/opt/agos-project`, project `agos`) is not in the repo; the offsite
  destination is an open owner decision — **UNVERIFIED**.

## Defects found in this phase

| ID | Severity | Where | Status |
|---|---|---|---|
| B-24 | HIGH | registration approval vs operation outcome | fixed #516 |
| B-25 | MEDIUM | research manager ignored owner tool tiers, no usage record | fixed #517 |
| B-26 | MEDIUM | designer/translator had no tools; no proof per role | fixed #518 |
| B-27 | MEDIUM | memory edit kept old graph links | fixed #519 |

## Map: user → orchestrator → agents → tools → memory → receipts

```
owner (UI / Telegram)
  └─ POST /api/runs ─ main.create_run ─ Orchestrator.execute
       ├─ memory recall: Hybrid.signals (vector + graph) + BM25 → planner context
       ├─ plan (LLM) → DAG of tasks (roles), sub-teams by depth
       ├─ research manager (registered read tools, owner tiers, usage log)
       ├─ per task: agents.run_agent
       │     └─ tools.call_tool → tool_registry.call (role + tier) → tool_contract.run
       │            ├─ auto: execute → receipt (receipts.Ledger, hash chain) + usage log
       │            └─ approval: approvals.create → owner → admin.execute_request
       │                   → effects ledger (at most once) / operations (sealed steps) → done|failed|in_doubt
       ├─ verify / audit / final verdict → deliver (report, formats)
       └─ memory write: extract_and_save → MemoryStore.add → Hybrid.index (+ conflicts, supersede)
```

## UNVERIFIED

- Live WhatsApp (Meta Graph), Gmail send, MCP servers, browser worker against real sites: mock tests only.
- Real-model quality per role and end to end (tests use scripted models).
- Memory recall quality on the production database and at its scale.
- The server's compose file and current production state (production is `68a976e1`; nothing here is deployed).
- `ui/` behaviour in a browser; whether `web/v4` matches `ui/src`.

## Next phases

1. Owner decision: deploy #512–#519 to production (requires approval), then a read-only production verification.
2. A CI check that builds `ui/` and compares it with `web/v4`; a browser smoke test of the main flows.
3. Live integration checks with owner-provided test accounts (WhatsApp test number, Gmail self-send, one MCP
   server), each recorded as evidence, never with production data.
4. A scripted end-to-end run against a real model on a staging copy, graded by the existing verifier.
