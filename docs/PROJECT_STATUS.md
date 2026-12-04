# حالة مشروع AGOS — ملف المتابعة الدائم

- **آخر تحديث:** 2026-12-04، الوكيل التنفيذي الجديد (استلام وتدقيق).
- **القاعدة:** لا يُرفع أي بند إلى مرحلة أعلى دون دليل المرحلة السابقة. المراحل:
  `Implemented → Unit Tested → Integration Tested → CI Verified → Merged → Deployed → Production Verified`.
- هذا الملف يحل محل تقارير الحالة المتفرقة (`docs/product/REALITY_2026-12-01.md`، `docs/HANDOVER_*`،
  `docs/handover/FINAL_HANDOVER_2026-12-01.md`) كمرجع حي واحد. تلك الملفات تاريخية ولم تُحذف.

## A. الحالة الحالية (متحقق منها في 2026-12-04)

| البند | القيمة | الدليل |
|---|---|---|
| الفرع الرئيسي | `main` عند `69c7a824` (دمج #503) | `git log` |
| PRs المفتوحة | #504 وحده (Draft): PR-A، فرع `feat/external-key-authority` | `gh pr list` |
| HEAD لـ #504 قبل الاستلام | `02ccb35d`، CI `47082362647` ناجح | `gh run list` |
| HEAD لـ #504 بعد الاستلام | `75b84c2f` (إصلاح اتساق الجرد، انظر B-1) | — |
| آخر CI على main | `47055155351` ناجح على `69c7a824` | `gh run list` |
| الإنتاج | `/health` يرد `status: ok` و`runs_live: 0` (قراءة عامة فقط، دون دخول إلى الخادم) | `curl /health` |
| الالتزام المنشور | **غير قابل للتحقق من الخارج**: `/health` لا يذكر الإصدار (انظر B-3). آخر نشر موثق `68a976e1` (2026-11-30) | `docs/ops/DEPLOY_2026-12-01.md` |
| الحجم | 45 ملفًا في `app/` (~23.5 ألف سطر)، 98 ملف اختبار (978 دالة اختبار)، 7 migrations | `wc`، `rg` |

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
| B-1 | HIGH | `app/key_authority.py` `pgrest_scan` (‏`02ccb35d`:559-615) | الجرد يقارن عدد الصفوف قبل القراءة المجزأة وبعدها فقط. **أُعيد إنتاجها**: كاتب مستقل يعيد ختم صف مقروء بالمفتاح القديم بين صفحتين، فيكتب `--close-check --attest` شهادة إغلاق موقّعة رغم وجود بيانات legacy. | **أُصلحت** في `75b84c2f` (migration 007 + بصمة اتساق). Integration Tested محليًا. CI: انظر D |
| B-2 | MEDIUM | `app/main.py:285` `/health` | عام بلا مصادقة، ويكشف معرّفات مهام (`auto_resume.resumed/waiting`)، ونص آخر خطأ للمزودين، وعدد عناصر الخزنة، وحالة الآثار الخارجية. | مفتوحة. الاقتراح: `/health` عام = حالة فقط، و`/health/details` للمالك |
| B-3 | MEDIUM | `/health` | لا يذكر الالتزام المنشور، فحالة "Deployed" لا يمكن إثباتها من الخارج. | مفتوحة. الاقتراح: `build.commit` من متغير بناء Docker |
| B-4 | LOW | `app/admin.py:340` `/api/admin/mail/test` | إرسال بريد حقيقي (إلى حساب المالك نفسه) خارج المنسق وسجل الآثار، وبلا إيصال. أثر خارجي بلا Receipt (القاعدة 1). | مفتوحة |
| B-5 | HIGH (تصميم) | — | لا توجد حماية من الـ rollback (PR-B): الشهادات والسجلات الموقعة يمكن استبدالها بنسخة أقدم صالحة التوقيع دون اكتشاف. لا مرساة رتيبة خارجية. | لم تبدأ |
| B-6 | BLOCKER للإنتاج | ADR-0001 | لا سلطة مفاتيح إنتاجية مستقلة (KMS/HSM، IAM، audit device). الاختبارات على Vault dev فقط. | BLOCKED على المالك |
| B-7 | — | GitLab / Google OAuth / IMAP | لا يوجد اختبار حي مصرح. الكود والاختبارات المحلية موجودة. | UNVERIFIED، يحتاج حسابات اختبار وتفويض المالك |
| B-8 | — | A3 / A4 | تجربة A3 (`ace8bf926f4e`) لم تكن Production Verified. استؤنفت تلقائيًا إلى `5511206becc9` حسب `/health`. | UNVERIFIED |
| B-9 | LOW | `docs/architecture/FILE_MAP.md` | يصف الكود حتى 2026-11-25 (#399) فقط، ومتأخر عن الواقع بنحو 100 PR. | مفتوحة. تُحدَّث في PR وثائق لاحق |

## C. ما نُفذ في هذه الدورة

- **PR #504 ← `75b84c2f`:** migration `007_key_inventory_snapshot.sql` (+ `.down.sql`) فيها دالتان للقراءة فقط:
  `agos_row_digest(row)` و`agos_scan_fingerprint(p_table)` (عبارة واحدة، أي لقطة MVCC واحدة، وقائمة جداول ثابتة،
  وEXECUTE لـ service_role وحده). صار `pgrest_scan` يشترط أن تتساوى البصمة قبل القراءة، والبصمة المحسوبة من الصفوف
  المقروءة، والبصمة بعد القراءة. غياب 007 يعني فشلًا مغلقًا، ولا رجوع إلى العدّ. وتحمل الشهادة
  `summary.postgres_reads`.
- الوثائق: ADR-0001 و`docs/ops/KEY_ROTATION.md` و`migrations/README.md`.

## D. التحقق

| ما اختُبر | أين | النتيجة |
|---|---|---|
| `tests/test_key_inventory_postgres.py` (27 اختبارًا، منها 11 جديدة) | محليًا: Postgres 18 + PostgREST 12.2.3 + Vault 1.21.4 dev | 27 passed. فشلت 4 منها على `02ccb35d` قبل الإصلاح (إثبات الثغرة) |
| المجموعة كاملة | محليًا (Python 3.12) | 1178 passed، 30 skipped (تحتاج أدوات موجودة في CI فقط: gitleaks ونموذج التضمين وغيرهما)، 0 failed |
| CI على `75b84c2f` | GitHub Actions `47247377908` | **1200 passed، 7 skipped** (كانت 1178/7 على `02ccb35d`؛ +22 = 11 اختبارًا جديدًا × سلطتا مفاتيح) |

اختبارات الاتساق الجديدة: تعديل صف مقروء دون تغيير العدد، وحذف وإضافة متوازنان، وتعديل صف effects مقروء، والهجرة
لا تكتب شيئًا تحت كتابة متزامنة، وقتل PostgREST أثناء القراءة ثم الاستعادة، والتراجع عن 007 (فشل مغلق) ثم إعادة
تطبيقها مرتين، والتلاعب بجواب البصمة، وترتيب المفاتيح غير ASCII، وصلاحيات الدوال، ومحتوى الشهادة.

## E. العمل المتبقي (مرتب حسب المخاطر والاعتماديات)

| الأولوية | البند | الاعتماد | يحتاج قرار المالك؟ |
|---|---|---|---|
| 1 | مراجعة مستقلة لـ #504 ثم الدمج | B-1 | **نعم** (الدمج) |
| 2 | تطبيق 003–007 على الإنتاج بعد نسخة احتياطية (حالة 004–007 في الإنتاج غير مثبتة؛ `/health` يقول إن الذاكرة الهجينة والآثار على Postgres) | #504 | **نعم** |
| 3 | PR-B: حماية الـ rollback بمرساة رتيبة خارجية وCAS | #504 | تصميم: لا. وجهة المرساة: **نعم** |
| 4 | B-2 وB-3: فصل `/health` العام عن التفاصيل وإضافة الالتزام المنشور | — | لا |
| 5 | B-4: توجيه `mail/test` عبر سجل الآثار مع إيصال | — | لا |
| 6 | سلطة KEK إنتاجية (B-6) | — | **نعم** (حساب وIAM) |
| 7 | اختبارات حية: GitLab، Google OAuth PKCE، IMAP (B-7) | حسابات اختبار | **نعم** |
| 8 | إعادة تقييم A3/A4 (B-8) | 1–2 | **نعم** (تشغيل حي) |
| 9 | تحديث FILE_MAP ومصفوفة التحقق لكل مكون (B-9) | — | لا |

## F. حالة الإصدار

- **PR #504:** Development → Integration Tested محليًا → **CI Verified** على `75b84c2f`. **Ready for Review: لا** حتى تمر المراجعة
  المستقلة. **Merged: لا. Deployed: لا.**
- **main / الإنتاج:** Deployed (آخر نشر موثق `68a976e1`). **Production Verified: جزئيًا** حسب
  `docs/product/REALITY_2026-12-01.md`. الالتزام المنشور الحالي غير مثبت من الخارج (B-3).
