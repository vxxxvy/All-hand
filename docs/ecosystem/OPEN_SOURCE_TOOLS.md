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

> **General rule:** before integrating any tool or source, read its current license / ToS
> and rate limits at the linked official page. The details below are a starting point and
> must be re-verified at integration time.

---

## 1. Agent orchestration frameworks (open-source software)

| Tool | Official repo | License | API / terms | Result storage & reuse | Attribution |
|---|---|---|---|---|---|
| **LangChain** | https://github.com/langchain-ai/langchain | MIT | No hosted API; self-hosted. LangSmith (hosted) is separate and commercial | You own your data; no provider storage when self-hosted | MIT attribution if redistributing |
| **CrewAI** | https://github.com/crewAIInc/crewAI | MIT | Self-hosted; CrewAI Enterprise is commercial | Self-hosted, no provider storage | MIT attribution if redistributing |
| **AutoGen** | https://github.com/microsoft/autogen | MIT (with some components under other licenses) | Self-hosted; optional Azure OpenAI backend is commercial | Self-hosted; backend provider terms apply if used | MIT attribution if redistributing |
| **LangGraph** | https://github.com/langchain-ai/langgraph | MIT | Self-hosted | Self-hosted | MIT attribution if redistributing |

## 2. Browser automation & data collection (open-source software)

| Tool | Official repo | License | API / terms | Result storage & reuse | Attribution |
|---|---|---|---|---|---|
| **Playwright** | https://github.com/microsoft/playwright | Apache-2.0 | Self-hosted; no API quota. Respect target sites' robots.txt and ToS | You store results; must respect each target site's terms | Apache-2.0 attribution if redistributing |
| **Selenium** | https://github.com/SeleniumHQ/selenium | Apache-2.0 | Self-hosted | You store results; respect target sites' terms | Apache-2.0 attribution if redistributing |
| **BeautifulSoup** | https://www.crummy.com/software/BeautifulSoup/ | MIT | Self-hosted | You store results; respect target sites' terms | MIT attribution if redistributing |
| **lxml** | https://github.com/lxml/lxml | BSD-3-Clause | Self-hosted | You store results | BSD attribution if redistributing |
| **httpx** | https://github.com/encode/httpx | BSD-3-Clause | Self-hosted | You store results | BSD attribution if redistributing |
| **requests** | https://github.com/psf/requests | Apache-2.0 | Self-hosted | You store results | Apache-2.0 attribution if redistributing |

## 3. Search & information gathering (commercial / hosted services)

| Tool / API | Official page | License / ToS | API terms | Result storage & reuse | Attribution |
|---|---|---|---|---|---|
| **Tavily** | https://tavily.com | Commercial SaaS | Rate limits and usage tiers per plan; ToS at https://tavily.com/terms | Results may be cached by provider; check plan terms for reuse | Check provider requirements |
| **SerpAPI** | https://serpapi.com | Commercial SaaS | Rate limits per plan; ToS at https://serpapi.com/terms | Provider may retain results; check plan terms | Check provider requirements |
| **Brave Search API** | https://brave.com/search/api/ | Commercial SaaS | Rate limits per plan; ToS at https://brave.com/terms-of-service/ | Check plan terms for storage/reuse | Check provider requirements |
| **NewsAPI** | https://newsapi.org | Commercial SaaS (free tier limited) | Rate limits; ToS at https://newsapi.org/terms | Free tier restricts storage/redistribution; check terms | Check provider requirements |
| **GDELT** | https://www.gdeltproject.org | Open data (public) | Public API; no key required; see https://blog.gdeltproject.org | Open dataset; reuse permitted with attribution | Attribution requested |

## 4. Public data sources (open data / public APIs)

| Source | Official page | License / terms | API terms | Result storage & reuse | Attribution |
|---|---|---|---|---|---|
| **Wikipedia API** | https://www.mediawiki.org/wiki/API | CC BY-SA / GFDL for content | Public API; rate limits; see https://www.mediawiki.org/wiki/API:Etiquette | Reuse under CC BY-SA with attribution | Attribution required (CC BY-SA) |
| **OpenAlex** | https://openalex.org | CC0 (data) | Public API; rate limits; see https://docs.openalex.org | Open data; reuse permitted | CC0, no attribution required |
| **Crossref** | https://www.crossref.org | Public API | Rate limits; see https://www.crossref.org/documentation/retrieve-metadata/rest-api | Metadata reuse permitted | Check provider guidance |
| **Common Crawl** | https://commoncrawl.org | Open dataset | Public dataset; see https://commoncrawl.org/terms-of-use | Reuse permitted under terms | Check terms |

## 5. Memory & retrieval (open-source software)

| Tool | Official repo | License | API / terms | Result storage & reuse | Attribution |
|---|---|---|---|---|---|
| **pgvector** | https://github.com/pgvector/pgvector | PostgreSQL license | Self-hosted | You store results | PostgreSQL license if redistributing |
| **Chroma** | https://github.com/chroma-core/chroma | Apache-2.0 | Self-hosted | You store results | Apache-2.0 attribution if redistributing |
| **Qdrant** | https://github.com/qdrant/qdrant | Apache-2.0 | Self-hosted (cloud is commercial) | You store results | Apache-2.0 attribution if redistributing |
| **NetworkX** | https://github.com/networkx/networkx | BSD-3-Clause | Self-hosted | You store results | BSD attribution if redistributing |
| **sentence-transformers** | https://github.com/UKPLab/sentence-transformers | Apache-2.0 | Self-hosted; model licenses vary | You store results | Apache-2.0 attribution if redistributing |

## 6. AI model integration (open-source software + hosted providers)

| Tool | Official repo/page | License | API / terms | Result storage & reuse | Attribution |
|---|---|---|---|---|---|
| **OpenAI SDK** | https://github.com/openai/openai-python | Apache-2.0 (SDK) | Hosted API; ToS at https://openai.com/policies/terms-of-use | Provider may retain data per ToS; check data-usage policy | Check provider requirements |
| **HuggingFace transformers** | https://github.com/huggingface/transformers | Apache-2.0 | Self-hosted; model licenses vary per model card | You store results | Apache-2.0 attribution if redistributing |
| **Ollama** | https://github.com/ollama/ollama | MIT | Self-hosted, offline | You store results | MIT attribution if redistributing |
| **vLLM** | https://github.com/vllm-project/vllm | Apache-2.0 | Self-hosted | You store results | Apache-2.0 attribution if redistributing |

## 7. CI/CD & quality (open-source software)

| Tool | Official repo | License | API / terms | Result storage & reuse | Attribution |
|---|---|---|---|---|---|
| **GitHub Actions** | https://github.com/features/actions | Hosted service | GitHub ToS; usage limits per plan | Build logs stored by GitHub | Check GitHub terms |
| **pytest** | https://github.com/pytest-dev/pytest | MIT | Self-hosted | You store results | MIT attribution if redistributing |
| **gitleaks** | https://github.com/gitleaks/gitleaks | MIT | Self-hosted | You store results | MIT attribution if redistributing |
| **ruff** | https://github.com/astral-sh/ruff | MIT | Self-hosted | You store results | MIT attribution if redistributing |
| **mypy** | https://github.com/python/mypy | MIT | Self-hosted | You store results | MIT attribution if redistributing |

## 8. MCP servers (Model Context Protocol)

Each MCP server is documented with its repository, version, license, and the permissions
it requests. Execution runs inside the **sandbox**; calls go through the **Tool Registry**;
every call is subject to deterministic verification and a permanent receipt.

| Server | Official repo | Version | License | Permissions requested |
|---|---|---|---|---|
| **filesystem** | https://github.com/modelcontextprotocol/servers/tree/main/src/filesystem | main (track at integration) | MIT | Read/write access to configured directories only |
| **fetch** | https://github.com/modelcontextprotocol/servers/tree/main/src/fetch | main (track at integration) | MIT | Outbound HTTP(S) to public URLs |
| **search** | https://github.com/modelcontextprotocol/servers/tree/main/src/search | main (track at integration) | MIT | Web search via configured provider |
| **memory** | https://github.com/modelcontextprotocol/servers/tree/main/src/memory | main (track at integration) | MIT | Read/write to the memory knowledge graph |
| **sequential-thinking** | https://github.com/modelcontextprotocol/servers/tree/main/src/sequentialthinking | main (track at integration) | MIT | No external access; in-process reasoning |

**MCP execution rules (non-negotiable):**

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
