# AGOS — Open-Source Tools & Integrations (Proposal)

Each integration is added as an **independent module** with: definition + isolated test +
permanent log + acceptance receipt, per the repo's tooling principles. All are legitimate,
open-source, and respect each project's license and terms of service.

## 1. Agent orchestration frameworks

| Tool | Purpose | Integration model | License |
|---|---|---|---|
| **LangChain** | LLM chains, tools, memory, retrievers | Independent module via MCP | MIT |
| **CrewAI** | Role-based multi-agent crews | Independent module | MIT |
| **AutoGen** | Multi-agent conversation & tool use | Independent module | MIT |
| **LangGraph** | Stateful agent graphs | Optional, alongside LangChain | MIT |

## 2. Browser automation & data collection (public pages only)

| Tool | Purpose | Notes |
|---|---|---|
| **Playwright** | Headless browser automation | Rate limits, robots.txt, no credentials |
| **Selenium** | Legacy browser automation | Optional fallback |
| **BeautifulSoup / lxml** | HTML parsing | For public page collection |
| **httpx / requests** | HTTP client | Respect ToS and rate limits |

## 3. Search & information gathering (legitimate sources)

| Tool / API | Purpose | Notes |
|---|---|---|
| **Tavily** | Web search API | Licensed, respects ToS |
| **SerpAPI / Brave Search** | Search results API | Licensed |
| **NewsAPI / GDELT** | News & open data | Public, licensed |
| **Wikipedia API** | Encyclopedia data | Public API |
| **OpenAlex / Crossref** | Scholarly & open data | Public API |
| **Common Crawl** | Web corpus | Open dataset |

## 4. Memory & retrieval

| Tool | Purpose | Notes |
|---|---|---|
| **pgvector** | Vector storage | Already in repo |
| **Chroma / Qdrant** | Vector DB (optional) | Alternative stores |
| **NetworkX** | Graph memory | For hybrid memory router |
| **sentence-transformers** | Embeddings | Local, no external calls |

## 5. AI model integration

| Tool | Purpose | Notes |
|---|---|---|
| **OpenAI SDK** | LLM provider | BYOK / platform-key model |
| **HuggingFace (transformers)** | Local models & fine-tuning | Self-hosted |
| **Ollama** | Local LLM runtime | Self-hosted, offline |
| **vLLM** | High-throughput inference | Optional |

## 6. CI/CD & quality

| Tool | Purpose | Notes |
|---|---|---|
| **GitHub Actions** | CI pipeline | Already in repo |
| **pytest** | Unit tests | Already in repo |
| **gitleaks** | Secret scanning | Already in repo |
| **ruff / mypy** | Lint & type check | Add to CI |

## 7. MCP servers (Model Context Protocol)

| Server | Purpose |
|---|---|
| **filesystem** | Sandboxed file access |
| **fetch** | Public URL fetching |
| **search** | Web search |
| **memory** | Persistent memory |
| **sequential-thinking** | Structured reasoning |

## Integration rules (all modules)

1. Registered in the tool registry with a tier and approval level.
2. Runs only inside the verification chain (pre/post-tool gates).
3. Has an isolated test and a permanent log entry.
4. No module touches credentials or bypasses authentication.
5. Browser automation is limited to public pages and the owner's own tasks.

## Suggested first batch

1. **Playwright** browser worker (public pages).
2. **Tavily / Brave Search** research connector.
3. **LangChain** as an independent module.
4. **CrewAI** for role-based sub-agents.
5. **Ollama** for local model integration.
