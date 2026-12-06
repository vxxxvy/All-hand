# AGOS — Open-Source Tools & Integrations (Proposal)

Each integration is added as an **independent module** with: definition + isolated test +
permanent log + acceptance receipt, per the repo's tooling principles.

This document separates three distinct categories, because they carry different
obligations:

- **Open-source software (OSS):** code you can self-host and modify. License terms govern
  redistribution and modification; there is no API quota.
- **Commercial / hosted services:** SaaS APIs you call. Governed by the provider's Terms
  of Service, API limits, and data-use policies; results may be restricted.
- **Public data sources:** open datasets and public APIs. Governed by each source's terms,
  rate limits, and any attribution requirements.

> **Verification status.** Each row below is marked **Verified** (checked against the
> linked official source at the time of writing) or **Needs verification at integration
> time** (the linked source must be re-read before the module is enabled). Licenses, ToS,
> versions and rate limits change; re-verify every claim at integration time.

> **General rule:** before integrating any tool or source, read its current license / ToS
> and rate limits at the linked official page. The details below are a starting point and
> must be re-verified at integration time.

---

## 1. Agent orchestration frameworks (open-source software)

| Tool | Official repo | License | API / terms | Result storage & reuse | Attribution | Status |
|---|---|---|---|---|---|---|
| **LangChain** | https://github.com/langchain-ai/langchain | MIT | No hosted API; self-hosted. LangSmith (hosted) is separate and commercial | You own your data; no provider storage when self-hosted | MIT attribution if redistributing | Verified |
| **CrewAI** | https://github.com/crewAIInc/crewAI | MIT | Self-hosted; CrewAI Enterprise is commercial | Self-hosted, no provider storage | MIT attribution if redistributing | Verified |
| **AutoGen** | https://github.com/microsoft/autogen | MIT (some components under other licenses) | Self-hosted; optional Azure OpenAI backend is commercial | Self-hosted; backend provider terms apply if used | MIT attribution if redistributing | Verified |
| **LangGraph** | https://github.com/langchain-ai/langgraph | MIT | Self-hosted | Self-hosted | MIT attribution if redistributing | Verified |

## 2. Browser automation & data collection (open-source software)

| Tool | Official repo | License | API / terms | Result storage & reuse | Attribution | Status |
|---|---|---|---|---|---|---|
| **Playwright** | https://github.com/microsoft/playwright | Apache-2.0 | Self-hosted; no API quota. Respect target sites' robots.txt and ToS | You store results; must respect each target site's terms | Apache-2.0 attribution if redistributing | Verified |
| **Selenium** | https://github.com/SeleniumHQ/selenium | Apache-2.0 | Self-hosted | You store results; respect target sites' terms | Apache-2.0 attribution if redistributing | Verified |
| **BeautifulSoup** | https://www.crummy.com/software/BeautifulSoup/ | MIT | Self-hosted | You store results; respect target sites' terms | MIT attribution if redistributing | Verified |
| **lxml** | https://github.com/lxml/lxml | BSD-3-Clause | Self-hosted | You store results | BSD attribution if redistributing | Verified |
| **httpx** | https://github.com/encode/httpx | BSD-3-Clause | Self-hosted | You store results | BSD attribution if redistributing | Verified |
| **requests** | https://github.com/psf/requests | Apache-2.0 | Self-hosted | You store results | Apache-2.0 attribution if redistributing | Verified |

## 3. Search & information gathering (commercial / hosted services)

| Tool / API | Official page | License / ToS | API terms | Result storage & reuse | Attribution | Status |
|---|---|---|---|---|---|---|
| **Tavily** | https://tavily.com | Commercial SaaS | Rate limits and usage tiers per plan; ToS at https://tavily.com/terms | Results may be cached by provider; check plan terms for reuse | Check provider requirements | Needs verification at integration time |
| **SerpAPI** | https://serpapi.com | Commercial SaaS | Rate limits per plan; ToS at https://serpapi.com/terms | Provider may retain results; check plan terms | Check provider requirements | Needs verification at integration time |
| **Brave Search API** | https://brave.com/search/api/ | Commercial SaaS | See storage/training/redistribution rules below | See below | See below | Verified |
| **NewsAPI** | https://newsapi.org | Commercial SaaS (free tier limited) | Rate limits; ToS at https://newsapi.org/terms | Free tier restricts storage/redistribution; check terms | Check provider requirements | Needs verification at integration time |
| **GDELT** | https://www.gdeltproject.org | Open data (public) | Public API; no key required; see https://blog.gdeltproject.org | Open dataset; reuse permitted with **mandatory attribution** | **Required** (see below) | Verified |

### 3.1 Brave Search API — storage, redistribution and training rules

Source: https://brave.com/search/api/ (official FAQ, verified).

- **Permanent storage / building a database is prohibited by default.** Brave states: *"If
  you would like to store the API results in part or whole (for example, to train or tune
  an LLM), you will need to subscribe to a plan that explicitly grants storage rights.
  Plans with storage rights grant special permissions which are not covered in the general
  Terms of Service."* Storing results in part or whole therefore requires a plan that
  explicitly grants storage rights.
- **Transient cache exception.** Operational, transient caching needed to serve a single
  request (e.g. an in-memory cache that is not persisted and not reused to build a
  database) is permitted as normal operation. This is distinct from permanent storage.
- **No redistribution.** The Brave Search API does not grant rights to third-party content
  such as webpages. Customers who access URLs returned by the API must comply with the
  copyright terms of the page publishers. Do not redistribute raw results.
- **No training / evaluation / improvement of AI models without a storage-rights plan.**
  Using results to train or tune an LLM requires a plan that explicitly grants storage
  rights. Without such a plan, results may not be used to train, evaluate or improve AI
  models.
- **Receipt vs. raw content.** AGOS keeps a **permanent Receipt** (the record that a call
  happened: timestamp, query, tool, outcome) in the Receipt Ledger. That is metadata about
  the call and is permitted. The **raw search-result content** is subject to the storage
  restrictions above and must not be persisted merely because AGOS requires a permanent
  log. Do not save prohibited raw content to satisfy the receipt requirement.

### 3.2 GDELT — attribution (mandatory)

Source: https://www.gdeltproject.org/about.html (Terms of Use, verified).

- GDELT datasets are available for **unlimited and unrestricted use** for any academic,
  commercial or governmental purpose without fee.
- **Attribution is mandatory, not optional.** GDELT's Terms of Use state: *"any use or
  redistribution of the data must include a citation to the GDELT Project and a link to
  this website (https://www.gdeltproject.org/)."*
- **Required attribution format:** cite the GDELT Project and link to
  https://www.gdeltproject.org/ wherever GDELT data is used or redistributed.
- **Optional attribution** (recommended, not required): crediting GDELT's funders and
  partners (e.g. Google Jigsaw) is appreciated but not a term of use.
- Do not describe the mandatory citation as merely a recommendation.

## 4. Public data sources (open data / public APIs)

| Source | Official page | License / terms | API terms | Result storage & reuse | Attribution | Status |
|---|---|---|---|---|---|---|
| **Wikipedia API** | https://www.mediawiki.org/wiki/API | CC BY-SA / GFDL for content | Public API; rate limits; see https://www.mediawiki.org/wiki/API:Etiquette | Reuse under CC BY-SA with attribution | Attribution required (CC BY-SA) | Verified |
| **OpenAlex** | https://openalex.org | CC0 (data) | Public API; rate limits; see https://docs.openalex.org | Open data; reuse permitted | CC0, no attribution required | Verified |
| **Crossref** | https://www.crossref.org | Public API | Rate limits; see https://www.crossref.org/documentation/retrieve-metadata/rest-api | Metadata reuse permitted | Check provider guidance | Needs verification at integration time |
| **Common Crawl** | https://commoncrawl.org | Open dataset | Public dataset; see https://commoncrawl.org/terms-of-use | Reuse permitted under terms | Check terms | Needs verification at integration time |

## 5. Memory & retrieval (open-source software)

| Tool | Official repo | License | API / terms | Result storage & reuse | Attribution | Status |
|---|---|---|---|---|---|---|
| **pgvector** | https://github.com/pgvector/pgvector | PostgreSQL license | Self-hosted | You store results | PostgreSQL license if redistributing | Verified |
| **Chroma** | https://github.com/chroma-core/chroma | Apache-2.0 | Self-hosted | You store results | Apache-2.0 attribution if redistributing | Verified |
| **Qdrant** | https://github.com/qdrant/qdrant | Apache-2.0 | Self-hosted (cloud is commercial) | You store results | Apache-2.0 attribution if redistributing | Verified |
| **NetworkX** | https://github.com/networkx/networkx | BSD-3-Clause | Self-hosted | You store results | BSD attribution if redistributing | Verified |
| **sentence-transformers** | https://github.com/UKPLab/sentence-transformers | Apache-2.0 | Self-hosted; model licenses vary | You store results | Apache-2.0 attribution if redistributing | Verified |

## 6. AI model integration (open-source software + hosted providers)

| Tool | Official repo/page | License | API / terms | Result storage & reuse | Attribution | Status |
|---|---|---|---|---|---|---|
| **OpenAI SDK** | https://github.com/openai/openai-python | Apache-2.0 (SDK) | Hosted API; ToS at https://openai.com/policies/terms-of-use | Provider may retain data per ToS; check data-usage policy | Check provider requirements | Verified (SDK license); cloud ToS needs verification at integration time |
| **HuggingFace transformers** | https://github.com/huggingface/transformers | Apache-2.0 | Self-hosted; model licenses vary per model card | You store results | Apache-2.0 attribution if redistributing | Verified |
| **Ollama** | https://github.com/ollama/ollama | MIT | Self-hosted, offline | You store results | MIT attribution if redistributing | Verified |
| **vLLM** | https://github.com/vllm-project/vllm | Apache-2.0 | Self-hosted | You store results | Apache-2.0 attribution if redistributing | Verified |

> **Note on SDK vs. cloud terms.** The license of an SDK (e.g. Apache-2.0 for the OpenAI
> Python SDK) governs the SDK code itself. It does **not** govern the hosted cloud service
> you call through it, which is subject to the provider's separate Terms of Service and
> data-usage policy. Do not treat the SDK license as permission to store or reuse cloud
> results.

## 7. CI/CD & quality (open-source software)

| Tool | Official repo | License | API / terms | Result storage & reuse | Attribution | Status |
|---|---|---|---|---|---|---|
| **GitHub Actions** | https://github.com/features/actions | Hosted service | GitHub ToS; usage limits per plan | Build logs stored by GitHub | Check GitHub terms | Needs verification at integration time |
| **pytest** | https://github.com/pytest-dev/pytest | MIT | Self-hosted | You store results | MIT attribution if redistributing | Verified |
| **gitleaks** | https://github.com/gitleaks/gitleaks | MIT | Self-hosted | You store results | MIT attribution if redistributing | Verified |
| **ruff** | https://github.com/astral-sh/ruff | MIT | Self-hosted | You store results | MIT attribution if redistributing | Verified |
| **mypy** | https://github.com/python/mypy | MIT | Self-hosted | You store results | MIT attribution if redistributing | Verified |

## 8. MCP servers (Model Context Protocol)

All official reference servers live in the **modelcontextprotocol/servers** monorepo
(https://github.com/modelcontextprotocol/servers), each under `src/<name>`. There is no
separate GitHub repo per server. The repo's LICENSE states the MCP project is undergoing a
**licensing transition from MIT to Apache-2.0**: new code and spec contributions are
Apache-2.0, documentation (non-spec) is CC-BY-4.0, and contributions from authors who have
not granted relicensing consent remain MIT. A single "MIT" label is therefore inaccurate;
the correct statement is **MIT → Apache-2.0 transition (dual state)**. npm metadata for the
early published versions declares MIT; the current declared license must be re-checked at
integration time.

Each MCP server is documented with its repository, pinned version, license, permissions,
operations, file/network risks and isolation. Execution runs inside the **sandbox**; calls
go through the **Tool Registry**; every call is subject to deterministic verification and a
permanent receipt.

### 8.1 MCP server table

| Server | Package | Official repo | Pinned version | License | Permissions requested | Operations | File/network risk | Isolation |
|---|---|---|---|---|---|---|---|---|
| **filesystem** | `@modelcontextprotocol/server-filesystem` | https://github.com/modelcontextprotocol/servers (src/filesystem) | 2.4.2 | MIT → Apache-2.0 transition (see note) | Read/write access to configured directories only | Read, write, create files/folders, delete, move/rename, search within allowed folders | Host filesystem access, restricted to allowed paths passed at startup | Sandbox; allowed paths only; see AGOS rules below |
| **fetch** | `mcp-server-fetch` (Python, via `uvx mcp-server-fetch`; no npm package) | https://github.com/modelcontextprotocol/servers (src/fetch) | Pin the published PyPI version at integration time | MIT → Apache-2.0 transition (see note) | Outbound HTTP(S) to public URLs | Web content fetching and conversion for LLM usage | Network access is inherent (fetches URLs); verify redirect/SSRF handling at integration time | Sandbox; network only where approved |
| **memory** | `@modelcontextprotocol/server-memory` | https://github.com/modelcontextprotocol/servers (src/memory) | 2.2.3 | MIT → Apache-2.0 transition (see note) | Read/write to the memory knowledge graph | Knowledge-graph-based persistent memory (entities/relations) | Writes to a memory file; verify default path and scope at integration time | Sandbox; memory file confined to sandbox |
| **sequential-thinking** | `@modelcontextprotocol/server-sequential-thinking` | https://github.com/modelcontextprotocol/servers (src/sequentialthinking) | 2.2.1 | MIT → Apache-2.0 transition (see note) | No external access; in-process reasoning | Structured sequential reasoning | None (in-process; no file/network I/O in early versions; verify latest deps) | Sandbox |

> **Removed: `search` server.** There is **no server named `search`** in the official
> modelcontextprotocol/servers repo. The `src/` directory contains exactly: `everything`,
> `fetch`, `filesystem`, `git`, `memory`, `sequentialthinking`, `time`. The former Brave
> Search reference server was archived to
> https://github.com/modelcontextprotocol/servers-archived (`src/brave-search`) and replaced
> by an official server at https://github.com/brave/brave-search-mcp-server. The `search`
> row has been removed because it could not be proven to be an official server in the
> referenced repo.

### 8.2 Filesystem server — permissions and AGOS binding rules

The filesystem server can perform: **read**, **write**, **create files and folders**,
**delete**, **move/rename**, and **search within folders**. AGOS enforces the following
binding rules:

1. **Access is confined to pre-configured folders only.** The server is launched with the
   allowed directory paths as arguments; nothing outside those paths is reachable.
2. **Least privilege per task.** Grant only the operations a task actually needs.
3. **Read-only by default** when read-only suffices; write is opt-in per task.
4. **Sensitive operations require approval by risk level.** Delete, move, rename and
   sensitive writes require owner approval according to the module's risk tier.
5. **Runs inside the sandbox.**
6. **Block access to secrets, system keys and production files.** These paths are never in
   the allowed set.
7. **No direct MCP call outside the Tool Registry.** All calls are routed through the Tool
   Registry; no direct client invocation.
8. **Every call is subject to deterministic verification and a permanent receipt.**

> **Sandbox is not sufficient on its own.** The presence of a sandbox is a necessary but
> not sufficient security control. The allowed-path confinement, least-privilege rules and
> approval gates above are required in addition to the sandbox.

### 8.3 MCP execution rules (non-negotiable)

1. Every MCP server runs inside the **sandbox** (no network by default; network only where
   the server's purpose requires it and is approved).
2. All calls are routed through the **Tool Registry**; no direct client invocation.
3. Every call is subject to **deterministic verification** (pre/post-tool gates).
4. Every call produces a **permanent receipt** in the Receipt Ledger; no success claim
   without one.
5. Pin the server version at integration time and record it in the module definition.

## Integration rules (all modules)

1. Registered in the tool registry with a tier and approval level.
2. Runs only inside the verification chain (pre/post-tool gates).
3. Has an isolated test and a permanent log entry.
4. No module touches credentials or bypasses authentication.
5. Browser automation is limited to public pages and the owner's own tasks.
6. Re-verify each tool's license / ToS / rate limits at integration time.

## Suggested first batch

1. **Playwright** browser worker (public pages).
2. **Tavily / Brave Search** research connector.
3. **LangChain** as an independent module.
4. **CrewAI** for role-based sub-agents.
5. **Ollama** for local model integration.
