# AGOS: سجل تسليم الوكيل التنفيذي

**STATUS: `NOT_READY`**
**تاريخ اللقطة:** 2026-12-16 (UTC+3). هذا سجل حيّ، فأعد التحقق من كل SHA وrun قبل أي إجراء.

## BASELINE

| البند | القيمة | الحالة |
|---|---|---|
| Repository | `vxxxvy/All-hand` (عام، غير مؤرشف، viewer = ADMIN) | VERIFIED |
| main | `32c94377b722e849b065df12f5f3333a4dc51529` (merge #548) | VERIFIED |
| Branch protection على main | `protected: true` | VERIFIED |
| Required checks وأسماؤها | قراءة الإعداد تعيد 403 للتكامل | **UNVERIFIED**، والقرار للمالك |
| PRs المفتوحة | 32 قبل هذا العمل، و33 بعد إضافة #574 | VERIFIED |

### PR dependency graph (من `baseRefName`)

```
main
├── #539 SBOM/Grype gate
│   └── #545 → #546 → #547 (Vault 2.2.2 by digest)
│                     ├── #550 → #551 → #552 → #553 → #559 → #557 → #561
│                     │       (browser E2E, Playwright 1.66, fastapi, chromium-only, sandbox fastapi, gawk docs)
│                     │       └── #564 → #565 → #566 (evidence artifact)
│                     │                          ├── #567 gawk PMA fail-closed
│                     │                          ├── #568 evidence attest
│                     │                          ├── #570 Vault V2 source / V1 fallback   (EXPERIMENTAL)
│                     │                          └── #571 base from snapshot              (EXPERIMENTAL)
│                     └── #554 → #555 → #556 → #560  (offsite: sftp-alpine, silo, alpine 3.25, age)
├── #540 egress proxy → #541 netns/nftables
├── #542 readiness gates → #543 controller/workers
├── #544 bundle backup
├── #558 docs: image remediation evidence
├── #562 integration/all-stacks  (DRAFT, measurement only, DO NOT MERGE)
├── #569 architecture audit (DRAFT)
├── #572 F1 simple-plan verification (DRAFT)
├── #573 F5 registry spec pinning (DRAFT)
└── #574 test: WAL race in kill -9 restart test (new)
```

تم التحقق بـ `git merge-base --is-ancestor`: الـintegration branch `c8be100` (#562) تحتوي heads هذه الـPRs:
#539 #545 #546 #547 #550–#557 #559–#561 #564–#568.
**لا تحتوي** #540–#544 و#569–#573.

## COMPLETED (هذه الجلسة)

| العمل | Commit / PR | دليل | الحالة |
|---|---|---|---|
| مراجعة #572: إغلاق ثغرتين fail-open في `inspect_run`، الأولى decompose parent بلا sub-tasks، والثانية `ledger_summary` بلا `chain_ok` | `7bbf73b` على `fix/simple-plan-verification` + [تعليق](https://github.com/vxxxvy/All-hand/pull/572#issuecomment-7763543164) | local: 47 passed | PARTIAL، ينتظر CI |
| مراجعة #573: `spec_sha` لم يكن يغطي `side_effect/remote_name/server/tier/roles` (HIGH) | `a42f175` على `fix/registry-spec-pinning` + [تعليق](https://github.com/vxxxvy/All-hand/pull/573#issuecomment-7763543661) | local: 84 passed | PARTIAL، ينتظر CI |
| إصلاح race في `test_tg_restart_process.py:218`، وهو سبب فشل `test` في #570 | #574 (`cbbf739`) | run `49743624815`: 1 failed / 5548 passed، وlocal: 11 passed | PARTIAL، ينتظر CI |
| إعادة تشغيل job `test` الفاشل في #570 | run `49743624815` attempt 2 | السبب موثق أعلاه | جارٍ |

## CI (أعيد جلبه)

| PR | Head | Run | النتيجة |
|---|---|---|---|
| #572 | `9c54ee0` | `49738264030` | test success (قبل `7bbf73b`) |
| #573 | `3b8012e` | `49741919818` | test success (قبل `a42f175`) |
| #570 | `b652424` | `49743624815` | test **failure** (flaky، انظر #574)، وsupply-chain **failure** (490 blocking) |
| #571 | `ee44f70` | `49744222432` / `49744222417` | test, trixie-python, noble-rootfs success، وsupply-chain **failure** (476 blocking) |
| #567 | `d97ebbe` | `49733985567` | test success، وsupply-chain failure |
| #568 | `7e952db` | `49734396864` | test وevidence-attest success، وsupply-chain failure |
| #562 | `c8be100` | `49734423088` | test وoffsite وevidence-attest success، وsupply-chain **failure (104 blocking)** |
| #558 | `42e2e60` | `49740341181` | test success |

## FINDINGS

### S1: supply-chain على الـintegration SHA (`c8be100`، run `49734423088`)

104 blocking، **وكلها في صور طرف ثالث**. كل صورة يبنيها AGOS فيها 0 blocking:

| Target | Blocking | كيف يُستخدم |
|---|---|---|
| `pgvector/pgvector:pg17@sha256:5b07d56d…` | 44 (4 Critical) | `deploy/restore-check.sh:15`، `tests/integration/offsite_roundtrip.sh:15`، والإنتاج **UNVERIFIED** |
| `python:3.12-slim@sha256:5b5fe805…` | 31 | base لـ`Dockerfile` و`sandbox_worker/Dockerfile`، **ويُشغَّل مباشرةً** كـ`DEFAULT_IMAGE` في `app/toolsmith.py:53` |
| `hashicorp/vault:2.2.2@sha256:dfa48c2f…` | 27 | service في `.github/workflows/ci.yml:101` |
| `ubuntu:noble@sha256:168a88cc…` | 2 | base لـ`browser_worker/Dockerfile:8` فقط |
| all-hand, agos-sandbox, agos-browser, agos-offsite, silo, sftp:alpine | 0 | final built images |

**الاستنتاج:** إصلاح الصور النهائية اكتمل على الـintegration SHA. ما بقي مسألة تصنيف وقرار، لا مسألة remediation في صورنا:

1. `python:3.12-slim` **ليس base فقط**، فالـtoolsmith يشغّله كما هو. الحل التقني الذي لا يحتاج استثناءً هو أن يشير `DEFAULT_IMAGE` إلى صورة مبنية من snapshot (مثل agos-sandbox)، وبعدها يصبح base فقط. هذا تغيير في صورة runtime، **فيحتاج موافقة المالك**.
2. `pgvector` وVault الرسميان يُستخدمان كما هما. #570 (V2 source-build) قلّل Vault إلى 2 blocking في V2 مقابل 12 في V1 على stack أقصر، ولم يُقس بعد على الـintegration SHA.
3. فصل base images عن final images في الـgate تطلبه المادة 4 من التفويض. لكن تغيير كيفية احتساب الـgate يُعدّ تغييرًا في policy، **فيحتاج موافقة المالك**. لم يُعدَّل أي threshold أو target.

### S2: #570 و#571 يقيسان stack ناقصًا

جدولا الـgate في #570 (490) و#571 (476) ما زالا يحتويان `atmoz/sftp` (112) و`pgsty/minio:latest` (113) و`agos-offsite` (108)، لأن الـbase `ci/supply-chain-evidence` لا تحتوي stack الـoffsite (#554–#560). هذه الأرقام **لا تقارَن** بـ104 في #562.

### R-572 وR-573: مراجعة الـdiffs
مفصلة في التعليقين المرتبطين أعلاه. R3 في #572 (final verdict بلا chain) LOW ومفتوح.

### Architecture audit F1–F12

| ID | Severity | الحالة بعد هذه الجلسة |
|---|---|---|
| F1 | BLOCKER | #572 + `7bbf73b`، PARTIAL (Draft، ينتظر CI) |
| F2 | HIGH | مفتوح، UNVERIFIED على الكود الحالي |
| F3 | HIGH | مفتوح |
| F4 | HIGH | مفتوح |
| F5 | HIGH | #573 + `a42f175`، PARTIAL |
| F6–F11 | MEDIUM–HIGH | مفتوحة، ولم يُعَد التحقق منها في هذه الجلسة |
| F12 | MEDIUM | #540/#541 مفتوحان، ولم يختبرا كسلسلة |

## UNVERIFIED

- Required checks على main، والدليل المطلوب إعداد branch protection من المالك.
- digest صورة pgvector في الإنتاج. يُطلب من المشغل تنفيذ الأمرين في التفويض (§5)، بدون أي secrets.
- استخدام Vault في الإنتاج، فلا يوجد compose في المستودع يحدده.
- CI على `7bbf73b` و`a42f175` و#574.

## DECISIONS REQUIRED (المالك فقط)

| # | القرار | الأثر | البدائل |
|---|---|---|---|
| D1 | تفعيل `supply-chain` كـrequired check على main، أو تأكيد إعداده الحالي | شرط READY رقم 13 | لا بديل، فبدونه لا READY |
| D2 (حُسم 2026-12-18: agos-toolsmith) | هل يُقبل تبديل `toolsmith.DEFAULT_IMAGE` من صورة Python 3.12-slim الرسمية إلى صورة snapshot مبنية؟ | يزيل 31 blocking من مسار runtime حي | (أ) التبديل، (ب) إبقاؤه حتى يصدر Docker Official digest مُصلَح |
| D3 | هل يُقبل أن يعامل الـgate الـbase images التي لا تُشغَّل مباشرة كـ"informational" إذا كانت الصورة النهائية المبنية منها 0 blocking؟ | يفصل base عن final كما تطلب المادة 4، ويُعدّ تغيير policy | (أ) الموافقة مع بقاء الهدف في الفحص والتقرير، (ب) إبقاؤها blocking |
| D4 | pgvector: البناء من المصدر، أو انتظار digest رسمي مُصلَح | 44 blocking، صورة قاعدة البيانات | يحتاج أولًا دليل digest الإنتاج |

## NEXT 10 ACTIONS

| # | الأولوية | الإجراء | المخرج | معيار القبول |
|---|---|---|---|---|
| 1 | P0 | متابعة CI على `7bbf73b` و`a42f175` و#574 | runs خضراء | `test` success على الـhead نفسه |
| 2 | P0 | F2: Receipt مركزي في Tool Contract/Execution، وfail-closed عند غياب ledger | PR | اختبار لكل مسار: success/fail/deny/timeout/pending/in-doubt |
| 3 | P0 | F3: توحيد `_run_kind` في `app/admin.py` عبر contract + effects ledger | PR | لا تنفيذ لأي side effect خارج `execute_approved`، مع اختبار idempotency |
| 4 | P0 | F4: readiness gate للديمومة، وتعليق الـrun عند فشل الحفظ المتكرر | PR | اختبار crash/restart/resume بلا Supabase |
| 5 | P1 | إعادة بناء integration SHA يشمل #570 فوق #562 | run supply-chain | جدول واحد مربوط بالـdigests |
| 6 | P1 | F6–F11: إعادة التحقق على main وتحديث #569 | audit مُحدَّث | file:line لكل finding |
| 7 | P1 | #540/#541 كسلسلة: DNS rebinding وIPv6 وCONNECT/SNI | تقرير اختبار | كل bypass مرفوض |
| 8 | P2 | manifests فعلية للمكونات الموجودة في runtime (L0–L2) | `manifests/*.yaml` | تحقق `app/oss_manifest.py` + أدلة |
| 9 | P2 | أول E2E حقيقي: تقرير Markdown عربي بمصادر، مع receipts وhash | سيناريو + artifacts | المعيار 1 في §10 |
| 10 | — | تحديث `README.md` ليطابق القدرات الفعلية | PR docs | لا ادعاء بلا مسار ملف |

## MERGE/RELEASE

لا توصية بدمج أي PR في هذه اللحظة. #572 و#573 Draft وينتظران CI على الـheads الجديدة. #574 test-only ومرشح للدمج بعد نجاح CI عليه ومراجعة diff.
