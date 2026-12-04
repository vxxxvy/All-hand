# حالة مشروع AGOS — ملف المتابعة الدائم

- **آخر تحديث:** 2026-12-04 (التحديث الثاني، بعد المراحل A–E من توجيه التنفيذ). الوكيل التنفيذي.
- **القاعدة:** لا يُرفع أي بند إلى مرحلة أعلى دون دليل المرحلة السابقة. المراحل:
  `Implemented → Unit Tested → Integration Tested → CI Verified → Merged → Deployed → Production Verified`.
- هذا الملف يحل محل تقارير الحالة المتفرقة (`docs/product/REALITY_2026-12-01.md`، `docs/HANDOVER_*`،
  `docs/handover/FINAL_HANDOVER_2026-12-01.md`) كمرجع حي واحد. تلك الملفات تاريخية ولم تُحذف.

## A. الحالة الحالية (متحقق منها في 2026-12-04)

| البند | القيمة | الدليل |
|---|---|---|
| الفرع الرئيسي | `main` عند `69c7a824` (دمج #503). لم يُدمج شيء في هذه الدورة | `git log origin/main` |
| PRs المفتوحة (كلها Draft، لا شيء مدموج) | #504 PR-A سلطة المفاتيح؛ #505 هذا الملف؛ #506 اختبار البريد؛ #507 الصحة؛ #508 PR-B مرساة الرجوع (مكدس فوق #504) | `gh pr list` |
| #504 | `864c7f4d` (إصلاحات المراجعة المستقلة F1–F4)، CI `47265357214`: **1236 passed، 7 skipped** | `gh run view` |
| #507 | `310de4ef`، CI `47266829564`: **1095 passed، 6 skipped**، والصورة تحمل الالتزام | `gh run view` |
| #506، #508 | CI ناجح: #506 **1104/6**، #508 **1285/9** (التفاصيل في D) | `gh run view` |
| الإنتاج | لم يُلمس في هذه الدورة. لم يُدخل إلى الخادم | — |
| الالتزام المنشور | **غير قابل للتحقق من الخارج** حتى نشر #507 (B-3). آخر نشر موثق `68a976e1` (2026-11-30) | `docs/ops/DEPLOY_2026-12-01.md` |
| الحجم (فرع PR-B) | 46 ملفًا في `app/`، 87 ملف اختبار (1009 دالة اختبار)، 7 migrations | `ls`، `rg` |

### خريطة المعمارية الفعلية (من الكود)

```
web/ (v4) + /classic ──► app/main.py (FastAPI, 21 مسارًا) + routers: auth, admin, accounts, browser_sessions,
                          tool_admin, exec_guard, telegram, whatsapp
                │
                ▼
app/orchestrator.py (Run: خطة DAG، تنفيذ، مدقق، تجميع، فحص نهائي) ──► app/agents.py (9 أدوار)
                │                                                         │
                │                                   tools.call_tool ──► app/tool_registry.py (tiers: auto /
                │                                                         owner approval / forbidden، audit)
                │                                                         ├─ builtins (app/tools.py)
                │                                                         ├─ MCP (app/mcp_client.py)
                │                                                         └─ toolsmith (app/toolsmith.py) + sandbox_worker/
                ├─► app/receipts.py + app/gates.py + app/verification_chain.py (إيصالات، بوابات حتمية، مدقق)
                ├─► app/effects.py (سجل الآثار الخارجية run_effects: Postgres أو SQLite)
                ├─► app/operations.py (سجل العمليات الموقّع)، app/approvals.py
                ├─► app/store.py (runs على Postgres/PostgREST)، app/resumer.py (استئناف تلقائي)
                └─► app/memory.py (BM25) + app/memory_hybrid.py (pgvector + رسم معرفي)
أسرار: app/vault.py + app/key_authority.py (PR #504: Vault Transit خارجي) — حسابات: app/accounts.py
قنوات: app/telegram.py + app/tg_state.py، app/whatsapp.py، app/mail_otp.py (Gmail/IMAP)، browser_worker/
مخرجات: app/formats.py + app/export.py + app/report.py (MD, DOCX, XLSX, PPTX, PDF, CSV)
```

## B. النتائج (Findings)

| # | الخطورة | المسار | المشكلة | الحالة |
|---|---|---|---|---|
| B-1 | HIGH | `app/key_authority.py` `pgrest_scan` | الجرد كان يقارن العدد فقط؛ كاتب مستقل يعيد ختم صف مقروء بين صفحتين فتصدر شهادة إغلاق رغم بيانات legacy (أُعيد إنتاجها). | **CI Verified** في #504 (`75b84c2f` ثم `864c7f4d`). غير مدموج |
| B-1a | HIGH | نفس المسار (مراجعة مستقلة F1) | 404 لصفحة بعد البصمة كانت تُحسب «missing» وليست مانعًا، فتصدر الشهادة (fail-open). | **CI Verified** في `864c7f4d`؛ 17 اختبارًا تفشل على الكود السابق |
| B-1b | MEDIUM | migration 007 (F2) | `string_agg` يبلغ حد 1 GB عند ~8.4 مليون صف. | **CI Verified**؛ سلسلة plpgsql بذاكرة ثابتة؛ 8.5 مليون صف في 83 ث محليًا |
| B-1c | LOW | migration 007 (F3، F4) | 007 كانت تشترط 006؛ وصف البرهان كان مبالغًا فيه. | **CI Verified** |
| B-2 | MEDIUM | `app/main.py` `/health` | عام ويكشف معرّفات مهام وأخطاء المزودين وتفاصيل الخزنة. | **CI Verified** في #507: العام `{"status":"ok"}` فقط، والتفاصيل في `/api/admin/health` للمالك. **غير منشور** |
| B-3 | MEDIUM | `/health` | لا يذكر الالتزام المنشور. | **CI Verified** في #507 (`build.commit` في مسار المالك). **غير منشور**؛ النشر يجب أن يمرر `--build-arg AGOS_BUILD_COMMIT` |
| B-4 | LOW | `app/admin.py` `/api/admin/mail/test` | إرسال حقيقي خارج السجل وبلا إيصال، وإعادة المحاولة ترسل مرتين. | **Implemented + Unit/Integration Tested** في #506 (13 اختبارًا بنقل وهمي). CI: انظر D. **غير منشور** |
| B-5 | HIGH (تصميم) | — | لا حماية من الرجوع إلى نسخة أقدم صالحة التوقيع. | **Implemented + Integration Tested** (Vault KV حقيقي محليًا) في #508. CI: انظر D. **BLOCKED للإنتاج**: لا مرساة خارجية في الإنتاج |
| B-6 | BLOCKER للإنتاج | ADR-0001 | لا سلطة مفاتيح إنتاجية مستقلة (KMS/HSM، IAM، audit device). | BLOCKED على المالك |
| B-7 | — | GitLab / Google OAuth / IMAP | لا اختبار حي مصرح. | UNVERIFIED |
| B-8 | — | A3 / A4 | لم تكن Production Verified. | UNVERIFIED |
| B-9 | LOW | `docs/architecture/FILE_MAP.md` | كان يصف 12 وحدة من 46 (حتى #399). | **أُصلح في #505**: مولَّد من الكود |
| B-10 | LOW | `app/anchor.py` (فحص ذاتي) | قيمة خاطئة في `AGOS_ANCHOR` (مثل `vault_kv`) كانت تعني `off` بصمت. | **أُصلح في #508** (`364adf05`)؛ أي قيمة غير معروفة تفشل مغلقة |
| B-11 | LOW | `app/admin.py` (فحص ذاتي) | حد الاستدعاءات لكل تشغيل (3) كان سيحوّل إعادة المحاولة الرابعة بنفس المفتاح إلى رفض بدل إعادة. | **أُصلح في #506**؛ اختبار انحدار |
| B-12 | LOW | `monitor.py`، طلبات `mail.send` المعتمدة | يرسلان عبر Gmail خارج سجل الآثار (الثاني محمي بمطالبة الموافقة لمرة واحدة). | مفتوحة؛ متابعة |

## C. ما نُفذ في هذه الدورة

- **#504** `864c7f4d`: مراجعة مستقلة كاملة للفرق (REQUEST_CHANGES على `75b84c2f`)، ثم إصلاح F1–F4 مع اختبارات انحدار.
- **#508 PR-B**: `app/anchor.py` (Vault KV v2 بـ `cas_required`، تسلسل رتيب، CAS ذري، ختم يربط stream/env/seq/prev/digest/head
  بـ MAC، رفض rollback/fork/unsealed/tampered، إصلاح خطوة واحدة بعد انقطاع، `accept_restore` بقرار المالك)، مربوط
  بالخزنة وبشهادة الإغلاق. ADR-0002 و`docs/ops/ROLLBACK_ANCHOR.md`.
- **#507**: `/health` الأدنى، و`/api/admin/health` للمالك مع `build.commit`، وتحديث كل الواجهات والمراقبة والسكربتات.
- **#506**: اختبار البريد عبر سجل الأدوات (`owner_mail_self_test`) وسجل الآثار، بمفتاح Idempotency وإيصال
  `accepted`/`confirmed`.
- **#505**: هذا الملف وFILE_MAP.

## D. التحقق

| ما اختُبر | أين | النتيجة |
|---|---|---|
| #504 كاملة | محليًا (PG 18 + PostgREST 12.2.3 + Vault 1.21.4 dev) | 1225 passed، 18 skipped |
| #504 | CI `47265357214` على `864c7f4d` | **1236 passed، 7 skipped** |
| #504 F2 قياس | محليًا، 8.5 مليون صف | القديم يفشل («string buffer exceeds maximum allowed length»)؛ الجديد 83 ث |
| #508 كاملة | محليًا على `939e8d69` | 1270 passed، 20 skipped |
| #508 `test_anchor.py` + الخزنة | محليًا، مزدوج + Vault KV حقيقي | 64 passed، 2 skipped (بعد `364adf05`) |
| #508 | CI | **1285 passed، 9 skipped** (`47267847896` على `364adf05`) |
| #507 كاملة | محليًا | 1084 passed، 17 skipped |
| #507 | CI `47266829564` على `310de4ef` | **1095 passed، 6 skipped**؛ خطوة «the image knows the commit» ناجحة |
| #506 `test_mail_test_ledger.py` | محليًا، `httpx.MockTransport` (لا بريد حقيقي) | 13 passed؛ 13 تفشل على الكود السابق |
| #506 كاملة | محليًا | 1092 passed، 17 skipped، 1 failed (`test_tg_restart_process`، حساس للتوقيت أثناء تشغيل مجموعتين معًا؛ 11/11 منفردًا) |
| #506 | CI | **1104 passed، 6 skipped** (`47266214462` على `3b68d964`) |

ملاحظة: CI لا يعني نجاح تكامل حي أو جاهزية إنتاج. لا شيء في هذا الجدول Deployed أو Production Verified.

## E. العمل المتبقي (مرتب حسب المخاطر والاعتماديات)

| الأولوية | البند | الاعتماد | يحتاج قرار المالك؟ |
|---|---|---|---|
| 1 | مراجعة #504 و#506 و#507 و#508 ثم الدمج | — | **نعم** (الدمج) |
| 2 | نشر #507 (مع `--build-arg AGOS_BUILD_COMMIT=$(git rev-parse HEAD)`) ثم نقل أي مراقبة خارجية إلى `/api/admin/health` | #507 | **نعم** (نشر) |
| 3 | تطبيق 003–007 على الإنتاج بعد نسخة احتياطية | #504 | **نعم** |
| 4 | سلطة KEK إنتاجية (B-6) ومرساة إنتاجية (B-5) وهويتاهما | — | **نعم** (حساب وIAM ومفاتيح) |
| 5 | مدّ المرساة: سجل العمليات، سجل الآثار، accounts.bin، keyring، جداول PG | #508 | لا |
| 6 | إدخال `monitor.py` وطلبات `mail.send` في سجل الآثار (B-12) | #506 | لا |
| 7 | إظهار حالة المرساة في `/api/admin/health` | #507، #508 | لا |
| 8 | اختبار حي لاختبار البريد (يرسل رسالة حقيقية إلى حساب المالك) | #506 منشور | **نعم** |
| 9 | اختبارات حية: GitLab، Google OAuth PKCE، IMAP (B-7)؛ إعادة تقييم A3/A4 (B-8) | حسابات اختبار | **نعم** |
| 10 | تدوير الاعتمادات التي ظهرت في دليل الوصول المرفق | — | **نعم** (لم يُدوَّر شيء) |

## F. حالة الإصدار

| PR | Implemented | Unit/Integration Tested | CI Verified | Merged | Deployed | Production Verified |
|---|---|---|---|---|---|---|
| #504 PR-A | نعم | نعم (محليًا، Vault dev) | نعم (`864c7f4d`) | لا | لا | لا (BLOCKED: لا KMS إنتاجي) |
| #508 PR-B | نعم | نعم (Vault KV حقيقي محليًا) | نعم (`364adf05`) | لا | لا | لا (BLOCKED: لا مرساة إنتاجية) |
| #507 الصحة | نعم | نعم | نعم (`310de4ef`) | لا | لا | لا |
| #506 البريد | نعم | نعم (نقل وهمي) | نعم (`3b68d964`) | لا | لا | لا |
| #505 الوثائق | نعم | — | نعم | لا | — | — |
| main / الإنتاج | — | — | — | — | آخر نشر موثق `68a976e1` | جزئيًا (`docs/product/REALITY_2026-12-01.md`) |
