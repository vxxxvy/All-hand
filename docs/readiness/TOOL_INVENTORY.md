# جرد الأدوات والمكونات مفتوحة المصدر — AGOS

- **المرجع:** `origin/main` @ `32c94377b722e849b065df12f5f3333a4dc51529` — 2026-12-16
- **سلم المستويات:** L0 مسجَّل في `manifests/`؛ L1 الترخيص مراجَع؛ L2 مُرآة مع SHA؛ L3 بناء قابل لإعادة الإنتاج؛ L4 القدرات الأصلية تعمل داخل الـ runtime؛ L5 adapter دائم مع عقود؛ L6 اختبار end-to-end `Orchestrator→Receipt`؛ L7 وكيل/نموذج حقيقي استخدمها وتم التحقق من النتيجة.
- **قاعدة:** لا مستوى بلا دليل. كل ما لم يُثبت بالكود أو بالتشغيل موسوم **UNVERIFIED**.

## النتيجة الرئيسية

`manifests/` على main تحتوي فقط `_template.yaml` و`README.md`: **صفر manifests لمشاريع OSS**. لذلك، بحسب `docs/ecosystem/OSS_INTEGRATION_POLICY.md`، **لا يوجد أي مكوّن OSS عند L0 رسميًا**، رغم أن كثيرًا منها مثبَّت بـ digest ويعمل فعليًا. `app/oss_manifest.py` يتحقق من البنية فقط، لا من صحة الأدلة. أما `docs/ecosystem/OPEN_SOURCE_TOOLS.md` فقائمة مقترحات (ملاحظات ترخيص "Verified") وليست دليل manifest.

لذا يُعطى لكل مكوّن أدناه مستويان: **رسمي** (حسب السياسة) و**فعلي** (ما يثبته الكود/الاختبارات)، والمستوى الفعلي غير معتمد حتى يُكتب الـ manifest.

## 1. صور الحاويات (runtime)

| المكوّن | المصدر / النسخة | digest | الترخيص | أين | العزل / الخرج | الاختبارات | رسمي | فعلي |
|---|---|---|---|---|---|---|---|---|
| Python 3.12-slim (أساس بناء فقط) | Docker Hub | `sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016` | PSF + Debian (UNVERIFIED review) | `Dockerfile`، `sandbox_worker` | sandbox: `network_mode: none`، socket Unix + HMAC، uid لكل run، حدود موارد | `test_sandbox.py`، `test_sandbox_limits.py`، `test_operational_toolsmith.py` (docker skipped محليًا) | <L0 | L4 (pin بـ digest؛ لا مرآة) |
| `mcr.microsoft.com/playwright/python:v1.49.1-noble` | MCR | `sha256:42e251ec3238672c931be6c3565ff279690ae072c3e22058128d0412494f6866` | Apache-2.0 (Playwright)؛ Chromium BSD (UNVERIFIED review) | `browser_worker/` (playwright 1.49.1، fastapi 0.115.6، uvicorn 0.34.0) | HMAC-signed، قراءة فقط، IP عام فقط (`browser_worker/safety.py`)، incognito | `test_browser_fallback.py`، `test_browser_sessions.py`، `tests/browser/` | <L0 | L4–L5 |
| `pgvector/pgvector` (الوسم `pg17`، base للبناء فقط) | Docker Hub | `sha256:5b07d56d9dff59b4dcfa6bb385f1870c9c4a2f30389bab4444e8d361e0739061` | PostgreSQL License | `deploy/pgvector/Dockerfile` (سطور FROM فقط) | — | `test_backup_restore_postgres.py`، `test_memory_hybrid_postgres.py` (CI) | <L0 | L4 |
| `alpine:3.22` (rclone/age) | Docker Hub | `sha256:49340b346798875b5592e5d420241f2f9cfba5f47e62ebb1446a1b34734e898f` | MIT/GPL مختلط (UNVERIFIED) | `deploy/offsite` | — | `test_offsite_backup.py` | <L0 | L4 |
| `hashicorp/vault` | Docker Hub | `sha256:4e33b126a59c0c333b76fb4e894722462659a6bec7c48c9ee8cea56fccfd2569` | BUSL-1.1 (**يحتاج مراجعة ترخيص**) | CI فقط | — | `test_admin_vault.py`، `test_operational_vault.py` | <L0 | L4 (CI) |
| PostgREST v12.2.3 | GitHub release | pinned sha في `ci.yml` | MIT | CI (`tests/pg_stack.py`) | — | `test_memory_hybrid_postgres.py` | <L0 | L4 (CI) |

## 2. مكتبات Python (`requirements.txt`)

كلها مثبتة بنسخة؛ **لا hashes** (`Dockerfile:6` يستخدم `pip install -r requirements.txt` دون `--require-hashes`)، ولا مرآة، ولا manifest → رسميًا <L0. التراخيص أدناه من معرفة عامة، **UNVERIFIED** حتى تُراجَع في manifest.

| الحزمة | النسخة | الترخيص (UNVERIFIED) | القدرة المكشوفة في AGOS | مستوى فعلي |
|---|---|---|---|---|
| fastapi | 0.165.0 | MIT | API التطبيق | L4 |
| uvicorn | 0.54.0 | BSD-3 | خادم ASGI | L4 |
| httpx | 0.28.1 | BSD-3 | `fetch_url`، مزودو البحث، MCP، WhatsApp | L5 (عبر `fetch_url` builtin) |
| pydantic | 2.14.4 | MIT | تحقق schema | L4 |
| pypdf / pdfplumber | 7.1.1 / 0.11.11 | BSD-3 / MIT | قراءة PDF | L5 |
| openpyxl | 3.1.5 | MIT | xlsx | L5 |
| python-docx | 1.2.0 | MIT | docx | L5 |
| python-pptx | 1.0.2 | MIT | pptx | L5 |
| fpdf2 + uharfbuzz | 2.8.5 / 0.57.0 | LGPL-3.0 / Apache-2.0 (**LGPL يحتاج مراجعة**) | توليد PDF عربي | L5 |
| trafilatura | 2.4.0 | Apache-2.0 | استخراج نص الصفحات | L5 |
| cryptography | 44.0.0 | Apache-2.0/BSD | HMAC/توقيع/vault | L4 |
| publicsuffixlist | 1.1.2.20261129 | MPL-2.0 | تحليل النطاقات | L4 |
| fastembed | 0.9.1 (نموذج `paraphrase-multilingual-MiniLM-L12-v2`) | Apache-2.0؛ النموذج Apache-2.0 (UNVERIFIED) | embeddings للذاكرة (384) | L5 (يتدهور بصمت إلى HashEmbedder — انظر F11) |
| مكتبات sandbox: numpy 2.1.3، pandas 2.2.3، matplotlib 3.9.3، openpyxl 3.1.5، python-docx 1.1.2 | — | BSD/PSF-like | `run_python` | L5 |

## 3. الأدوات المسجلة (builtins في `tools.TOOLS` / `BUILTIN_POLICY`)

كل builtin يمر عبر `tool_registry.execute` → `tool_contract` → admission (`tools.call_builtin` يرفض الاستدعاء خارج البوابة — probe مؤكَّد). الإيصال يكتبه `agents.py:329/354` فقط عند الاستدعاء من وكيل (انظر F2 في `ARCHITECTURE_AUDIT.md`).

| الأداة | المصدر الخارجي | العزل | الخرج | الإيصال | الاختبارات | المستوى (دليل) | الخطوة نحو L7 |
|---|---|---|---|---|---|---|---|
| `web_search` | DDG، Wikipedia، Google News، Tavily، Brave، SearXNG (`research/specialized.py`) | داخل التطبيق | مفتوح (httpx) | من الوكيل نعم؛ من `research_manager.call_data` **لا** (probe: 0 إيصالات) | `test_search_fallback.py`، `test_research_*.py` | L6 (end-to-end في `test_core.py` بـ FakeLLM) | إيصال لكل مسار + تشغيل بنموذج حقيقي مُتحقَّق |
| `fetch_url` | أي URL عام | داخل التطبيق، فحص IP عام | مفتوح (لا proxy على main؛ #540) | نعم (وكيل) | `test_core.py`، `test_browser_fallback.py` | L6 | proxy خرج + إيصال للقرار |
| `research_sources`، `world_bank` | واجهات عامة | داخل التطبيق | مفتوح | نعم (وكيل) | `test_research_engine.py` | L6 (UNVERIFIED لكل مصدر) | — |
| `calculate` | — | داخل التطبيق | لا | نعم | `test_core.py` | L6 | L7 بتشغيل حقيقي |
| `run_python`، `run_shell` | python:3.12-slim | `sandbox_worker` (`network_mode: none`) + `exec_guard` (`ALLOW_CODE_EXEC`، tokens، quotas، JSONL audit) | لا | نعم | `test_sandbox*.py`، `test_exec_guard*.py` | L6 | ربط JSONL audit بالإيصالات |
| `write_file`، `read_file` | — | مساحة عمل الـ run | لا | نعم | `test_core.py` | L6 | — |
| `read_with_session` / `browser.session_read` | browser_worker | Chromium incognito، قراءة فقط | IP عام فقط | **لا** عند التنفيذ عبر `admin._run_kind` (F3) | `test_browser_sessions.py` | L4–L5 | التنفيذ عبر `execute_approved` + إيصال |
| `browser_handoff` | browser_worker | كما أعلاه | كما أعلاه | نعم (وكيل) | `test_browser_fallback.py` | L5 | — |
| `request_email` | مزوّد البريد | effects ledger (`MailOutsideLedger`) | محدد | ledger + إيصال | `test_run_effects.py` | L6 | — |
| `account_register` | مواقع خارجية | — | مفتوح | **لا** عبر `_run_kind` (F3) | — (UNVERIFIED) | L4 | عقد + ledger + اختبار |
| `ask_owner` | — | — | — | نعم | `test_core.py` | L6 | — |
| WhatsApp send | WhatsApp API (`app/whatsapp.py:433`) | لا | httpx POST | **لا** (F3) | `test_whatsapp.py` | L4 | effects ledger + إيصال |
| `toolsmith` / أدوات `gen:` | كود يولّده الوكيل | sandbox أو `docker --network none` بصورة مثبتة | لا | نعم إذا استُدعيت من وكيل | `test_operational_toolsmith.py` | L5 (ترقية بموافقة + فحص sha) | تثبيت `spec_sha256` وتجميد لكل run (F5) |
| أدوات MCP | خوادم يضبطها المالك (لا شيء في الـ repo) | حسب الخادم | حسب الخادم | نعم إذا استُدعيت من وكيل | `test_mcp.py`، `tests/mcp_fixtures/` | L5 (fixtures فقط) | تثبيت hash التعريف (F5) + admission في `call_tool` (F6) |
| أدوات jellykit الحسابية | — | داخل التطبيق | لا | نعم | ضمن `test_core.py` وغيرها (UNVERIFIED لكل أداة) | L5 | — |

**ملاحظة L7:** لم أجد في الـ repo دليلًا محفوظًا (receipt أو run log مُصدَّر) على أن نموذجًا حقيقيًا استخدم أي أداة وتم التحقق من النتيجة. كل اختبارات end-to-end تستخدم `FakeLLM`. لذلك **لا أداة عند L7** (UNVERIFIED بخلاف ذلك).

## 4. الخطوات التالية (بالترتيب)

1. كتابة `manifests/<id>.yaml` لكل مكوّن في الجدولين 1 و2 (المصدر، النسخة، الترخيص، digest)، ثم `python -m app.oss_manifest check` في CI → **L0/L1**.
2. مراجعة الترخيص لـ `hashicorp/vault` (BUSL-1.1) و`fpdf2` (LGPL-3.0) تحديدًا.
3. مرآة للصور والحزم عبر `oss_mirror` مع SHA، و`pip --require-hashes` → **L2**؛ والبناء القابل لإعادة الإنتاج (#539/#545+ لسلسلة التوريد) → **L3**.
4. إصلاح F2/F3 كي يكتب كل مسار تنفيذ إيصالًا → شرط لـ **L5/L6** الحقيقيين.
5. لكل أداة: تشغيل بنموذج حقيقي في بيئة staging، وتصدير الـ receipts والحكم الحتمي كدليل محفوظ في `docs/readiness/evidence/` → **L7**.
