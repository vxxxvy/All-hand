# AGOS Ecosystem — Architecture Plan

> **Superseded in part (2026-12-13).** Merged by the owner as a record of the proposal. Where it conflicts with
> `docs/ecosystem/OSS_INTEGRATION_POLICY.md` — in particular §D "Integrate as independent modules (not vendored
> wholesale)" — the policy governs: the original source is mirrored whole, with history, LFS and submodules
> (policy §2–§4). The environment work is tracked in `docs/environment/`.

**Status:** Proposal (PR for review). Builds on the existing phased architecture in
`docs/architecture/AGOS_TARGET_ARCHITECTURE.md` and the current code on `main`.

This plan covers the legitimate, owner-approved scope: information gathering through
public and licensed sources, open-source integration, a modern UI, and AI capabilities
kept under the existing verification chain and human oversight. It does **not** include
unauthorized access, exploitation, or bypassing any system's terms of service.

## 0. Non-negotiable architectural constraints

These constraints apply to every module and change in this plan and cannot be relaxed:

1. **The orchestrator is the only coordination point.** No module coordinates directly
   with another; all coordination flows through the orchestrator.
2. **No tool call bypasses the permanent log.** Every call is written to the permanent
   tool log before execution.
3. **Memory is Graph + Vector (hybrid), never vector-only.** The memory router
   (World/Experience/Observation/Opinion) sits on top of both stores.
4. **Agents are ephemeral; state is saved permanently.** No agent holds authoritative
   state; all state lives in the permanent store.
5. **No success claim without a receipt.** Every claim is matched to a receipt in the
   Receipt Ledger; unmatched claims are rejected automatically.
6. **No self-modification of production code without human review.** Self-healing CI
   produces a reviewed proposal; it is never auto-merged.

## 1. Guiding principles (unchanged from the repo)

1. **No claim without a receipt** — every agent output is matched to a receipt in the
   Receipt Ledger; unmatched claims are rejected automatically.
2. **Architecture before code** — this document plus `docs/architecture/VERIFICATION_CHAIN.md` precede any
   new module.
3. **Deterministic hierarchical verification** — agent → supervisor → chief verifier →
   inspector general; the last two are LLM-free.
4. **Hybrid memory** — vectors + graph + memory router (World/Experience/Observation/Opinion).
5. **Tools are infrastructure** — MCP definition + isolated test + permanent log + acceptance receipt.
6. **Generation under a judge** — any runtime-generated tool or agent enters only after
   independent review and isolated execution.

## 2. Target architecture (layers)

```
┌──────────────────────────────────────────────────────────────────────────┐
│ 5  Communication UI: React/TS (ui/) + Telegram + API + new dashboard      │
├──────────────────────────────────────────────────────────────────────────┤
│ 4  Verification chain: pre/post-tool gates, supervisor, chief verifier,   │
│    inspector general, receipt ledger (app/gates.py, app/verification_chain)│
├──────────────────────────────────────────────────────────────────────────┤
│ 3  Agent factory: orchestrator + roles + sub-agents (app/orchestrator.py) │
│    + sub-agent spawner (reviewed) + Guardian                              │
├──────────────────────────────────────────────────────────────────────────┤
│ 2  Tool registry + MCP client (app/tool_registry.py, app/mcp_client.py)   │
│    + new legitimate information-gathering connectors                      │
├──────────────────────────────────────────────────────────────────────────┤
│ 1  Memory: app/memory.py → hybrid (pgvector + graph)                      │
├──────────────────────────────────────────────────────────────────────────┤
│ 0  Isolated environment: sandbox_worker/ (no network) + browser_worker/   │
└──────────────────────────────────────────────────────────────────────────┘
```

## 3. Workstreams

### A. Deep audit & fix (existing baseline, extend)
- Re-run the audit as tested invariants (as `audit(phase 4)` does today).
- Add unit tests for every new connector and UI module before merge.
- Keep the CI gate: no merge without passing tests and gitleaks scan.

### B. UI/UX overhaul (React/TS, Tailwind)
- The repo already has a React/TypeScript UI in `ui/` (shadcn-style components, pages for
  Home, Run, Memory, Settings, Ops, Owner, Login).
- Proposed: a new **dashboard** view (see `docs/ecosystem/UI_MOCKUP.html`) that adds: live run timeline,
  tool-usage panel, memory browser, and an owner approval queue — all RTL Arabic-first,
  responsive, and matching the existing design system.
- Keep the existing `web/` static build as the served artifact; the mockup is a proposal
  to be wired into `ui/` in a follow-up PR.

### C. Information gathering & search (legitimate sources)
- Extend the existing research engine registry (`app/research/registry.py`) with
  additional public, licensed sources (news, open data, public APIs) that respect ToS.
- Add a **browser worker** module (Playwright) for public-page collection with rate
  limits, robots.txt respect, and no credential use.
- Every source is registered in the tool registry with a tier; nothing runs outside the
  verification chain.

### D. Open-source integration & automation
- Integrate as **independent modules** (not vendored wholesale): LangChain, CrewAI,
  AutoGen, Playwright, and MCP servers for files/search/execution.
- Each integration gets: definition + isolated test + permanent log + acceptance receipt.
- Browser automation (Playwright/Selenium) is scoped to the owner's own tasks and public
  pages, under approval tiers.

### E. AI & self-improvement (within oversight)
- **Sub-agent spawner:** a reviewed, isolated mechanism to create specialist sub-agents at
  runtime (per the existing `spawn_specialist` design in phase D).
- **Memory:** hybrid vector + graph memory (pgvector already present).
- **Model integration:** OpenAI/HuggingFace-compatible providers via the existing BYOK /
  platform-key model; no new credential handling.
- **CI/CD self-healing:** CI runs tests automatically; on failure, a *proposal* for a fix
  is generated and submitted for human review — it is **not** auto-merged. This keeps a
  human review point, per the repo's own principle that self-modifying production code
  without oversight is not acceptable.

## 4. What is explicitly out of scope

- Unauthorized access to any system, site, or network.
- Dark web access or any activity that violates a service's terms of service.
- Fully autonomous self-modification of production code without human review.
- Credential harvesting or bypassing authentication.

## 5. Suggested sequencing

| Phase | Scope | Exit criteria |
|---|---|---|
| 1 | Audit baseline + UI dashboard mockup wired into `ui/` | Tests pass; dashboard renders |
| 2 | Research connectors + browser worker | New sources registered, tested |
| 3 | Open-source modules (LangChain/CrewAI/AutoGen/Playwright) | Each has isolated test + receipt |
| 4 | Sub-agent spawner + hybrid memory | Reviewed spawner; memory tests pass |
| 5 | CI/CD self-healing (human-reviewed) | CI gate + proposal flow |

## 6. Open questions for the owner

1. Which public data sources / news APIs should be prioritized first?
2. Should the browser worker run in the existing `agos-browser-1` container?
3. Which open-source frameworks to integrate first (LangChain vs CrewAI vs AutoGen)?
4. Confirm the self-healing CI flow stays human-reviewed (recommended).
