# تدقيق المعمارية — AGOS

- **المرجع:** `origin/main` @ `32c94377b722e849b065df12f5f3333a4dc51529`
- **التاريخ:** 2026-12-16
- **النطاق:** المسار الإلزامي `Orchestrator → Agent → Tool Registry → Tool Contract → Security/Policy → Execution → Receipt → Deterministic Verification`، والقواعد: الوكلاء مؤقتون، الأدوات تُسجَّل دائمًا لا عند الطلب، الحالة المهمة لا تعيش في ذاكرة الوكيل وحدها، الذاكرة الهجينة Graph + Vector معًا، أي تحقق LLM يحتاج بديلًا حتميًا، أي تعديل ذاتي للسياسات أو الصلاحيات يحتاج موافقة بشرية، و«لا إيصال، لا ادعاء».
- **المنهج:** قراءة الكود سطرًا بسطر، وتشغيل pytest موجّه (`/tmp/v/bin/python -m pytest`). كل نتيجة لم أتحقق منها بالتشغيل موسومة **UNVERIFIED**.
- **هذا PR توثيقي فقط** ولا يغيّر أي كود.

## ملخص التصنيف

| # | الخطورة | العنوان |
|---|---|---|
| F1 | **BLOCKER** | مسار الخطة البسيطة (`simple`) يتخطى كل طبقات التحقق، وينتهي `done` |
| F2 | HIGH | الإيصالات يكتبها المستدعي لا الـ Registry/Contract، ومسارات تنفيذ لا تنتج إيصالًا |
| F3 | HIGH | أنواع الموافقة (`whatsapp.send`، `browser.session_read`، `account.register`) تُنفَّذ خارج الـ Registry والـ Contract |
| F4 | HIGH | حالة التشغيل لا تكون دائمة إلا مع Supabase، ولا يوجد fail-closed |
| F5 | HIGH | تسجيل أدوات وقت التشغيل (toolsmith و MCP) بلا تثبيت لبصمة التعريف |
| F6 | MEDIUM | بوابات غير متناظرة: `mcp_client.call_tool` و`toolsmith.execute` بلا فحص admission |
| F7 | MEDIUM | أقل صلاحية: المخطِّط (LLM) يختار الدور، والوكيل يرث كل أدوات الدور |
| F8 | MEDIUM | سجلات التدقيق تُقتطع أو تُدوَّر بلا سلسلة hash |
| F9 | MEDIUM | محتوى الإيصال ناقص (commit، digest، نسخة العقد، النموذج، الموافِق)، وسلسلة الإيصالات غير مفتاحية |
| F10 | MEDIUM | القبول الدلالي LLM فقط، والطبقات الحتمية تملك حق النقض (veto) فقط |
| F11 | MEDIUM/HIGH | الذاكرة الهجينة تتدهور بصمت إلى graph-only أو BM25-only أو محلي غير دائم |
| F12 | MEDIUM | خرج الشبكة (egress) على main غير مقيَّد بـ proxy؛ الحل موجود فقط في PR #540/#541 |

ما هو سليم (موثَّق بالأدلة أدناه): لا يستطيع الوكيل تعديل السياسات بنفسه؛ أدوات `money`/`message` لا تصبح `auto` أبدًا؛ البريد محمي بـ effects ledger؛ الاستدعاء المباشر لـ builtin خارج البوابة مرفوض؛ الذاكرة على Postgres فيها pgvector + جداول graph حقيقية.

---

## F1 — BLOCKER: مسار الخطة البسيطة يتخطى التحقق

- **الملف:السطر:**
  - `app/orchestrator.py:1068-1070`: `if p["simple"] and len(tasks) == 1: await self.run_task(tasks[0], goal, verify_it=False)`.
  - `app/orchestrator.py:1303` (`_continue`): المسار نفسه عند الاستئناف.
  - `app/orchestrator.py:1398`: عندما `verify_it=False` يصبح الحكم `{"pass": True, "score": None, "issues": []}` دون أي مراجعة.
  - `app/orchestrator.py:1404-1410`: `apply_audit` و`quality.apply_rejected` و`apply_stale` و`finmodel.verdict` و`chain_review` كلها داخل `if verify_it:`.
  - `app/verification_chain.py:457-477` (`inspect_run`): المهمة تُفحص فقط `if ch` (إن وُجدت سلسلة)، فمهمة بلا سلسلة تمر.
- **المشكلة:** في الخطة البسيطة ذات المهمة الواحدة لا يعمل المشرف (LLM)، ولا التدقيق الحتمي، ولا المدقق الرئيسي، ولا المفتش العام. ويُكتب حكم `pass: True` صناعي. ثم إن `inspect_run` لا يعامل غياب السلسلة كفشل.
- **الأثر:** مخالفة مباشرة لـ «No receipt, no claim» ولـ Deterministic Verification. أي ادعاء (ملف كُتب، «12 passed»، رابط لم يُقرأ) يُسلَّم للمستخدم كـ `done`. والمخطِّط (LLM) هو من يقرر `simple`، أي أن النموذج يستطيع عمليًا اختيار تخطي التحقق.
- **الدليل بالتشغيل:** probe مؤقت (لم يُضمَّن في الـ PR) يستخدم `tests.test_core` (`FakeLLM`, `plan_of`, `run_with`):
  - خطة simple بمهمة واحدة، خرجها يدّعي كتابة ملف و«12 passed» ورابطًا لم يُقرأ: انتهت بـ `status=done`، و0 استدعاءات للمشرف، والحكم `{'pass': True, 'score': None, 'issues': []}`.
  - الادعاء نفسه في خطة من مهمتين: انتهت بـ `status=failed`.
- **الإصلاح المطلوب (صغير وآمن):**
  1. في المسار البسيط: تشغيل `apply_audit` و`chain_review` دائمًا. المشرف إما مراجعة LLM رخيصة، أو يُعامَل كـ pass فقط مع بقاء الطبقات الحتمية فعّالة. لا يُكتب `pass: True` صناعي أبدًا.
  2. في `inspect_run`: مهمة `done` بلا `chain` تُعامَل كـ «لم تجتز» (`partial` مع سبب).
- **إعادة الاختبار:** اختبار دائم: خطة simple بمهمة واحدة بادعاء كاذب أو رابط غير مقروء تنتهي `failed`/`partial` لا `done`؛ وخطة simple بدليل حقيقي تنتهي `done`؛ وحالة المهمتين دون تغيير. ثم `pytest -q` كاملًا.

## F2 — HIGH: الإيصالات يكتبها المستدعي، ومسارات بلا إيصال

- **الملف:السطر:**
  - `receipts.record` يُستدعى فقط في `app/agents.py:329` و`:354` (وإيصال المُخرَج في `app/orchestrator.py:880`).
  - مسارات تكتب سطرًا في `tool_usage.jsonl` لكن **بلا إيصال تشغيل**: `research/manager.py:431` (`call_data`, caller=`research_manager`)، `app/quality.py:181`، `tool_registry.execute_approved` (`app/tool_registry.py:945`)، `run_owner_action` (`:853`).
  - `receipts.record` يعود `None` بصمت إذا لم يوجد ledger (`app/receipts.py:155-158`).
  - أدلة الروابط للتدقيق الحتمي تأتي من `run.events` القابلة للتعديل ("evidence"/"tool_result")، لا من الإيصالات المتسلسلة (`app/orchestrator.py:664-672`, `_run_read`).
  - `tool_contract.entry_of` (`:747`) يذكر `receipts.record` كجزء من التحقق، لكن العقد نفسه لا يستدعيه.
- **الدليل بالتشغيل:** probe: `tool_registry.call_data("web_search", ..., caller="research_manager")` مع ledger نشط → `status=ok` و**0 إيصالات** في الـ ledger.
- **الأثر:** استدعاءات بحث وجودة وتنفيذ موافقات لا تترك إيصالًا قابلًا للتحقق؛ والتدقيق يثق بأحداث قابلة للتعديل.
- **الإصلاح:** نقل `receipts.record` إلى نقطة واحدة داخل `tool_contract` (بعد التنفيذ، ناجحًا أو فاشلًا)، وإزالته من المستدعين. وفي تشغيل حي، غياب الـ ledger يجب أن يكون خطأ (fail-closed) لا `None`. والتدقيق الحتمي يقرأ الأدلة من الإيصالات.
- **إعادة الاختبار:** لكل مسار (`call_data`, `execute_approved`, `run_owner_action`, quality) اختبار يتحقق من `len(ledger)` يزداد بواحد مع `input_sha256` صحيح؛ واختبار أن `record` بلا ledger أثناء run يرفع خطأ.

## F3 — HIGH: أنواع الموافقة تُنفَّذ خارج الـ Registry والـ Contract

- **الملف:السطر:** `app/admin.py:987-1019` (`_run_kind`) ينفّذ `whatsapp.send` (`whatsapp.execute` → httpx POST في `app/whatsapp.py:433`)، و`browser.session_read`، و`account.register`، و`tool.promote` مباشرة. فقط `tool.call` يمر عبر `execute_approved`. البريد وحده محمي (`app/admin.py:349-381`, `MailOutsideLedger`).
- **الأثر:** تأثيرات خارجية (رسائل، قراءة جلسات مسجَّلة الدخول، تسجيل حسابات) بلا Tool Contract، ولا effects ledger (idempotency)، ولا إيصال.
- **الإصلاح:** توجيه كل kind عبر `execute_approved` أو تسجيلها في effects ledger كما في البريد، ورفض أي kind خارج قائمة محمية.
- **إعادة الاختبار:** اختبار أن موافقة `whatsapp.send` تكتب صف effect واحدًا، وأن إعادة التنفيذ لا ترسل مرتين، وأن إيصالًا يُكتب.

## F4 — HIGH: حالة التشغيل ليست دائمة بدون Supabase

- **الملف:السطر:** `app/store.py:24` (`enabled()` يتطلب `SUPABASE_URL`/`KEY`). وبدونها `app/main.py:547-548` يعمل بـ `persist=None` و`heartbeat=None`، والتشغيل يعيش في `RUNS` بالذاكرة (`app/main.py:175`). الحفظ عند `mark()` وكل 20 ثانية (`store.HEARTBEAT`)، وفشل الحفظ غير مانع. الإيصالات تُحفظ فقط داخل `runs.data`.
- **ما هو جيد:** الاستئناف (`app/resumer.py`) و`claim_continuation` لفائز واحد؛ وeffects ledger على SQLite/PostgREST (`app/effects.py:249`, `:399`).
- **الأثر:** إعادة تشغيل العملية بدون Supabase تضيّع التشغيل والإيصالات. هذا يخالف «Important state is never only in agent memory». وعلى عكس `tool_contract.audit_ready` (fail-closed)، لا يوجد هنا fail-closed.
- **الإصلاح:** في الإنتاج: رفض بدء التشغيل إذا `store.enabled()` خطأ (بوابة readiness). وفشل الحفظ المتكرر يوقف التشغيل (`paused`) بدل الاستمرار.
- **إعادة الاختبار:** اختبار: بيئة production بلا Supabase → رفض `/run`. واختبار: فشل `persist` N مرات → التشغيل يتوقف.

## F5 — HIGH: تسجيل أدوات وقت التشغيل

- **الملف:السطر:**
  - `tool_registry.all_tools()` (`app/tool_registry.py:538`) يدمج `mcp_client.registered_tools()` و`toolsmith.registered_tools()` في كل استدعاء.
  - ترقية toolsmith (`app/toolsmith.py:308`، موافقة المالك، إعادة فحص sha) تسري فورًا على الوكلاء الجدد. أدوار الأداة المولَّدة تأتي من مسودة الوكيل (`app/toolsmith.py:349-356`) ويوافق عليها المالك.
  - تحديث MCP (`app/mcp_client.py:223`، للمالك فقط عبر `app/tool_admin.py:128`) يقبل كل ما يعلنه الخادم، دون تثبيت hash للتعريف.
  - override بالاسم `auto` (`tool_registry.effective`, `:576`) يبقى ساريًا حتى لو تغيّر schema أو الوصف. `tool_contract.snapshot` يدقق التغييرات فقط ولا يمنعها.
- **الأثر:** يخالف «Tools are registered permanently, never on-demand during execution». وخادم MCP يستطيع تغيير سلوك أداة موافَق عليها بـ `auto` دون موافقة جديدة.
- **الإصلاح:** تجميد مجموعة الأدوات لكل run عند البدء (snapshot)، وتثبيت `spec_sha256` لكل أداة MCP/gen، وإسقاط override عند تغيّر الـ hash (يعود إلى `ask`).
- **إعادة الاختبار:** اختبار: تغيير وصف أداة MCP بعد `auto` → السياسة تعود `ask`. واختبار: ترقية أداة أثناء run → لا تظهر في run الجاري.

## F6 — MEDIUM: بوابات غير متناظرة

- **الملف:السطر:** `tools.call_builtin` (`app/tools.py:1384`) و`tool_registry.execute` (`:813`) يفحصان admission (`RUN`/`GATEWAY`)؛ أما `mcp_client.call_tool` (`app/mcp_client.py:394`) و`toolsmith.execute` (`app/toolsmith.py:359`) فلا يفحصان.
- **الدليل بالتشغيل:** probe: `tools.call_builtin("calculate", "1+1")` خارج البوابة → `ERROR_MARK` (مرفوض)؛ ومصدر `mcp_client.call_tool` لا يحتوي `GATEWAY` ولا `RUN.get`. اليوم لا يستدعيهما غير الـ Registry (`rg`).
- **ملاحظة:** الـ admission في نفس العملية قابل للتزوير من كود معادٍ (`app/tool_contract.py:56-75` يذكر ذلك صراحة)؛ هو دفاع ضد الأخطاء لا ضد الخصم.
- **الإصلاح:** إضافة الفحص نفسه في الدالتين. **إعادة الاختبار:** استدعاء مباشر لكل منهما خارج البوابة → رفض.

## F7 — MEDIUM: أقل صلاحية

- **الملف:السطر:** المخطِّط (LLM) يختار دور كل مهمة (`_sanitize_plan`, `app/orchestrator.py:232-253`، الافتراضي `assistant`)، والوكيل يحصل على كل أدوات الدور.
- **ما هو سليم:** لا يستطيع الوكيل توسيع صلاحياته: `set_override` فقط عبر مسارات admin مع `x_admin_code` (`app/tool_admin.py:93-103`)؛ أدوار builtin تُضيَّق فقط (`app/tool_registry.py:629`)؛ `money`/`message` لا تصبح `auto` أبدًا (`:576-591`, `:603-640`).
- **الإصلاح:** تقييد الأدوات لكل مهمة بقائمة صريحة يقرّها المخطِّط ضمن حدود الدور، مع حد أدنى حتمي. **إعادة الاختبار:** مهمة بأدوات `[web_search]` لا تستطيع استدعاء `write_file`.

## F8 — MEDIUM: اقتطاع سجلات التدقيق

- **الملف:السطر:** `tool_audit.json` يحتفظ بآخر 1000 تغيير سياسة (`AUDIT_KEEP`, `app/tool_registry.py:46`, `:505-526`). `tool_usage.jsonl` يُدوَّر عند 5MB إلى `.1` فوق النسخة السابقة (`app/tool_contract.py:446-449`). كلاهما JSON عادي بلا سلسلة hash.
- **الأثر:** فقدان تاريخ تغييرات الصلاحيات؛ وتعديل السجل غير قابل للكشف.
- **الإصلاح:** سجل append-only متسلسل (كما `operations.py`، HMAC) وأرشفة لا حذف. **إعادة الاختبار:** 1001 تغيير → الأول ما زال قابلًا للاسترجاع؛ تعديل سطر → التحقق يفشل.

## F9 — MEDIUM: محتوى الإيصال وقوة السلسلة

- **الملف:السطر:** حقول الإيصال: `seq, run_id, task, agent, kind, tool, ok, input/output sha256, excerpts (masked), facts, at, prev, hash, id` (`app/receipts.py:33-34`, `:93-108`).
- **مقارنة بالمطلوب:** actor ✓ (agent)، time ✓ (`at`)، result ✓ (`ok` + output sha)، tamper evidence: جزئي — سلسلة SHA-256 **غير مفتاحية** (docstring في `receipts.py`)، فمن يملك الكتابة يستطيع إعادة بناء السلسلة كاملة. سجلات operations مفتاحية HMAC (`app/operations.py:182`). **ناقص:** commit الكود / digest الصورة، نسخة عقد الأداة، `spec_sha256`، معرّف النموذج، الموافِق. الديمومة: فقط داخل `runs.data` (انظر F4).
- **الإصلاح:** إضافة هذه الحقول، وتوقيع رأس السلسلة بـ HMAC/Ed25519 عند نهاية التشغيل. **إعادة الاختبار:** اختبار مخطط الإيصال؛ وإعادة بناء سلسلة بدون المفتاح → التحقق يفشل.

## F10 — MEDIUM: التحقق الدلالي LLM فقط

- **الملف:السطر:** المشرف (`orchestrator.verify`, `:334`، العتبة ≥7)، والتدقيق الحتمي `apply_audit` (حساب)، والمدقق الرئيسي + المفتش العام (`verification_chain.audit/inspect/combine`, `:390-455`) تُجمع كـ pass = الكل نجح. فشل LLM يعطي `unreviewed`/not pass (fail-closed ✓). الحكم النهائي يتضمن فحص plausibility و`chain.audit` على كل الإيصالات (`:1565-1588`). `research_gate` حتمي (`app/main.py:804-812`).
- **المشكلة:** الطبقات الحتمية تنقض فقط؛ القبول الدلالي LLM فقط، ولا يوجد بديل حتمي للقبول (مثل اختبارات قبول مكتوبة، أو مطابقة schema للمُخرَج).
- **الإصلاح:** لكل نوع مهمة قابل لذلك (كود، ملف، أرقام) معيار قبول حتمي يُنفَّذ في sandbox. وإلا، عند غياب LLM، تكون الحالة `needs_review` لا `done`.

## F11 — MEDIUM/HIGH: الذاكرة الهجينة

- **ما هو موجود (✓):** pgvector حقيقي `memory_vectors` (`vector(384)`, HNSW cosine) + جداول graph `memory_entities` و`memory_edges`، مع RPCs `agos_memory_match` و`agos_memory_neighbors` (`migrations/004_memory_hybrid.sql:44-136`)، ومرتبطة بـ `public.memories` مع cascade delete. الـ embedder هو fastembed `paraphrase-multilingual-MiniLM-L12-v2`. الكتابة: `memories` أولًا ثم `hybrid.index` غير معاملاتي مع read-back verify (`app/memory_hybrid.py:593`) وإصلاح backfill (`:749`). الحذف: `hybrid.forget` ثم حذف `memories` (`app/memory.py:264-281`). التحديث: إعادة فهرسة `edited=True` تُسقط حواف النص القديم. توجد حواف supersede/conflict.
- **المشكلة:** تدهور صامت يخالف قاعدة «Graph AND Vector»:
  - fastembed غير متاح → `HashEmbedder` (غير دلالي)، أو `AGOS_EMBEDDER=off` → graph-only (`app/memory_hybrid.py:130-149`).
  - migration 004 غير مطبقة → الطبقة `off` والاسترجاع BM25 فقط.
  - بلا قاعدة بيانات → `LocalBackend` غير دائم.
  - `hybrid.forget` يبتلع الأخطاء، فقد تبقى متجهات/حواف لذاكرة محذوفة إذا فشل الحذف جزئيًا (UNVERIFIED بالتشغيل على PG؛ ثابت بقراءة الكود).
- **الدليل:** CI على main (run `49536688718`): 5312 passed، 8 skipped؛ `tests/test_memory_hybrid_postgres.py` شُغِّل مع PG + PostgREST + pgvector حقيقي (`ci.yml:78-83`, `AGOS_REQUIRE_PG_IT=1`). محليًا: skipped (لا يوجد PG في الـ sandbox).
- **الإصلاح:** في الإنتاج: fail-closed إذا لم يكن `vector` و`graph` كلاهما `on` بـ embedder دلالي (بوابة readiness)؛ وجعل `forget` يفشل بصوت عالٍ ويُعاد عبر backfill.
- **إعادة الاختبار:** `AGOS_EMBEDDER=off` في production → رفض البدء؛ حذف مع فشل `forget` محاكى → الحالة `pending_repair` لا نجاح صامت.

## F12 — MEDIUM: خرج الشبكة

- **على main:** `fetch_url` يعمل من حاوية التطبيق عبر httpx مع فحص IP عام. `sandbox_worker` يعمل بـ `network_mode: none`، و`browser_worker` يقرأ عناوين IP عامة فقط (`browser_worker/safety.py`). لا يوجد proxy خرج deny-by-default على main.
- **في PRs مفتوحة:** #540 (`app/egress_proxy.py`: CONNECT proxy deny-by-default، فحص SNI، حلّ DNS مرة واحدة) — لكن سجلات القرار تُطبع على stdout فقط (غير دائمة وغير مقاومة للتلاعب). #541 (netns + nftables، فوق #540).
- **الإصلاح:** دمج #540/#541 بعد المراجعة، وكتابة قرارات الخرج كإيصالات أو في سجل متسلسل.

---

## حالة الحالة والاستئناف (ملخص)

| العنصر | المكان | دائم؟ |
|---|---|---|
| حالة التشغيل + الإيصالات | `runs.data` في Supabase (`app/store.py`) | فقط إذا `store.enabled()` (F4) |
| effects ledger | SQLite / PostgREST (`app/effects.py`) | نعم |
| سياسات الأدوات | `tool_policy` + `tool_audit.json` (آخر 1000) | نعم، مع اقتطاع (F8) |
| استخدام الأدوات | `tool_usage.jsonl` (تدوير 5MB) | جزئي (F8) |
| الذاكرة | `memories` + `memory_vectors/entities/edges` | نعم على PG؛ وإلا محلي (F11) |
| الاستئناف | `app/resumer.py` + `claim_continuation` | نعم مع Supabase |

## PRs مفتوحة ذات صلة

| PR | الفرع | head | الصلة |
|---|---|---|---|
| #539 | `supply-chain/sbom-vuln-gate` | `b30397dba20b` | `app/vuln_gate.py`: بوابة Grype حتمية |
| #540 | `egress/proxy` | `d78282c2902f` | proxy خرج deny-by-default (F12) |
| #541 | `egress/netns-nftables` | `c3837afd6ce6` | netns + nftables فوق #540 |
| #542 | `readiness/gates` | `e8cf1d0c6dec` | `app/env_readiness.py`: بوابات A–H، موافقة المالك مثبتة بـ sha البوابات — مكان مناسب لإصلاحات F4/F11 |
| #543 | `oss/controller-workers` | `4dfb7d18df4e` | قبول مهام موقَّع Ed25519؛ يكتب `receipts.Ledger` قبل التنفيذ، لكن الـ ledger يمرّره المستدعي وغير مفتاحي (الديمومة UNVERIFIED) |
| #544 | `oss/bundle-backup` | `42c6f0527b8c` | نسخ احتياطي مشفّر age + تمرين استعادة |
| #545–#566 | متعددة | — | سلسلة التوريد، معالجة الصور، Playwright 1.66، Chromium فقط… (لم تُدقَّق تفصيليًا هنا) |

## الاختبارات المشغَّلة محليًا

```
/tmp/v/bin/python -m pytest -q tests/test_tool_registry.py tests/test_tool_contract.py \
  tests/test_verification_chain.py tests/test_memory_hybrid.py tests/test_memory_hybrid_postgres.py \
  tests/test_durable_runs.py tests/test_resume.py tests/test_oss_manifest.py tests/test_oss_mirror.py \
  tests/test_operational_toolsmith.py tests/test_mcp.py tests/test_run_effects.py tests/test_operational_receipts.py
→ 347 passed, 2 skipped (PG/PostgREST غير متاح؛ docker غير متاح)
```

Probes مؤقتة (غير مُضمَّنة في هذا الـ PR) أثبتت F1 وF2 وF6؛ وصفة إعادة إنتاج F1:

```python
# tests.test_core: FakeLLM, plan_of, T, run_with
# خطة simple=True بمهمة واحدة، خرج الوكيل: "كتبت الملف out.csv، 12 passed، المصدر https://example.com/x"
# المتوقع على main الحالي: status == "done"، verifier_calls == 0، verdict == {"pass": True, "score": None, "issues": []}
# المتوقع بعد الإصلاح: status != "done"
```
