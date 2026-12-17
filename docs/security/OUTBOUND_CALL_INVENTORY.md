# OUTBOUND_CALL_INVENTORY — كل اتصال خارجي وكل أثر جانبي في app/

المصدر الآلي: `docs/security/outbound_inventory.json`، ويتحقق منه `tests/test_outbound_inventory.py` على كل CI:

- كل دالة في `app/` تحمل أداة شبكة أو عملية (httpx، imaplib، smtplib، poplib، socket، subprocess، asyncio subprocess) أو تستدعي مصنع عميل محليًا مدرجة هنا بالضبط؛ أي موضع جديد غير مدرج يُفشل الاختبار، وأي موضع مدرج حُذف يُفشله أيضًا. لا استثناءات بالمسار.
- الصنف `gated`: يثبت الاختبار وجود فحص البوابة (`tool_contract.GATEWAY.get()` / `RUN.get()` أو حارس معروف يحمله) في الدالة نفسها، أو في المصنع الذي تستدعيه، أو في كل من يستدعيها (عبر `reach`). واختبارات سلوكية تثبت أن كل نقطة اختناق ترفض خارج أداتها قبل أي اتصال.
- الأصناف الأخرى ليست آثار أدوات، ولكل صنف قائمة وحدات ثابتة داخل الاختبار نفسه، فتوسيعها تغيير مراجَع.
- `GATEWAY`/`ENTRY` لا تُفتح إلا في `app/tool_registry.py`، و`RUN` إلا في `app/tool_contract.py` (فحص ثابت، مراجعة L1).

## المسار الموحد للآثار المملوكة للمالك

نقطة النهاية الموثقة ← `app/admin.py run_owner_effect` ← `tool_registry.run_owner_action` (يتحقق أن المستدعي admin.py، وأن الأداة في OWNER_ACTION_TOOLS، ويعيد قراءة مستوى المالك؛ forbidden يعني لا شيء) ← `tool_contract.run` (المخطط، سياسة الأمان POLICIES، حد الاستدعاءات، سطر الاستخدام بالبصمات فقط، المهلة) ← الأداة المدمجة (تتحقق من GATEWAY بنفسها) ← نقطة الاختناق (تتحقق من GATEWAY مرة أخرى قبل أي اتصال) ← إيصال `agos-owner-effect-v1` يتحقق منه run_owner_effect ← سطر تدقيق.

| أداة جديدة (#579) | ما كان يتجاوز البوابة | نقطة الاختناق |
|---|---|---|
| `google_account_admin` | تبادل رمز OAuth وuserinfo في `google_callback`، وإلغاء التفويض في `google_disconnect` (B2، H2) | `admin._http` |
| `owner_mailbox_read` | `mail_inbox`، وقراءة المصالحة في `reconcile_request`، وقراءة رموز OTP في `mail_otp.check` عبر Gmail وIMAP (B1) | `admin._http`، `mail_otp._imap_connect` |
| `credential_probe_read` | `accounts.check` ← `_probe` (H2) | `accounts._probe` |
| `mcp_server_admin` | `refresh` (initialize + tools/list) وتشغيل stdio في العزل عند الإضافة والتحديث (H1) | `mcp_client._run_ops` / `_http_ops` / `_stdio_ops` |
| `owner_browser_login` | `start_login` من نقاط المالك (فتح صفحة طرف ثالث في العامل) | `browser_sessions.start_login` |

تجديد رمز الوصول (`access_token`) لم يعد مسارًا مستقلًا: لا يعمل إلا داخل أداة Google المقبولة التي تحتاجه، لأن `_http` يرفض خارجها. و`telegram.call` يتحقق من قبوله بنفسه (M1). واستدعاءات MCP للأدوات تُقبل فقط حين يكون `RUN` هو `mcp:<الخادم>.<الأداة>` نفسها، وقائمة الأدوات فقط داخل `mcp_server_admin`.

## الجدول

| الموضع | الصنف | الوجهة | السبب |
|---|---|---|---|
| `app/accounts.py::_probe` | gated | the fixed official endpoint in accounts.VERIFIERS | Refuses unless GATEWAY == credential_probe_read (contract POLICY: an official check exists for the stored secret). |
| `app/admin.py::_http` | gated | Google OAuth / Gmail API (oauth2.googleapis.com, gmail.googleapis.com, accounts.google.com) | The one Google client factory: refuses unless GATEWAY is one of admin.GOOGLE_GATEWAY_TOOLS (owner mail tools, google_account_admin, owner_mailbox_read). |
| `app/admin.py::_inbox` | gated | Google OAuth / Gmail API | Uses admin._http (guarded factory): inbox metadata read for owner_mailbox_read (method inbox). |
| `app/admin.py::access_token` | gated | Google OAuth / Gmail API | Uses admin._http (guarded factory): access-token refresh; runs only inside the Google builtin that needs it. |
| `app/admin.py::gmail_find_sent` | gated | Google OAuth / Gmail API | Uses admin._http (guarded factory): sent-message lookup inside approved_mail_send / owner_mail_self_test / monitor_alert_mail / owner_mailbox_read. |
| `app/admin.py::gmail_labels` | gated | Google OAuth / Gmail API | Uses admin._http (guarded factory): label read of one message (currently no caller); refuses outside a Google builtin. |
| `app/admin.py::gmail_mailbox` | gated | Google OAuth / Gmail API | Uses admin._http (guarded factory): mailbox identity read inside the same builtins. |
| `app/admin.py::gmail_metadata` | gated | Google OAuth / Gmail API | Uses admin._http (guarded factory): message metadata read inside the same builtins. |
| `app/admin.py::gmail_send` | gated | Google OAuth / Gmail API | Uses admin._http (guarded factory): the send itself: inside a ledger slot (effects) of approved_mail_send / owner_mail_self_test / monitor_alert_mail. |
| `app/admin.py::google_account_effect` | gated | Google OAuth / Gmail API | Uses admin._http (guarded factory): code exchange + userinfo (connect) and revoke (disconnect) of google_account_admin. |
| `app/anchor.py::VaultKV._send` | infra_backend | Vault KV v2 (receipt anchor) | AGOS's own persistence / key authority: the substrate the gateway writes its usage lines, ledger rows and receipts to. Routing it through the registry would be circular. Owner-configured URL only; no third-party effect. Needs reviewer sign-off (DECISIONS_REQUIRED). |
| `app/anchor.py::VaultKV.cas` | infra_backend | Vault KV v2 (receipt anchor) | AGOS's own persistence / key authority: the substrate the gateway writes its usage lines, ledger rows and receipts to. Routing it through the registry would be circular. Owner-configured URL only; no third-party effect. Needs reviewer sign-off (DECISIONS_REQUIRED). |
| `app/anchor.py::VaultKV.read` | infra_backend | Vault KV v2 (receipt anchor) | AGOS's own persistence / key authority: the substrate the gateway writes its usage lines, ledger rows and receipts to. Routing it through the registry would be circular. Owner-configured URL only; no third-party effect. Needs reviewer sign-off (DECISIONS_REQUIRED). |
| `app/browser_sessions.py::_worker` | internal_worker | BROWSER_WORKER_URL (AGOS browser worker, signed requests) | Transport to AGOS's own worker. The only call that makes it open a third-party page (/login/start) is in start_login, which asserts GATEWAY in LOGIN_OPEN_TOOLS (test_only_start_login_opens_a_page); the others act on an already opened context (frame, input via owner_browser_input/fill, save, cancel, revoke, sweep). |
| `app/effects.py::PostgrestLedger._req` | infra_backend | Supabase PostgREST (effects ledger) | AGOS's own persistence / key authority: the substrate the gateway writes its usage lines, ledger rows and receipts to. Routing it through the registry would be circular. Owner-configured URL only; no third-party effect. Needs reviewer sign-off (DECISIONS_REQUIRED). |
| `app/effects.py::PostgrestLedger.begin` | infra_backend | Supabase PostgREST (effects ledger) | AGOS's own persistence / key authority: the substrate the gateway writes its usage lines, ledger rows and receipts to. Routing it through the registry would be circular. Owner-configured URL only; no third-party effect. Needs reviewer sign-off (DECISIONS_REQUIRED). |
| `app/effects.py::PostgrestLedger.probe` | infra_backend | Supabase PostgREST (effects ledger) | AGOS's own persistence / key authority: the substrate the gateway writes its usage lines, ledger rows and receipts to. Routing it through the registry would be circular. Owner-configured URL only; no third-party effect. Needs reviewer sign-off (DECISIONS_REQUIRED). |
| `app/key_authority.py::_Transit.post` | infra_backend | Vault Transit (signing key authority) | AGOS's own persistence / key authority: the substrate the gateway writes its usage lines, ledger rows and receipts to. Routing it through the registry would be circular. Owner-configured URL only; no third-party effect. Needs reviewer sign-off (DECISIONS_REQUIRED). |
| `app/llm.py::LLM.__init__` | model_egress | the configured model provider (OpenRouter / OpenAI-compatible base URL) | Model inference egress (review M2): classified, not a tool effect. The prompt is the run's own context; the registry governs what tools the model may call, not the inference call itself. Owner decision recorded in DECISIONS_REQUIRED. |
| `app/mail_otp.py::_gmail_find` | gated | Gmail API | OTP candidate read; uses admin._http (guarded) and runs inside owner_mailbox_read (method otp_find) via find_candidates. |
| `app/mail_otp.py::_imap_connect` | gated | IMAP_HOST:993 (implicit TLS) | Refuses unless GATEWAY == owner_mailbox_read, before any connection. |
| `app/mcp_client.py::_HttpSession.__aenter__` | gated | the owner-configured MCP server URL (pinned resolved address) | Constructed only in _http_ops, which asserts _admitted (RUN = mcp:<server>.<tool> for tools/call, or GATEWAY = mcp_server_admin for tools/list). |
| `app/mcp_client.py::_resolve_checked` | dns_validation | system resolver | DNS resolution of an owner-supplied MCP URL to refuse blocked addresses (add_server pre-check and the pinned connection); no request to the server. |
| `app/memory.py::MemoryStore.add` | infra_backend | Supabase PostgREST (memory) | AGOS's own persistence / key authority: the substrate the gateway writes its usage lines, ledger rows and receipts to. Routing it through the registry would be circular. Owner-configured URL only; no third-party effect. Needs reviewer sign-off (DECISIONS_REQUIRED). |
| `app/memory.py::MemoryStore.by_run` | infra_backend | Supabase PostgREST (memory) | AGOS's own persistence / key authority: the substrate the gateway writes its usage lines, ledger rows and receipts to. Routing it through the registry would be circular. Owner-configured URL only; no third-party effect. Needs reviewer sign-off (DECISIONS_REQUIRED). |
| `app/memory.py::MemoryStore.clear` | infra_backend | Supabase PostgREST (memory) | AGOS's own persistence / key authority: the substrate the gateway writes its usage lines, ledger rows and receipts to. Routing it through the registry would be circular. Owner-configured URL only; no third-party effect. Needs reviewer sign-off (DECISIONS_REQUIRED). |
| `app/memory.py::MemoryStore.delete` | infra_backend | Supabase PostgREST (memory) | AGOS's own persistence / key authority: the substrate the gateway writes its usage lines, ledger rows and receipts to. Routing it through the registry would be circular. Owner-configured URL only; no third-party effect. Needs reviewer sign-off (DECISIONS_REQUIRED). |
| `app/memory.py::MemoryStore.list_hashed` | infra_backend | Supabase PostgREST (memory) | AGOS's own persistence / key authority: the substrate the gateway writes its usage lines, ledger rows and receipts to. Routing it through the registry would be circular. Owner-configured URL only; no third-party effect. Needs reviewer sign-off (DECISIONS_REQUIRED). |
| `app/memory.py::MemoryStore.update` | infra_backend | Supabase PostgREST (memory) | AGOS's own persistence / key authority: the substrate the gateway writes its usage lines, ledger rows and receipts to. Routing it through the registry would be circular. Owner-configured URL only; no third-party effect. Needs reviewer sign-off (DECISIONS_REQUIRED). |
| `app/memory_hybrid.py::PostgrestBackend._req` | infra_backend | Supabase PostgREST (hybrid memory) | AGOS's own persistence / key authority: the substrate the gateway writes its usage lines, ledger rows and receipts to. Routing it through the registry would be circular. Owner-configured URL only; no third-party effect. Needs reviewer sign-off (DECISIONS_REQUIRED). |
| `app/memory_hybrid.py::PostgrestBackend.probe` | infra_backend | Supabase PostgREST (hybrid memory) | AGOS's own persistence / key authority: the substrate the gateway writes its usage lines, ledger rows and receipts to. Routing it through the registry would be circular. Owner-configured URL only; no third-party effect. Needs reviewer sign-off (DECISIONS_REQUIRED). |
| `app/memory_hybrid.py::backfill` | infra_backend | Supabase PostgREST (hybrid memory) | AGOS's own persistence / key authority: the substrate the gateway writes its usage lines, ledger rows and receipts to. Routing it through the registry would be circular. Owner-configured URL only; no third-party effect. Needs reviewer sign-off (DECISIONS_REQUIRED). |
| `app/monitor.py::_browser` | internal_worker | BROWSER_WORKER_URL /health | Health probe of AGOS's own worker; no third party. |
| `app/oss_mirror.py::_git` | offline_cli | git remote of the mirrored project | Operator CLI (python -m app.oss_mirror); not imported by the server (test_offline_cli_is_not_imported_by_the_server). |
| `app/oss_mirror.py::check_destination` | offline_cli | DNS of the mirrored project's host | Same operator CLI: destination check before a clone. |
| `app/providers.py::free_openrouter_models` | model_egress | openrouter.ai/api/v1/models (catalog read) | Model catalog read for routing (no credential sent beyond the provider's own); same classification as LLM egress. |
| `app/research/browser.py::BrowserClient.render` | gated | the browser worker rendering a public URL | BrowserClient is built only in tools.fetch_raw (gated by _net_gate) and browser_sessions._render_with_session (reached only from browser_sessions.use, which asserts GATEWAY in SESSION_USE_TOOLS). |
| `app/research/documents.py::_run_worker` | local_process | local python -I parser worker | Document parsing in an isolated local interpreter (PATH only); no network. |
| `app/research/specialized.py::arxiv` | gated | export.arxiv.org | Research provider: _net_gate asserts GATEWAY in tools.NET_TOOLS. |
| `app/research/specialized.py::crossref` | gated | api.crossref.org | Research provider: _net_gate asserts GATEWAY in tools.NET_TOOLS. |
| `app/research/specialized.py::github_repos` | gated | api.github.com (search) | Research provider: _net_gate asserts GATEWAY in tools.NET_TOOLS. |
| `app/research/specialized.py::open_access` | gated | api.unpaywall.org | Research provider: _net_gate asserts GATEWAY in tools.NET_TOOLS. |
| `app/research/specialized.py::openalex` | gated | api.openalex.org | Research provider: _net_gate asserts GATEWAY in tools.NET_TOOLS. |
| `app/research/specialized.py::searxng` | gated | SEARXNG_URL (owner-configured) | Research provider: _net_gate asserts GATEWAY in tools.NET_TOOLS. |
| `app/sandbox.py::call` | internal_worker | SANDBOX_URL (AGOS sandbox worker, no network inside) | Transport to the isolated sandbox used by run_python / run_shell / toolsmith / MCP stdio, each of which is reached only inside its admitted builtin or _admitted (MCP). |
| `app/sandbox.py::mock_sandbox.handler` | local_process | local subprocess (test double of the sandbox) | The in-process mock transport for tests and local development; runs a local command, no network. |
| `app/sandbox.py::status` | internal_worker | SANDBOX_URL /health | Health probe of AGOS's own sandbox worker. |
| `app/store.py::claim_continuation` | infra_backend | Supabase PostgREST (AGOS run store) | AGOS's own persistence / key authority: the substrate the gateway writes its usage lines, ledger rows and receipts to. Routing it through the registry would be circular. Owner-configured URL only; no third-party effect. Needs reviewer sign-off (DECISIONS_REQUIRED). |
| `app/store.py::list_for_owner` | infra_backend | Supabase PostgREST (AGOS run store) | AGOS's own persistence / key authority: the substrate the gateway writes its usage lines, ledger rows and receipts to. Routing it through the registry would be circular. Owner-configured URL only; no third-party effect. Needs reviewer sign-off (DECISIONS_REQUIRED). |
| `app/store.py::list_paused` | infra_backend | Supabase PostgREST (AGOS run store) | AGOS's own persistence / key authority: the substrate the gateway writes its usage lines, ledger rows and receipts to. Routing it through the registry would be circular. Owner-configured URL only; no third-party effect. Needs reviewer sign-off (DECISIONS_REQUIRED). |
| `app/store.py::load` | infra_backend | Supabase PostgREST (AGOS run store) | AGOS's own persistence / key authority: the substrate the gateway writes its usage lines, ledger rows and receipts to. Routing it through the registry would be circular. Owner-configured URL only; no third-party effect. Needs reviewer sign-off (DECISIONS_REQUIRED). |
| `app/store.py::load_checked` | infra_backend | Supabase PostgREST (AGOS run store) | AGOS's own persistence / key authority: the substrate the gateway writes its usage lines, ledger rows and receipts to. Routing it through the registry would be circular. Owner-configured URL only; no third-party effect. Needs reviewer sign-off (DECISIONS_REQUIRED). |
| `app/store.py::ping` | infra_backend | Supabase PostgREST (AGOS run store) | AGOS's own persistence / key authority: the substrate the gateway writes its usage lines, ledger rows and receipts to. Routing it through the registry would be circular. Owner-configured URL only; no third-party effect. Needs reviewer sign-off (DECISIONS_REQUIRED). |
| `app/store.py::save` | infra_backend | Supabase PostgREST (AGOS run store) | AGOS's own persistence / key authority: the substrate the gateway writes its usage lines, ledger rows and receipts to. Routing it through the registry would be circular. Owner-configured URL only; no third-party effect. Needs reviewer sign-off (DECISIONS_REQUIRED). |
| `app/telegram.py::call` | gated | api.telegram.org (Bot API) | Asserts GATEWAY in (telegram_owner_send, telegram_owner_chat, telegram_bot_admin) itself, independently of its callers (review M1). |
| `app/tg_state.py::PostgRESTBackend._req` | infra_backend | Supabase PostgREST (Telegram durable state) | AGOS's own persistence / key authority: the substrate the gateway writes its usage lines, ledger rows and receipts to. Routing it through the registry would be circular. Owner-configured URL only; no third-party effect. Needs reviewer sign-off (DECISIONS_REQUIRED). |
| `app/tg_state.py::PostgRESTBackend.scan.fingerprint` | infra_backend | Supabase PostgREST (Telegram durable state) | AGOS's own persistence / key authority: the substrate the gateway writes its usage lines, ledger rows and receipts to. Routing it through the registry would be circular. Owner-configured URL only; no third-party effect. Needs reviewer sign-off (DECISIONS_REQUIRED). |
| `app/tools.py::_brave` | gated | Brave Search API | Agent-facing read egress: _net_gate asserts GATEWAY in tools.NET_TOOLS (web_search, fetch_url, research_sources, world_bank). |
| `app/tools.py::_ddg` | gated | DuckDuckGo instant answers | Agent-facing read egress: _net_gate asserts GATEWAY in tools.NET_TOOLS (web_search, fetch_url, research_sources, world_bank). |
| `app/tools.py::_ddg_html` | gated | DuckDuckGo HTML | Agent-facing read egress: _net_gate asserts GATEWAY in tools.NET_TOOLS (web_search, fetch_url, research_sources, world_bank). |
| `app/tools.py::_gnews` | gated | Google News RSS | Agent-facing read egress: _net_gate asserts GATEWAY in tools.NET_TOOLS (web_search, fetch_url, research_sources, world_bank). |
| `app/tools.py::_gnews_decode` | gated | news.google.com | Uses the client passed by _gnews (gated); reached only from _gnews. |
| `app/tools.py::_resolve_public` | dns_validation | system resolver | DNS resolution used to refuse non-public targets and pin the address (fetch_url, browser render, hand-off URL check); no request to the target. |
| `app/tools.py::_run_local` | local_process | local subprocess (run_python fallback) | Local, resource-limited process inside run_python (builtin, gated by call_builtin); no network contact of its own. |
| `app/tools.py::_tavily` | gated | Tavily API | Agent-facing read egress: _net_gate asserts GATEWAY in tools.NET_TOOLS (web_search, fetch_url, research_sources, world_bank). |
| `app/tools.py::_wikipedia` | gated | Wikipedia API | Agent-facing read egress: _net_gate asserts GATEWAY in tools.NET_TOOLS (web_search, fetch_url, research_sources, world_bank). |
| `app/tools.py::fetch_raw_httpx` | gated | the requested public URL (fetch_url) | Agent-facing read egress: _net_gate asserts GATEWAY in tools.NET_TOOLS (web_search, fetch_url, research_sources, world_bank). |
| `app/tools.py::world_bank` | gated | api.worldbank.org | Agent-facing read egress: _net_gate asserts GATEWAY in tools.NET_TOOLS (web_search, fetch_url, research_sources, world_bank). |
| `app/toolsmith.py::_run_docker` | local_process | local docker run --network none | Isolated test run of a generated tool inside the toolsmith builtin; --network none. |
| `app/whatsapp.py::execute` | gated | WhatsApp Cloud API (graph.facebook.com) | approvals.require_gateway('whatsapp.send'): only inside approved_whatsapp_send. |

## ما يحتاج قرار المراجع أو المالك

- `infra_backend`: مخزن التشغيل وسجل الآثار والذاكرة وحالة Telegram (Supabase PostgREST) ومرساة الإيصالات وسلطة المفاتيح (Vault). هي الركيزة التي تكتب البوابة إيصالاتها فيها، فتمريرها عبر السجل دائري. مصنفة وغير مستثناة؛ القبول قرار المراجع.
- `model_egress` (M2): استدعاء النموذج ليس أداة؛ السجل يحكم ما يستدعيه النموذج من أدوات. إن أراد المالك إخضاع الاستدعاء نفسه لعقد (مزود مسموح، حد حجم، سطر استخدام) فهذا عمل منفصل.
- `dns_validation`: استعلامات DNS للتحقق من أن الوجهة عامة قبل الاتصال؛ لا طلب إلى الوجهة.
- H3: إثبات المسار كاملًا مع #581 (المرساة الحقيقية) على SHA واحد لم يُنفذ بعد؛ يتطلب دمجًا مرتبًا.

## الحدود المعروفة

- داخل العملية نفسها يستطيع كود معادٍ تزوير منحة القبول (موثق في `tool_contract._make_admission`)؛ العزل بين العمليات وحده يمنع ذلك. `tests/gateway_helper.py` يستخدم هذا الحد عمدًا لاختبارات الوحدة فقط، والفحص الثابت يمنع استيراده من `app/`.
- الجرد ثابت (AST): استدعاء ديناميكي عبر `getattr` أو `importlib` لا يظهر فيه؛ ولذلك تتحقق نقاط الاختناق نفسها من البوابة وقت التشغيل.
