# تدقيق تكامل الأدوات — المرحلة 4

القاعدة: `main` عند `7004a56b` (بعد B-28، #521). المصدر هو الكود. هذا الملف يصف الحالة، و`tests/test_tool_audit.py` يحوّل كل معيار فيه إلى اختبار، فإن تغيّر الكود ولم يعد الوصف صحيحًا فشل الاختبار.

## المسار الوحيد للتنفيذ

```
وكيل ─► tools.call_tool ─► tool_registry.call (app/tool_registry.py:443)
                              الاسم والدور ← المستوى الفعلي (effective) ← forbidden / approval / auto
                              └─► tool_contract.run (app/tool_contract.py:465)
                                    حجم المدخل ← المخطط ← حد الاستدعاءات (لكل مستدعٍ) ← قابلية كتابة السجل الدائم (audit_ready:409؛ غياب مجلد البيانات رفض منذ B-30)
                                    ← سجل الآثار (للأثر الخارجي داخل سلسلة تشغيل) ← المهلة وإعادة المحاولة (_attempts:623)
                                    ← التحقق من المخرج ← سطر الاستخدام (log_usage:370)
                                    └─► tool_registry.execute (:496) يضع GATEWAY ─► tools.call_builtin (app/tools.py:1149)
مدير البحث / فحص المعقولية ─► tool_registry.call_data (:526): البوابة نفسها، ويعيد البيانات (tools.DATA، app/tools.py:1232)
موافقة المالك ─► tool_registry.execute_approved (:569) ─► tool_contract.run ─► execute
بريد المالك (admin.py:696، :827، :1185) ─► tool_contract.run(eff, …, tool_registry.execute) + سجل الآثار
```

لا تعمل `call_builtin` ولا أي صيغة بيانات إلا إذا كانت علامة `GATEWAY` (app/tool_contract.py:50) مضبوطة على اسم الأداة نفسها، ولا يضبطها إلا `execute` و`call_data`. ويتحقق فحص ثابت على كل `app/` من أنه لا توجد خارج وحدات الأدوات أي استدعاء لتنفيذ أداة ولا حتى مرجع إليه (`tools.<impl>`).

## الجدول (18 أداة مدمجة + MCP + المولّدة)

البيانات من `tool_registry.builtins()` و`tool_contract.contract_of()` على الكود الحالي. «حد»: حد الاستدعاءات في المهمة / حجم المدخل بالبايت / طول المخرج.

| الأداة | المستوى | الأثر | الأدوار | المهلة (ث) | قابل للتكرار / محاولات | حد | المتحقق | سجل الآثار | التنفيذ |
|---|---|---|---|---|---|---|---|---|---|
| web_search | auto | read | analyst, assistant, designer, researcher, strategist, translator | 240 | نعم / 1 (للأداة بدائلها من المزوّدين) | 30/2000/20000 | search_results | — | حقيقي (Tavily، Brave بمفتاح، DuckDuckGo، Google News، Wikipedia) |
| world_bank | auto | read | analyst, researcher, strategist | 45 | نعم / 2 | 20/1000/20000 | text_not_error | — | حقيقي (api.worldbank.org) |
| research_sources | auto | read | researcher | 240 | نعم / 1 | 20/2000/30000 | search_results | — | حقيقي (Crossref، arXiv، OpenAlex بمفتاح، GitHub) |
| fetch_url | auto | read | analyst, designer, researcher, strategist, translator | 120 | نعم / 2 | 40/4000/60000 | page_text | — | حقيقي (httpx مقيّد بعنوان IP مفحوص، ثم Browser Worker إن وُجد) |
| calculate | auto | compute | analyst, strategist, writer | 15 | نعم / 1 | 40/40000/20000 | text_not_error | — | حقيقي (مقيّم AST محلي) |
| run_python | auto | compute | analyst, coder, strategist, teacher | 60 | لا / 1 | 30/200000/20000 | exit_code | — | حقيقي (Sandbox، أو تنفيذ محلي محدود) |
| run_shell | auto | compute | coder | 100 | لا / 1 | 30/200000/20000 | exit_code | — | حقيقي (Sandbox) |
| write_file | auto | compute | coder | 30 | نعم / 1 | 60/2100000/2000 | file_written | — | حقيقي (مساحة عمل المهمة) |
| read_file | auto | read | coder | 30 | نعم / 1 | 60/1000/20000 | text_not_error | — | حقيقي (مساحة عمل المهمة) |
| ask_owner | auto | read | analyst, designer, researcher, strategist, translator, writer | 1260 | لا / 1 | 3/4000/8000 | text_not_error | — | حقيقي (Telegram للمالك) |
| browser_handoff | auto | read | researcher | 1260 | نعم / 1 | 5/4000/4000 | text_not_error | — | يحتاج Browser Worker |
| request_email | approval (أصلي) | message | writer | 30 | لا / 1 | 5/60000/4000 | request_filed | داخل سلسلة | يسجّل طلبًا فقط |
| read_with_session | approval (أصلي) | read | researcher | 150 | نعم / 1 | 10/4000/60000 | page_text | — | يحتاج Browser Worker |
| account_register | approval (أصلي) | write_external | researcher | 30 | نعم / 1 | 3/4000/4000 | request_filed | داخل سلسلة | يسجّل طلبًا فقط |
| toolsmith | approval (أصلي) | compute | analyst | 150 | نعم / 1 | 5/90000/6000 | request_filed | — | حقيقي (عزل Docker ثم موافقة المالك) |
| owner_mail_self_test | approval (أصلي) | message | — (المالك) | 40 | لا / 1 | 3/1000/4000 | text_not_error | نعم | Gmail API |
| approved_mail_send | approval (أصلي) | message | — (المالك) | 140 | لا / 1 | 3/1000/8000 | text_not_error | نعم | Gmail API |
| monitor_alert_mail | approval (أصلي) | message | — (المالك) | 40 | لا / 1 | 3/6000/4000 | text_not_error | نعم | Gmail API |
| approved_session_read | approval (أصلي) | read | — (المالك) | 180 | لا / 1 | 3/1000/8000 | text_not_error | — (قراءة) | browser.session_read عبر admin._gateway_run |
| approved_account_register | approval (أصلي) | write_external | — (المالك) | 180 | لا / 1 | 3/1000/8000 | text_not_error | نعم | account.register عبر admin._gateway_run |
| approved_tool_promote | approval (أصلي) | write_external | — (المالك) | 60 | لا / 1 | 3/1000/8000 | text_not_error | نعم | tool.promote عبر admin._gateway_run |
| approved_whatsapp_send | approval (أصلي) | message | — (المالك) | 60 | لا / 1 | 3/1000/8000 | text_not_error | نعم | whatsapp.send عبر admin._gateway_run |
| mcp:‹server›.‹tool› | approval افتراضيًا؛ message/money لا تصبح auto | حسب الخادم مع حد أدنى بالاسم | حسب سياسة المالك | TIMEOUT_S+15 | لا / 1 | 20/100000/20000 | text_not_error (نص خارجي غير موثوق) | للأثر الخارجي | خادم خارجي |
| gen:‹name› | بعد موافقة المالك على البصمة | compute | حسب الاعتماد | 90 | لا / 1 | 20/50000/20000 | text_not_error | — | عزل Docker، وتُعاد مقارنة sha256 مع كل تشغيل |

## المعايير ونتيجتها

| المعيار | النتيجة | الدليل |
|---|---|---|
| تسجيل دائم وهوية فريدة | 18 اسمًا متطابقًا في `tools.TOOLS` و`BUILTIN_POLICY` و`tool_contract.BUILTIN`. أدوات MCP بصيغة `mcp:<server>.<tool>` ولا يمكن أن تحجب أداة مدمجة. كل أداة يذكرها دور مسجّلة | `test_identity_one_name_one_tool_everywhere`، `test_every_role_tool_is_registered_and_every_tool_is_reachable`، `tests/test_mcp.py::test_mcp_tool_cannot_shadow_a_builtin`، وبيان الأدوات الدائم `tool_contract.snapshot()` |
| مخطط إدخال وإخراج صالح | لكل أداة مخطط يُفحص قبل التنفيذ، والنوع الخاطئ يُرفض. المخرج يُفحص بمتحقق حتمي بلا نموذج | `test_schema_is_a_valid_input_contract`، `tests/test_tool_contract.py::test_invalid_input_runs_nothing_and_says_why`، `::test_output_is_verified_deterministically` |
| المستوى وصلاحيات الأدوار | كل أثر message/money/write_external يحتاج موافقة أصلية، وأدوات MCP من نوع message/money لا تصبح auto. الأدوار من `agents.ROLES` فقط، وتجاوز المالك يُطبَّق في `call` و`call_data` | `test_tier_side_effect_and_roles_are_consistent`، `test_mcp_message_or_money_tools_are_never_auto`، `tests/test_tool_registry.py` |
| فرض عقد الأداة | طريق واحد: `call` و`call_data` و`execute_approved` ومسارات المالك في admin.py كلها تمر بـ`tool_contract.run`، ولا تنفيذ مباشرًا | `test_no_builtin_runs_outside_the_registry` (18 أداة)، `test_no_module_takes_a_reference_to_a_tool_implementation`، و`tests/test_research_manager_tiers.py` (B-28) |
| المهلة والحدود وأمان إعادة المحاولة | لكل أداة مهلة وحدود. ما قد يحدث مرتين (غير قابل للتكرار، وكل أدوات MCP والمولّدة) لا يُعاد بعد فشل عابر | `test_contract_bounds_every_call`، `test_a_call_that_may_act_twice_is_not_retried_after_a_transient_failure`، `tests/test_tool_contract.py::test_timeout_is_enforced_and_retried_only_for_idempotent_tools` |
| سجل الاستخدام وإيصال التنفيذ | سطر لكل استدعاء، بما فيه الرفض، ويحمل `in_sha` و`out_sha` و`caller`. لا يُنفَّذ استدعاء لا يمكن كتابة سجله، وفقدان السطر بعد التنفيذ يُعدّ في `/api/health` ضمن `tool_usage_log`. إيصالات الوكيل (`app/receipts.py`) تُسجَّل في `run_agent` | `test_registry_call_runs_once_and_leaves_one_usage_line`، `tests/test_research_manager_tiers.py::test_a_call_whose_usage_line_cannot_be_written_does_not_run` |
| سجل الآثار للأثر الخارجي | `effects.guarded` يشمل كل أثر message/money/write_external داخل سلسلة تشغيل، للأدوات المدمجة وMCP، وسجل الآثار يمنع تنفيذ الأثر مرتين عند الاستئناف | `test_external_effects_are_ledgered_inside_a_run_chain`، `test_mcp_tools_with_effects_are_ledgered_too`، `tests/test_run_effects.py`، `tests/test_mail_send_ledger.py` |
| الحالة الدائمة والاسترداد | سياسة الأدوات `tool_policy.json`، والتدقيق `tool_audit.json`، والاستخدام `tool_usage.jsonl`، والآثار SQLite (`effects.py`)، وطلبات المالك (`approvals`). عند البدء يُعاد تقديم طلب مراجعة أي أثر معلّق (`reconcile_effect_reviews`) | `tests/test_approvals_recovery_all_kinds.py`، `tests/test_run_effects.py` |
| تنفيذ حقيقي أم وهمي فقط | انظر القسم التالي | — |

## الدليل الحي مقابل الوهمي

| الأداة | التنفيذ | ما ثبت | الحالة |
|---|---|---|---|
| web_search، fetch_url، world_bank | حقيقي | في CI بخادم ويب مزيّف فقط. اختبارات الشبكة (`tests/integration/test_network_research.py`، `RUN_NETWORK_TESTS=1`) لا تعمل في CI. شغّلتها من بيئة العمل: نجح `test_crossref_live_and_auto_open` وفشل اختبارا arXiv وstats.gov.sa بسبب اعتراض TLS في بيئة العمل نفسها (`CERTIFICATE_VERIFY_FAILED`)؛ القارئ يستخدم `trust_env=False` عمدًا ولم يُضعَّف | **mock-only في CI**؛ **UNVERIFIED حيًّا** |
| research_sources | حقيقي | Crossref حيّ من بيئة العمل (اختبار واحد) | **تحقق حي جزئي** (Crossref فقط) |
| calculate، read_file، write_file | حقيقي محلي | في CI | **verified (CI)** |
| run_python، run_shell، toolsmith | حقيقي في Sandbox / Docker | بعد T-8: CI 47457152898 على `dc4cacb4` (1728 passed / 9 skipped) لم يعد فيه `test_real_docker_isolation` ضمن المتخطّى: الحاوية الحقيقية (بلا شبكة، جذر للقراءة، uid 65534، بلا بيئة المضيف) عملت ونجحت | **verified (CI، Docker محلي على العدّاء)**؛ لا على خادم الإنتاج |
| ask_owner | Telegram حقيقي | يستخدمه المالك في الإنتاج بحسب ما ذكره؛ لم أتحقق منه | **UNVERIFIED** |
| browser_handoff، read_with_session | Browser Worker | `tests/integration/test_browser_sessions_live.py` (كود العامل الحقيقي + Chromium حقيقي ضد موقع اختبار محلي `*.test`) كان يُتخطّى في CI لغياب Playwright؛ يعمل في CI بعد P2 (Playwright مثبت) — نجح محليًا 2/2. وDocker E2E ما زال يحتاج `AGOS_DOCKER_E2E=1` | **verified locally / CI بعد أول تشغيل لـP2**؛ لا موقع خارجي حي (UNVERIFIED) |
| request_email، والأدوات البريدية الثلاث | Gmail API | بمحاكٍ فقط | **mock-only** |
| account_register | تسجيل طلب | تسجيل الطلب حقيقي، والتسجيل نفسه يدوي للمالك | تسجيل الطلب verified (CI) |
| MCP | خادم خارجي | خادم stdio حقيقي من fixtures المستودع (`tests/mcp_fixtures`)، لا خادم طرف ثالث | **verified ضد خادم اختبار فقط** |

## ما اكتُشف

| # | الخطورة | الموضع | السبب | الأثر | الإصلاح |
|---|---|---|---|---|---|
| T-1 | HIGH | app/research/manager.py (`_search`، `_official`، `open_url`، `agent_tool`، robots) | تنفيذ مباشر لـ`search_results`/`world_bank`/`read_url`/`fan_out`/`fetch_raw`/`open_access` | لا مخطط ولا حد ولا مهلة أو إعادة محاولة العقد ولا تحقق من المخرج | **أُصلح في #521 (B-28)** |
| T-2 | HIGH | app/quality.py:179 `_wb_population` | `from .tools import world_bank` واستدعاء مباشر | استدعاء غير مسجّل في العقد، ولا يحترم مستوى المالك | **أُصلح في #521** بنقله إلى `call_data(…, caller="quality_check")` |
| T-3 | MEDIUM | app/tool_contract.py:370 `log_usage` | `except OSError: entry["durable"]=False` بصمت | تنفيذ ناجح بلا سجل دائم | **أُصلح في #521**: فحص قبل التنفيذ يمنع التشغيل، وعدّاد في `/api/health`، وسجل ERROR |
| T-4 | LOW | app/research/crawler.py:84 `Crawler` | لا يستخدمه أي مسار في التطبيق (الاختبارات فقط)، ويأخذ دالتي قراءة وجلب من المستدعي | لو رُبط مستقبلًا بـ`tools.read_url` لصار مسارًا ثانيًا | **مُحتوى**: `test_no_module_takes_a_reference_to_a_tool_implementation` يرفض أي مرجع `tools.read_url`/`tools.fetch_raw` في `app/`. لم يُحذف لأن حذفه لا يخدم شيئًا ولا يضيف أمانًا |
| T-5 | INFO | app/admin.py:696، :827، :1185 | أدوات المالك البريدية تُشغَّل بـ`tool_contract.run(eff, …, tool_registry.execute)` دون `call` | لا فحص دور، وهذا مقصود: لا دور يملكها، والمستدعي طلب المالك الموثَّق | التصميم سليم: عقد وسجل آثار ومفتاح مشتق من الطلب. الاختبارات: `tests/test_mail_send_ledger.py`، `tests/test_monitor_alert_ledger.py` |
| T-6 | INFO | app/tool_registry.py:86 `ask_owner` (read/auto) و`browser_handoff` (read/auto) | يرسلان رسالة إلى المالك نفسه عبر Telegram | ليست طرفًا ثالثًا، فلا تحتاج سجل آثار، وحدّها 3 و5 استدعاءات في المهمة | قرار تصنيف موثّق في الكود، ويبقى للمالك أن يغيّره (يمكنه رفعهما إلى approval) |
| T-7 | INFO | CI `.github/workflows/ci.yml:81` | `pytest -q` لا يطبع أسماء المتخطّى | لا دليل على أي اختبار حقيقي (Docker) تخطّاه CI | أُضيف `-rs` في هذا الـPR |
| T-8 | MEDIUM | `tests/test_operational_toolsmith.py:133`، `.github/workflows/ci.yml` | `skipif(not _docker_ok())` يفحص وجود صورة العزل (آنذاك قاعدة Python مباشرة)، وCI لا يسحبها | اختبار العزل الحقيقي لحاوية toolsmith (بلا شبكة، جذر للقراءة، مستخدم غير مميز، بلا بيئة المضيف) لم يعمل في CI قط، وكان يُعدّ دليلًا ضمنيًا | إتاحة الصورة قبل الاختبارات (منذ 2026-12-18: `docker build -t agos-toolsmith`)، و`AGOS_REQUIRE_DOCKER_IT=1` يحوّل غياب الصورة أو Docker إلى فشل لا تخطٍّ |

لا أدوات مكررة. ولا أداة غير قابلة للوصول إلا الأدوات البريدية الثلاث الخاصة بالمالك، ومستدعيها `admin.py` وهي مقصودة. لم أُضف أي أداة.

## UNVERIFIED

- عمل أدوات القراءة حيًّا من الخادم (الإنتاج أو staging).
- Gmail وBrowser Worker وMCP طرف ثالث، حيًّا.
- المتخطّى في CI (التشغيل 47455514372، 10 اختبارات): Docker E2E لـBrowser Worker (`AGOS_DOCKER_E2E`)، اختبار Browser Worker الحي (لا Playwright)، 3 اختبارات شبكة، 3 من `test_anchor.py` (Vault KV حقيقي)، واحد من `test_key_authority.py`، و`test_real_docker_isolation` (عولج في T-8).

## آثار المالك وكل اتصال خارجي (F3، PR #579)

قرار المالك: إدخال المالك في المتصفح وإشعارات Telegram آثار، فلا يُستثنى منها شيء. خمس أدوات owner-action مسجّلة دائمًا، يمرّ كل منها بالمسار الكامل: السجل (tool_registry) ← العقد والمخطط (tool_contract) ← سياسة الأمن (`tool_contract.POLICIES` / `policy_check`، والرفض `refused_policy` في سجل التدقيق مع `[403|policy:<code>]`) ← الموافقة (NATIVE_APPROVAL، تنفّذها `admin.run_owner_effect` بمعرّف تشغيل خاص بالسلسلة) ← التنفيذ (GATEWAY) ← الإيصال (`agos-owner-effect-v1`) ← التحقق من الإيصال (المخطط والأداة و`ok`).

| الأداة | التصنيف | السياسة (داخل العقد) | المصدر |
|---|---|---|---|
| owner_browser_input | write_external / approval، خطر high | الإدخال مُرحَّل بنونس لمرة واحدة (`stage` 60 ث) ومطابق للهدف؛ عدد الأحداث 1..60؛ لا يُكتب في سياق hand-off من مسار المشرف (`login_is_handoff`)؛ hand-off حيّ ومرتبط بعمليته | browser_sessions.input_policy |
| owner_browser_fill | write_external / approval، خطر high | سرّ الحساب لا يُكتب إلا في دخول يشمل موقع الحساب (`login_site_mismatch`)؛ كلمة مرور التسجيل لطلبها فقط؛ OTP لتحدٍّ ابنٍ للـhand-off نفسه ولمرة واحدة | browser_sessions.fill_policy |
| telegram_owner_send | message / approval | المستلم هو محادثة المالك المربوطة فقط (`recipient_not_owner`)؛ ويبقى فحص send/_send_leased دفاعًا ثانيًا | telegram.send_policy |
| telegram_owner_chat | message / approval | deleteMessage/answerCallbackQuery في محادثة المالك فقط | telegram.chat_policy |
| telegram_bot_admin | write_external / approval | getMe/getWebhookInfo/setWebhook/setMyCommands/deleteWebhook؛ `not_configured`، و`no_tls` لعنوان webhook غير https؛ سرّ webhook يُقرأ من الخزنة داخل الأثر | telegram.bot_admin_policy |

الحجب: كلمة المرور وOTP وكل نص مكتوب لا يظهر في الإيصال ولا السجل ولا التدقيق ولا سطر الاستخدام ولا الأحداث ولا الاستثناءات. الإيصال يحمل علامة ثابتة `[redacted]` وعدد الأحداث فقط (لا تجزئة قابلة للعكس لرمز قصير)، وأخطاء العامل تُختزل إلى رموز. `tests/test_owner_effects_gateway.py` يزرع سرًّا-كناري ويفحص كل بايت في مجلد البيانات (سجل الآثار والإيصالات وسجل التدقيق وقاعدة العمليات) وسجلات caplog والأحداث وردود HTTP. وفحص AST ثابت يمنع أي `call()` إلى Telegram أو `login_input`/`_fill_value` خارج الأدوات، ومغلّف على `telegram.call` يتحقق من أن كل استدعاء يتم داخل GATEWAY أداته.

### الأدوات الخمس الإضافية (إغلاق B1 وB2 وH1 وH2 في مراجعة #579)

| الأداة | التصنيف | ما كان يتجاوز البوابة | نقطة الاختناق التي ترفض خارجها |
|---|---|---|---|
| google_account_admin | write_external | تبادل رمز OAuth وuserinfo (google_callback)، وإلغاء المنحة (google_disconnect) | `admin._http` (المصنع الوحيد لعميل Google) |
| owner_mailbox_read | read | mail_inbox، والمصالحة reconcile_request، وقراءة OTP عبر Gmail وIMAP؛ الرموز لا تدخل الإيصال (مقبض لمرة واحدة مرتبط بالتحدي) | `admin._http`، `mail_otp._imap_connect` |
| credential_probe_read | read | accounts.check ← `_probe` | `accounts._probe` |
| mcp_server_admin | write_external | refresh (initialize + tools/list) عند الإضافة والتحديث، وتشغيل stdio في العزل | `mcp_client._admitted` في `_run_ops` و`_http_ops` و`_stdio_ops` |
| owner_browser_login | read، خطر medium | start_login من نقاط المالك (فتح صفحة طرف ثالث في العامل) | `browser_sessions.start_login` (LOGIN_OPEN_TOOLS) |

و`telegram.call` يتحقق من قبوله بنفسه (M1)، ولا يُفتح GATEWAY/ENTRY إلا في tool_registry ولا RUN إلا في tool_contract (L1)، وكل ورقة شبكة للبحث والجلب تتحقق من NET_TOOLS.

### جرد كل اتصال خارجي

الجدول اليدوي السابق استُبدل بجرد آلي: `docs/security/OUTBOUND_CALL_INVENTORY.md` و`docs/security/outbound_inventory.json`. الماسح `tests/outbound_scan.py` يغطي `app/` و`browser_worker/` و`sandbox_worker/` و`scripts/` مع حل الأسماء المستعارة والاستيراد المحلي وlambda والأدوات المأخوذة بالمرجع، ويرفض البنى الديناميكية (`__import__`، importlib، getattr على وحدة شبكة، eval). يثبت `tests/test_outbound_inventory.py` الحارس بنيويًا لكل موضع `gated` (قبل أول أداة، بحراس مثبتين بالمفتاح)، ويثبت كل موضع آخر داخل الاختبار نفسه بصنفه وأدواته ووجهته، ويختبر الماسح بمجموعة تهرب وحراس مزيفة. و`tests/test_outbound_refusals.py` يثبت سلوكيًا رفض كل نقطة اختناق، ورفض وجهات النموذج والبنية خارج القوائم، مع مسجل على مستوى النقل (httpx، IMAP، SMTP، socket، subprocess) يبقى فارغًا.
