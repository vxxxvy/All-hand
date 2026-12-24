# خريطة الملفات

- **الحالة:** وصف للكود الموجود، مولَّد من الكود نفسه: عدد الأسطر والسطر الأول من docstring كل وحدة.
  مرجع الجرد فرع PR-B (`feat/rollback-anchor` عند `364adf05`)، وهو يحوي `main` (`69c7a824`) ثم #504 ثم #508.
  الملفات غير الموجودة على `main` معلَّمة.
- **التاريخ:** 2026-12-04. يحل محل نسخة 2026-11-25 (#399) التي كانت تصف 12 وحدة فقط من 46.
- **ما لا تقوله هذه الخريطة:** أن الوحدة مختبرة حيًا أو منشورة. الحالة الحالية لكل مكون في `docs/AUDIT_REPORT.md`.
- **التوليد:** سكربت قصير يقرأ `ast.get_docstring` لكل ملف في `app/*.py`؛ أعد تشغيله عند كل تغيير في الوحدات.

## الوحدات (`app/`)

| المسار | الأسطر | المسؤولية (السطر الأول من docstring، كما في الكود) |
|---|---|---|
| `app/__init__.py` | 1 | All-hand: an orchestrator agent that plans, runs many specialist agents and verifies their work. |
| `app/accounts.py` | 1117 | AGOS Operations (عمليات AGOS): the registry of the sites and accounts AGOS works with for the owner. |
| `app/admin.py` | 469 | Owner (instance admin) API: secrets vault, Google account (OAuth 2.0 + PKCE) and AGOS Mail (Gmail API). |
| `app/agents.py` | 268 | Specialist agents. A role is data (prompt + tools); every subtask spawns a fresh agent instance. |
| `app/anchor.py` ⟵ في الفروع المكدسة فقط (#504/#508) | 425 | AGOS rollback/replay protection: an external monotonic anchor (PR-B, docs/architecture/ADR-0002-ROLLBACK-ANCHOR.md). |
| `app/approvals.py` | 308 | AGOS Requests (طلبات AGOS): actions with outside effects wait here for the owner's explicit approval. |
| `app/assumptions.py` | 201 | Assumptions a study depends on (the budget first), which results depend on them, and what a change affects. |
| `app/auth.py` | 298 | Owner sign-in: the owner's Telegram ID, then a one-time code that AGOS sends through the owner's bot. |
| `app/browser_sessions.py` | 1160 | Authorized browser sessions (جلسات المتصفح المصرّح بها), app side. Design: docs/research/BROWSER_SESSIONS.md. |
| `app/effects.py` | 642 | The external side-effect ledger: a run chain never does the same external action twice. |
| `app/exec_guard.py` | 590 | Exec guard: who may run code in the sandbox, how much, and when the host is too busy for more. |
| `app/export.py` | 138 | Turn a run into a standalone report file the user can keep (Markdown), built only from what the |
| `app/final_review.py` | 209 | Final review of a report longer than one reviewer request can hold. |
| `app/finmodel.py` | 374 | Deterministic financial model: agents state assumptions, the code does the arithmetic. |
| `app/formats.py` | 406 | The run's report as a real office file: Word (.docx), Excel (.xlsx), PowerPoint (.pptx), PDF or CSV. |
| `app/gates.py` | 186 | Deterministic gates around every tool call (docs/architecture/VERIFICATION_CHAIN.md, section 2). |
| `app/intake.py` | 119 | Intake brief: what the request says, what it leaves out, and whether the team can start without guessing. |
| `app/key_authority.py` ⟵ في الفروع المكدسة فقط (#504/#508) | 800 | AGOS key authority: who holds the keys that protect secrets at rest and the keys that sign operations/receipts. |
| `app/key_migration.py` ⟵ في الفروع المكدسة فقط (#504/#508) | 357 | Move an instance from the legacy KEK root (AGOS_BYOK_KEK) to the external key authority (app/key_authority.py). |
| `app/llm.py` | 557 | Model access: any OpenAI-compatible chat endpoint. |
| `app/mail_otp.py` | 336 | Verification codes from mail (رموز التحقق من البريد), bound to one active verification request. |
| `app/main.py` | 798 | HTTP API + static UI. |
| `app/mcp_client.py` | 660 | MCP (Model Context Protocol) client: owner-configured MCP servers whose tools join the AGOS tool registry. |
| `app/memory.py` | 738 | Long-term memory for the orchestrator. |
| `app/memory_hybrid.py` | 749 | Hybrid memory: a vector index and a knowledge graph over the orchestrator's memory items (public.memories). |
| `app/monitor.py` | 177 | Production monitor (P6): checks each component every MONITOR_INTERVAL_S and alerts the owner on changes. |
| `app/operations.py` | 917 | Durable operations journal (سجل العمليات الدائم): the one store for owner-facing operations that are not a run's |
| `app/orchestrator.py` | 1812 | The orchestrator: plan -> dispatch specialist agents in parallel -> verify -> retry -> synthesize. |
| `app/providers.py` | 242 | Free-first model router: every free provider the owner configured, tried in order, with failover. |
| `app/quality.py` | 358 | Checks a result's figures against the world they describe, and classifies what a previous result may pass on. |
| `app/receipts.py` | 158 | Receipt Ledger: tamper-evident proof of what really happened in a run (docs/architecture/VERIFICATION_CHAIN.md). |
| `app/report.py` | 194 | Final Report Builder: the final report is assembled from saved, already-reviewed results, section by section. |
| `app/resumer.py` | 173 | Auto-resume: a run paused because its model quota ran out continues by itself when the quota comes back. |
| `app/sandbox.py` | 113 | Client of the AGOS execution sandbox (sandbox_worker/): a separate container with no network and no secrets. |
| `app/sensitive.py` | 150 | Sensitive-content detector (كاشف المعلومات الحساسة). Pure code, no model call: a message that carries a password, |
| `app/store.py` | 165 | Run persistence: in-memory for live runs, Supabase (PostgREST) for history when configured. |
| `app/telegram.py` | 1783 | Telegram: the owner's two-way channel to AGOS (a bot the owner creates with BotFather and owns). |
| `app/tg_state.py` | 1324 | Persistent Telegram state: what the owner's chat is waiting for, outside the life of any process or agent. |
| `app/tool_admin.py` | 141 | Owner API for the tool registry and MCP servers (Settings → حساب AGOS → الأدوات والصلاحيات). |
| `app/tool_contract.py` | 616 | The contract of every tool (rule 5: a permanent tool registry), enforced on every call by `tool_registry.call`. |
| `app/tool_registry.py` | 528 | AGOS tool registry: every tool an agent can call, its permission tier, and the one gate all calls go through. |
| `app/tools.py` | 1130 | Real tools the agents can call. Each returns plain text (truncated) and never raises. |
| `app/toolsmith.py` | 414 | Generated tools (الأدوات المولّدة): an agent writes a small Python tool, AGOS tests it in isolation, the owner |
| `app/vault.py` | 748 | AGOS secrets vault: write-only secrets for the instance's integrations (Google OAuth, WhatsApp Cloud API, search keys). |
| `app/verification_chain.py` | 494 | Hierarchical verification: Worker -> Supervisor -> Chief Auditor -> Inspector General. |
| `app/whatsapp.py` | 568 | AGOS WhatsApp: the official WhatsApp Cloud API (Meta Graph API) for the owner's own business number. |

## خارج `app/`

| المسار | المسؤولية |
|---|---|
| `migrations/001–007` (+ `.down.sql`) | مخطط Postgres: runs والذاكرة، Telegram، الذاكرة الهجينة (pgvector)، سجل الآثار `run_effects` (006)، بصمة جرد المفاتيح (007، في #504) |
| `web/v4/` | الواجهة المبنية من `ui/` (الواجهة الكلاسيكية أُزيلت في 2026-12-24، ومحفوظة في الوسم `archive/classic-ui-2026-12-24`) |
| `ui/` ← `web/v4/` | الواجهة v4 (React + Vite)؛ `npm run build` يكتب الحزمة في `web/v4` |
| `browser_worker/` | عامل المتصفح المعزول (جلسات المالك، التسليم اليدوي لتسجيل الدخول) |
| `sandbox_worker/` | عامل التنفيذ المعزول (run_python/run_shell، الأدوات المولدة) |
| `deploy/` | ملفات النشر وفحوص الإنتاج (`p1_1_verify.sh`، `OFFSITE.md`) |
| `tests/` | 87 ملف اختبار (1009 دالة اختبار على فرع PR-B)، منها تكامل حقيقي مع Postgres وPostgREST وVault |
| `docs/architecture/` | المعمارية وقرارات ADR-0001 (سلطة المفاتيح) وADR-0002 (مرساة الرجوع) |
| `docs/ops/` | تشغيل: تدوير المفاتيح، مرساة الرجوع، الوصول للخادم، سجل النشر |
