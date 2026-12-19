# AGOS — Baseline الجاهزية (المرحلة صفر)

**الحالة الإجمالية: `NOT_READY`**. يوجد blockers مثبتة (القسمان 4 و12). هذا المستند لا يغيّر أي سلوك، ولا يمنح أي موافقة، ولا يفعّل أي استثناء.

## 0. سجل الحالة الحي (يُحدَّث مع كل تغيير؛ الأحدث أولًا)

| التاريخ | البند | الحالة | الدليل / المرجع |
|---|---|---|---|
| 2026-12-16 | التوجيه التنفيذي الشامل: الاحتفاظ بالأدلة، ودراسة PMA، والبدائل، والسجل لكل finding | **`NOT_READY`** | القسم 13. artifact الأدلة يعمل (run 49678184244). PMA 5.4.2 ينهار تحت seccomp الافتراضي، بينما 5.2.1 يعمل. 104 blocking، كلها في صور registry |
| 2026-12-16 | المراجعة الثالثة: gawk 5.4.2 من المصدر، snapshot، وإعادة التكديس | **`NOT_READY`** (agos-sandbox: `PARTIALLY_READY`) | القسم 12. كل الصور المبنية هنا 0 blocking في قياس #562 (run 49643118683). المتبقي 104 في صور registry لا يوجد لها digest أحدث. pgvector ما زال `UNVERIFIED` |
| 2026-12-15 | مراجعة المالك (REQUEST_CHANGES) | **`NOT_READY`** | عولجت النتائج في #551 و#559 و#560 و#561 دون دمج أو استثناءات. القسم 10 |
| 2026-12-15 | المراجعة الثانية: provenance في #551، وتصحيح عدد mutations، وسبب غياب supply-chain على #558 | **`NOT_READY`** | القسم 11. ubuntu:noble ينتظر upstream، وgawk ينتظر قرار المالك، وpgvector ينتظر دليل الإنتاج |
| 2026-12-15 | الحالة الإجمالية (بعد PRs الصور #550–#557) | **`NOT_READY`** | `supply-chain` لا يزال FAIL على كل PR. انظر القسم 9. لم يُدمج أي PR من #550–#557 |
| 2026-12-15 | Playwright + agos-browser (#551→#552→#553) | **FIXED في CI، غير مدموج** | playwright 2770 → 0، وagos-browser 2793 → 0 (run 49544017243، SHA `584f871d`). E2E بمتصفح Chromium 160 حقيقي داخل الحاوية: 2 passed |
| 2026-12-15 | sftp / minio / offsite (#554→#555→#556) | **FIXED في CI، غير مدموج (offsite: 2 متبقية)** | sftp 112 → 0، وminio 106 → 0 (pgsty/silo)، وagos-offsite 103 → 2 (age يستخدم x/crypto v0.55.0). `offsite-backup` = pass |
| 2026-12-15 | agos-sandbox (#557) | **PARTIAL** | 36 → 33: الـ31 الموروثة من python-slim، و2 gawk Critical من نوع wont-fix (قرار المالك) |
| 2026-12-15 | python-slim / all-hand / pgvector / Vault | **`NOT_READY`** | 31 / 31 / 44 / 27. الـdigest الحالي هو الأحدث لكل منها، وننتظر إعادة بناء upstream. دليل digest pgvector الإنتاجي لا يزال مطلوبًا |
| 2026-12-15 | الحالة الإجمالية | **`NOT_READY`** | ثغرات صور لا تزال blocking (6204 في CI على #545)، ولا استثناءات معتمدة من المالك |
| 2026-12-15 | الوصول إلى GitHub | **مفتوح** | وافق مالك المؤسسة على تطبيق OAuth، فدُفعت الفروع وفُتحت PRs #545–#549 |
| 2026-12-15 | سياسة Actions في `vxxxvy` | **FIXED، مدموج** | المؤسسة تشترط pin كل Action بـSHA كامل، وكان كل run يفشل عند "Set up job". #549 دُمج (`3ff09a74`)، و`test` (الفحص المطلوب) أخضر |
| 2026-12-15 | PRs #545–#547 في CI | **`supply-chain` = FAIL (متوقع)** | البوابة تعمل end-to-end في CI: تُبنى الصور الأربع وتُفحص، ثم 6204 blocking (run 49531373137). تصحيح context بناء agos-offsite (`deploy`)، و`image_inventory` يتحقق الآن من وجود مصادر COPY. لا دمج قبل معالجة الصور |
| 2026-12-15 | 5.1/5.2 PR-B + PR-C (`fix/image-gate-sbom`، فوق #539) | **FIXED محليًا، UNVERIFIED في CI** | `app/image_inventory.py` (JSON/TOML/YAML بـparser، بلا استبعاد `tests`)، SBOM لكل صورة (syft) + `grype sbom:` + ربط digest، والصور النهائية الأربع تُبنى وتُفحص. 43 اختبار inventory + اختبارات binding |
| 2026-12-15 | 5.8 PR-I (`fix/vuln-exceptions-strict`) | **FIXED محليًا، UNVERIFIED في CI** | 13 حقلًا إلزاميًا، target بـdigest كامل، scope، `approval_ref`، رفض الأهداف العامة. 9/9 mutations اكتُشفت. ملف الاستثناءات فارغ |
| 2026-12-15 | 5.5 Vault (`fix/vault-2.2.2`) | **PARTIAL** | الـdigest القديم كان Vault **1.21.4** (156 blocking، 1 KEV). الجديد 2.2.2: 27 blocking (21 Alpine + 6 Go)، 0 KEV. Transit حقيقي: 129 passed/4 skipped. `docs/security/VAULT_FINDINGS.md`. ثغرات Go تبقى blockers |
| 2026-12-15 | 5.6 pgvector | **`NOT_READY`** | لا manifest إنتاجي. مطلوب من المالك مصدر دليل إنتاجي واحد |
| 2026-12-15 | فرق عدد الاختبارات CI/محلي | **مفسَّر (5366 من 5367)** | انظر 3.1 |
| 2026-12-15 | Egress #541 | **غير مدموج** | stacked على #540، ولا صلاحية push/merge. دليل CI على `c3837afd` فقط |
| 2026-12-15 | 5.3 / 5.7 | **NOT_REPRODUCED** | لا إصلاح مصطنع |
| 2026-12-15 | gate محلي ببيانات حقيقية (DB 2026-12-15T06:25Z) | **FAIL** | 3129 blocking على 6 صور registry (playwright وحده 2770) |
| 2026-12-15 | الاختبارات الكاملة محليًا على `07b8bc95` | 5182 passed / 51 skipped / 2 failed (بيئي) | الفشلان سببهما تشغيل pytest بمسار Python نسبي (`sys.executable` نسبي، والتطبيق يرفض الأوامر غير المطلقة عن قصد). إعادة التشغيل بمسار مطلق: 44/44 passed |

## 1. الهوية والنطاق

| البند | القيمة |
|---|---|
| المستودع | `reeveero-tech/All-hand` (يُعاد توجيهه حاليًا إلى `vxxxvy/All-hand`، عام) |
| الفرع الأساسي | `main` |
| HEAD المفحوص | `a485a69a8ddac02391108e0685c84612d66e7845` (Merge #538، 2026-12-13). HEAD الحالي لـmain هو `32c94377b722e849b065df12f5f3333a4dc51529` (انظر 13.1) |
| تاريخ الفحص | 2026-12-15 |
| working tree | نظيف (`git status --short` فارغ) |
| عدد الفروع البعيدة | 506 |
| owner-approval.json | غير موجود في أي ref مفحوص (يُشار إلى مساره فقط في `app/env_readiness.py` على #542) |

## 2. الـPRs المفتوحة وقت الـBaseline الأول (2026-12-15؛ للحالة الحية انظر 13.1. لاحقًا دُمج #549 وأُغلق #563)

| PR | head SHA | base | CI على head | ملاحظة |
|---|---|---|---|---|
| #539 SBOM + vuln gate | `b30397db` | main | `test`=SUCCESS، `supply-chain`=**FAILURE** (run 49091957312) | الفحص يعمل على merge ref `3d948001`، لا على head |
| #540 egress CONNECT proxy | `d78282c2` | main | `test`=SUCCESS | |
| #541 netns + nftables | `c3837afd` | egress/proxy | `test`=SUCCESS، `egress-netns`=SUCCESS (run 49091978065، 97 passed مع `AGOS_REQUIRE_NETNS=1`) | stacked على #540 |
| #542 readiness gates A–H | `e8cf1d0c` | main | `test`=SUCCESS | الحكم الذاتي: `ENVIRONMENT_NOT_READY` |
| #543 controller → worker | `4dfb7d18` | readiness/gates | `test`=SUCCESS | stacked على #542 |
| #544 bundle backup | `42c6f052` | main | `test`=SUCCESS | |

## 3. الاختبارات المنفذة

| البيئة | commit | الأمر | النتيجة |
|---|---|---|---|
| CI `test` (ubuntu-latest، Python 3.12) | main `a485a69a` | pytest (run 49087779150) | 5312 passed / 8 skipped / 0 failed |
| CI `test` | #539 merge ref | run 49091957312 | 5359 passed / 8 skipped |
| CI `supply-chain` | #539 merge ref | run 49091957312 | **FAIL**: 2998 blocking finding |
| محلي (sandbox، Python 3.12.15، بلا Docker/Postgres/Vault/gitleaks) | #539 `b30397db` | `python -m pytest -q -rs -p no:cacheprovider` | 5088 passed / 51 skipped / exit 0 / 416s |

أسباب الـskips (محلي): Postgres/PostgREST غير متاح (20)، gitleaks غير متاح (11)، rclone/age غير متاح (11)، Vault حقيقي (4)، playwright (2)، Docker (2)، شبكة (3). أسباب الـ8 skips في CI: Docker E2E (1)، شبكة (3)، Vault حقيقي (4). **هذه skips ليست نجاحًا**: Vault الحقيقي وDocker E2E والشبكة `UNVERIFIED`.

### 3.1 فرق العدد بين CI والمحلي (محلَّل، 2026-12-15)

مقارنة `pytest --collect-only` على #539 (`b30397db`):

| الحالة | المجمَّع |
|---|---|
| محلي بلا متغيرات CI | 5129 |
| + `AGOS_TEST_VAULT_ADDR/ROOT_TOKEN` (Vault حقيقي): parametrize إضافي في `test_key_authority.py` (+35) و`test_anchor.py` (+27) | 5191 |
| + Postgres/PostgREST وplaywright متاحة (plugin جمع فقط يُوهم بوجودها): الملفات التي تتخطى على مستوى الـmodule تُجمع كاملة (`test_key_inventory_postgres` +90، `test_tg_state_postgres` +22، `test_memory_idempotency_postgres` +21، `test_memory_hybrid_postgres` +13، `test_run_effects_postgres` +11، `test_backup_restore_postgres` +8، `test_pg_stack_settle` +3، `browser/test_ui_smoke` +5، `integration/test_browser_sessions_live` +2) | 5366 |
| CI run 49091957312 | 5367 (5359 + 8) |

السبب: `pytest.skip(allow_module_level=True)` يحسب الملف كله skip واحدًا محليًا، بينما يُجمع كل اختباره في CI. الفرق المتبقي **1 اختبار `UNVERIFIED`**، لأن مخرجات `pytest -q` في CI لا تسرد الأسماء. التوصية: إضافة `--junitxml` كـartifact في CI لمقارنة الأسماء.

غير منفذ محليًا: بناء صور Docker، فحص Grype/Syft، اختبارات Postgres وVault. لا يوجد Docker في بيئة الفحص.

## 4. إعادة التحقق من Findings السابقة

| ID | الخطورة | الحالة | الدليل |
|---|---|---|---|
| 5.1 تصنيف base/final في scan-targets | BLOCKER | **CONFIRMED** (جزئيًا) | انظر 4.1 |
| 5.2 امتدادات الملفات في فحص المراجع | HIGH | **CONFIRMED** | `tests/test_vuln_gate.py:202-203` على #539؛ mutation في 4.2 |
| 5.3 `generators/regen_d2.py` و`/tmp/ev7` | HIGH | **NOT_REPRODUCED** | الملف والمسار غير موجودين في أي ref: `git log --all -S'regen_d2'` و`-S'/tmp/ev7'` بلا نتائج. قائمة D2 نفسها غير موجودة في المستودع، فأي ادعاء عنها `UNVERIFIED` |
| 5.4 CI عبر Python/Docker | BLOCKER/HIGH | **PARTIAL / UNVERIFIED** | CI يستخدم Python 3.12 فقط (لا matrix). يبني CI الصور (`ci.yml:119-127`) ويشغّل smoke داخل `all-hand` فقط. Vault الحقيقي وDocker E2E متخطاة |
| 5.5 Vault: فصل Alpine عن Go | HIGH | **CONFIRMED، الأرقام السابقة NOT_REPRODUCED** | الرقم السابق (27 = 21 Alpine + 6 Go) لا يطابق: run 49091957312 يعطي على `hashicorp/vault@sha256:4e33b126…` 17 Critical / 137 High / 141 blocking. الإصدار "2.2.2" غير مثبت في المستودع (digest بلا tag). البوابة لا تفصل OS عن Go modules |
| 5.6 pgvector production digest | BLOCKER | **CONFIRMED → `NOT_READY`** | لا يوجد deployment/compose manifest في المستودع. الـdigest `5b07d56d…` موجود فقط في `deploy/restore-check.sh:15` و`tests/integration/offsite_roundtrip.sh:15`. `deploy/BACKUPS.md:20` يعرض `pgvector/pgvector:pg17` بلا digest. لا دليل إنتاجي |
| 5.7 `git push --no-verify` | — | **NOT_REPRODUCED** | `git log --all -S'no-verify'` بلا نتائج. لا توجد hooks معرّفة في المستودع أصلًا (لا `.pre-commit-config`، ولا `core.hooksPath`)، فشرط "hook failure يمنع push" غير قابل للتطبيق حاليًا |
| 5.8 الاستثناءات | HIGH | **CONFIRMED** (ثغرات في البوابة) | انظر 4.3 |

### 4.1 تصنيف الصور (على #539)

| الصورة | المستهلك الفعلي | التصنيف | مغطاة؟ |
|---|---|---|---|
| `python:3.12-slim@5b5fe805…` | `Dockerfile:1`، `sandbox_worker/Dockerfile:1` | base لصور نهائية (+ تُفحص مستقلة) | نعم |
| `alpine:3.22@49340b34…` | `deploy/offsite/Dockerfile:3` | base | نعم، لكن **الصورة النهائية offsite لا تُبنى ولا تُفحص** في supply-chain |
| `mcr.microsoft.com/playwright/python:v1.49.1-noble@42e251ec…` | `browser_worker/Dockerfile:2` | base | نعم، لكن **`agos-browser` النهائية لا تُفحص** (`built_images` = all-hand وagos-sandbox فقط) |
| `pgvector/pgvector:pg17@5b07d56d…` | `deploy/restore-check.sh`، اختبار offsite | تُستخدم مباشرة | نعم |
| `hashicorp/vault@4e33b126…` | `ci.yml:101` (CI فقط) | تُستخدم مباشرة، CI-only | نعم |
| `pgsty/minio:latest@b6bfe723…` | `tests/integration/offsite_roundtrip.sh:14` (workflow `offsite-backup`) | تُستخدم مباشرة | **لا: خارج scan-targets** لأن الاختبار يستبعد مجلد `tests` |

ثغرات إضافية مثبتة:
- لا SBOM لكل صورة. SBOM الوحيد هو `source.cdx.json`. الصور تُفحص مباشرة بـ`grype registry:` (`ci.yml:181`)، فالقرار ليس SBOM-based.
- `app/vuln_gate.py` لا يتحقق من أن تقرير Grype يخص الـdigest المعلن في `--target`. تبديل التقرير لا يُكتشف.
- لا اختبار لهدف فحص يتيم، ولا لحذف هدف ما زال مستخدمًا.

### 4.2 Mutation evidence لـ5.2 (محلي، worktree منفصل على #539، أُعيد إلى الأصل بعدها)

| التعديل | نتيجة `test_every_pinned_image_is_a_scan_target` | المتوقع |
|---|---|---|
| إضافة `cfg/x.json` و`cfg/x.toml` بمرجع digest غير مسجل | **passed** | fail |
| إلحاق مرجع غير مسجل بـ`tests/integration/offsite_roundtrip.sh` | **passed** | fail |
| إلحاق مرجع غير مسجل بـ`deploy/restore-check.sh` (control) | failed | fail |

### 4.3 الاستثناءات (#539)

- `security/vuln-exceptions.json`: `"exceptions": []`. لا يوجد ملف مقترحات `PENDING-OWNER`.
- `_matches` (`app/vuln_gate.py:128-134`): `target` قد يكون `None` أو `"image"`، فيصبح الاستثناء **عامًا لكل الصور**. و`version` اختياري.
- لا حقول إلزامية لـimage digest وscope وcompensating controls وreview date.
- "الموافقة" هي `approved_by` نصي ضمن `vuln-approvers.json`، بلا توقيع. الحماية تعتمد على CODEOWNERS وbranch protection، وهذا غير قابل للتحقق من دون قراءة الإعدادات، وهو ما لم يُفعل.

## 5. Runner وegress

- على `main`: لا enforcement لـegress.
- على #541 (غير مدموج): job `egress-netns` شغّل 97 اختبارًا بنجاح على GitHub-hosted runner مع `AGOS_REQUIRE_NETNS=1` (الـskip يتحول إلى فشل). يشمل ذلك TCP المباشر وDNS/UDP وIPv6 وroot داخل الـnamespace وتعطل الـproxy. هذا دليل CI على SHA `c3837afd` فقط، ولم تُعَد مراجعته على HEAD نهائي.
- لا يوجد self-hosted runner مثبت، فالحالة `UNVERIFIED` (`gates.json` على #542).

## 6. SHA-256 للملفات المرجعية (#539 `b30397db`)

```
f7f1ed7cd0377efd960e4e6a967a56df54fad34c5fc3eefc6d17ae228ae16773  security/scan-targets.json
060d89427bfd7d45435e1d5a0c9bf9f01a02f122a5cab3c92a994941e1c6a9ce  security/vuln-exceptions.json
534ef211df92d19754a81dd4b3ecb3c452c3c992e1c1a7aa86713d7cb83ee7cb  security/vuln-approvers.json
b56fb779ddbe4d88477193b07b9644f50a7f52e7e299a13f0bf95132ba5bab3f  app/vuln_gate.py
e35e38f4317293ad4fdace7cf610dc7eced6377c67588faa0e8bfa1b3b80e175  tests/test_vuln_gate.py
c99d2071637d2851ff4377867508aad12bc01f74c710d10a01d223c520af21c3  .github/workflows/ci.yml
a3e1e28e62c75ac058e2c3a32fc4f65113d358bbe2262e56cd5421fdef2afd15  Dockerfile
a9f2a31570e66fc15cfc791b045958b689f8af23b8e55039ddcdee8dfd0ebbbe  sandbox_worker/Dockerfile
9237b3d9b432715ca980b1afbff3ed094870b6846a5d7169cc1b08753ccd3f3e  browser_worker/Dockerfile
632fa17f75aad43aed7b61b6a525ea4fbae53d6e850c84163cb9d58c96a26362  deploy/offsite/Dockerfile
```

## 7. خطة الإصلاح المقترحة (بعد مراجعة هذا Baseline)

كل الإصلاحات المتعلقة بالصور تعتمد على #539، فتُبنى فوقه (stacked) بدل فتح PRs مكررة:

1. **PR-B** (فوق #539): إدراج MinIO، وفحص `agos-browser` وoffsite كصور نهائية، وSBOM لكل صورة بـsyft، وفحص `grype sbom:`، وربط digest التقرير بالـtarget في `vuln_gate`، واختبارات orphan/حذف/تبديل digest.
2. **PR-C** (فوق #539): فحص JSON/TOML بـparser، وإزالة استبعاد `tests/integration`، وmutation tests لكل صيغة.
3. **PR-I** (فوق #539): منع الاستثناءات العامة، وجعل image digest وscope وcompensating controls وreview date إلزامية، واختبارات رفض.
4. **PR-F**: تقرير تصنيف Vault (OS مقابل Go). Go findings تبقى blockers. أي صورة مشتقة تكون CI-only مقترحة فقط.
5. **PR-G**: إبقاء pgvector `NOT_READY` لحين توفير دليل إنتاجي من المالك.
6. **PR-E**: توضيح matrix Python، وتوثيق فرق عدد الاختبارات.
7. 5.3 و5.7: لا إصلاح لأن المشكلة غير موجودة. يبقى قرار المالك بشأن إضافة hooks.

## 8. بيان الصلاحيات

لم يتم merge أو deploy أو release. لم تُغيّر إعدادات GitHub أو branch protection أو OAuth أو visibility. لم يُنشأ أو يُعدّل `owner-approval.json`. لم يُفعّل أي استثناء. لم يُستورد أو يُشغّل أي OSS.

## 9. إصلاح الصور: أدلة CI على SHA النهائي لكل PR (2026-12-15)

البوابة لم تُخفَّف. لا استثناءات (ملف الاستثناءات فارغ)، ولم تُستبعد أي صورة أو ملف من الفحص. كل صورة مثبتة بـdigest كامل. الرقم في الجدول هو عمود `blocking` من ملخص `supply-chain`، وهو Critical/High قابلة للإصلاح أو KEV، بعد دمج التكرار حسب (id، الحزمة).

### 9.1 الـPRs

| PR | الفرع / SHA النهائي | base | `test` | `supply-chain` | أخرى |
|---|---|---|---|---|---|
| #550 Docker E2E للمتصفح | `ci/browser-container-e2e` `be386e1c` | #547 | pass | fail (متوقع) | |
| #551 بوابة fail-closed للمتصفحات غير المفهرسة في Syft | `fix/gate-uncataloged-browsers` `73d5d8a6` | #550 | pass | fail (متوقع) | |
| #552 Playwright 1.66.0 | `fix/playwright-1.66` `fd85d58e` | #551 | pass (5468، E2E 2 passed) | fail | run 49544011831 |
| #553 fastapi/uvicorn في browser-worker | `fix/browser-worker-fastapi` `584f871d` | #552 | pass (5468، E2E 2 passed) | fail | run 49544017243 |
| #554 sftp alpine | `fix/sftp-alpine` `6a76c817` | #547 | pass (5459) | fail | offsite-backup pass، run 49540094546 |
| #555 pgsty/silo بدل pgsty/minio | `fix/minio-silo` `f66740a0` | #554 | pass (5459) | fail | offsite-backup pass، run 49540370760 |
| #556 alpine 3.25 لـoffsite | `fix/offsite-alpine-3.25` `e172004d` | #555 | pass | fail | offsite-backup pass (21 passed) |
| #557 fastapi/uvicorn في sandbox | `fix/sandbox-fastapi` `d8d61c5b` | #547 | pass | fail | |

### 9.2 قبل/بعد (blocking)

| الهدف | قبل (#550) | بعد | PR | ما يبقى |
|---|---|---|---|---|
| playwright base | 2770 (C665/H2112، 2757 ID فريد، 23 حزمة، 13 KEV) | **0** (`v1.66.0-noble@sha256:3bf4f79e…`) | #552 | 7 High بلا إصلاح (CPEs قديمة لـfirefox، وgstreamer CVE-2025-3887) |
| agos-browser | 2793 | 3 على #552، ثم **0** على #553 | #552، #553 | الـ3 هي starlette 0.41.3 (GHSA-7f5h-v6xp-fcq8 وGHSA-82w8-qh3p-5jfq وGHSA-wqp7-x3pw-xc5r)، أُصلحت بـstarlette 1.10.0 |
| atmoz/sftp | 112 | **0** (`alpine@sha256:a4d5c4c5…`) | #554 | 9 High بلا إصلاح |
| minio | 106 | **0** (`pgsty/silo:RELEASE.2026-12-07T07-00-00Z-distroless@sha256:f9785ef1…`) | #555 | لا شيء |
| alpine (أساس offsite) | 22 (3.22) | **0** (3.25 `@sha256:69447917…`) | #556 | 9 High بلا إصلاح (busybox) |
| agos-offsite | 103 | **2** | #556 | GO-2026-6354 وGO-2026-6355 في x/crypto v0.55.0 داخل age 1.4.0، والإصلاح في 0.56.0، ولا يوجد إصدار age يتضمنه |
| agos-sandbox | 36 | **33** | #557 | 31 من python-slim، و2 gawk Critical (CVE-2026-40468/-40469) بحالة wont-fix |
| python-slim / all-hand | 31 / 31 | بلا تغيير | — | الـdigest هو الأحدث. ننتظر إعادة بناء upstream (openssl، glibc) |
| pgvector pg17 | 44 | بلا تغيير | — | الوسم هو الأحدث. digest الإنتاج غير مثبت (`NOT_READY`) |
| vault 2.2.2 | 27 | بلا تغيير | — | 2.2.2 هو الأحدث |
| source | 0 | 0 | — | |

### 9.3 التحقق الوظيفي (ليس البناء فقط)

- E2E داخل حاوية agos-browser المبنية فعليًا (`--network none` للخدمة): 2 passed على 1.49.1 (#550)، ثم 2 passed على 1.66.0/Chromium 160 (#552 و#553).
- محليًا: `tests/integration/test_browser_sessions_live.py` نجح 2/2 على 1.49.1 و2/2 على 1.66.0. اختبارات المتصفح مع fastapi 0.165: 40 passed. sandbox server: 8/8 فحوصات موقعة قبل الترقية وبعدها.
- offsite roundtrip حقيقي (sftp + silo + age + restic): 21 passed، 0 failed.

### 9.4 فجوة Syft مع Chrome ≥153 (#551)

Syft لا يفهرس ثنائيات Chromium الحديثة ([anchore/syft#5600](https://github.com/anchore/syft/issues/5600)). بدون معالجة، كانت الصورة ستبدو نظيفة زورًا. لذلك تفشل البوابة (exit 2) عند وجود ثنائي متصفح غير مفهرس، إلا إذا مُرِّر `--component` بنتيجة `grype cpe:` للإصدار الفعلي المستخرج من الثنائي (`--version` مع `--network none`). في CI على #552 و#553 استُخرج `google:chrome 160.0.8195.19` لمسارَي chrome وchrome-headless-shell، وفُحص. اكتُشفت 4 من 4 mutations في هذه المرحلة. **المجموعة:** أول commit في #551 (`546da6b3`)، والاختبارات في `tests/test_vuln_gate.py`، والطفرات هي: تعطيل فحص الفجوة، وتعطيل كشف ثنائيات المتصفح، وتعطيل فحص المنتج في CPE، وإسقاط نتائج `--component`. هذه مجموعة مختلفة عن الـ6 في القسم 10 والـ10 في القسم 11، وليست عدًّا متعارضًا للمجموعة نفسها.

### 9.5 فشلات متقطعة سابقة (غير مرتبطة بهذه التغييرات، ولم تُخفَ)

- `tests/test_telegram.py:263 KeyError 'reply_markup'` (run 49540982202، على SHA سابق لـ#552)، ونجح عند إعادة التشغيل.
- `tests/test_key_inventory_postgres.py::test_without_007…[transit]` (#554)، ونجح عند إعادة التشغيل.
- #555: فشل البنية التحتية لأن مستودع apt packages.microsoft.com أعاد 403، ونجح عند إعادة التشغيل.

### 9.6 الصلاحيات

لم يُدمج أي PR من #550–#557. #548 و#549 دُمجا قبل تفويض "لا دمج". لم تُغيَّر branch protection أو إعدادات المؤسسة أو OAuth، ولم يُنشأ `owner-approval.json`.

## 10. معالجة ملاحظات مراجعة المالك (2026-12-15)

| الملاحظة | PR | الحالة | الدليل في CI على SHA النهائي |
|---|---|---|---|
| ربط إصدار Chrome بالدليل (HIGH) | #551 `9b2b1b06` | **FIXED في CI، غير مدموج** | `--component NAME=PATH=EVIDENCE=REPORT`. الدليل يُقرأ من حاوية واحدة للصورة بلا شبكة، ويشمل imageID وsha256 للملف الثنائي ومخرجات `--version` الخام. البوابة ترفض: صورة أخرى، أو sha256 يخالف SBOM (Syft مع `SYFT_FILE_METADATA_SELECTION=all`)، أو إصدار CPE يخالف الإصدار الذي تستخرجه البوابة بنفسها. أُزيل كل شرط على حدة فانكشف (6 من 6 mutations، كلها في `tests/test_vuln_gate.py`: 5 في commit `e7d20e7b`، وهي الإصدار وsha256 وimageID وغياب digest الملف والمسار، وواحدة في `9b2b1b06`، وهي عضوية image identity، وفشلت معها 3 اختبارات). أول تشغيل في CI رفض الدليل لأن Docker يبلّغ index digest بينما يسجّل Syft config digest، فصارت البوابة تقبل digests الصورة المربوطة في SBOM فقط. #552 و#553 بعدها: `test` pass (5485) |
| WebKit/FFmpeg غير متحقق منهما (HIGH) | #559 `1f85a471` | **FIXED في CI، غير مدموج** | agos-browser صار Chromium فقط فوق `ubuntu:noble@sha256:168a88cc…`، مع فحص في CI لغياب ffmpeg/MiniBrowser/firefox/headless-shell. agos-browser: 0 blocking، وHigh 0 (كانت 7)، وMedium 301 (كانت 2574). sha256 لـChrome مطابق لصورة Playwright (`eee6647f…`). E2E: 2 passed، و`test` pass (5485). **جديد:** `ubuntu:noble` هدف مستقل عليه 2 blocking (glibc CVE-2026-136270، الإصلاح 2.39-0ubuntu8.13 موجود في الأرشيف لا في الصورة). الصورة النهائية تحصل عليه عبر `apt-get upgrade` |
| age / x/crypto (BLOCKER) | #560 `a173451a` | **FIXED في CI، غير مدموج** | age v1.4.0 من المصدر، مع x/crypto v0.61.0 وGo 1.27.5 (`golang:1.27.5-alpine3.25@sha256:116c17d8…`، 0 blocking). agos-offsite: 2 → **0**. `offsite-backup` pass. اختبارات age نفسها نجحت محليًا (11 حزمة) |
| gawk (BLOCKER) | #561 `74decef6` | **`NOT_READY` (قرار المالك)** | توثيق فقط: `docs/security/SANDBOX_GAWK.md`، أربعة خيارات. لم يُحذف gawk ولم يُنشأ استثناء. agos-sandbox يبقى 33 |
| pgvector (BLOCKER) | — | **`NOT_READY`** | لا يزال دليل digest الإنتاج مطلوبًا من المالك |
| #558 | هذا PR | `test` pass | انظر القسم 11 لسبب غياب `supply-chain` |

ما يزال مانعًا في `supply-chain`: python-slim/all-hand 31، وagos-sandbox 33، وpgvector 44، وVault 27، وubuntu:noble 2. لم يُدمج أي PR.

## 11. معالجة المراجعة الثانية للمالك (2026-12-15)

| الملاحظة | PR | الحالة | الدليل |
|---|---|---|---|
| البوابة لا تتحقق من descriptor في Grype (HIGH) | #551 `635e7225` | **FIXED في CI، غير مدموج** | كل تقرير (source، وSBOM الصورة، والفحص المباشر، و`--component`) يجب أن يحمل `descriptor.name == grype` بالإصدار المثبت (`--scanner-version "$GRYPE_VERSION"`)، وقاعدة بيانات `valid` تطابق `schemaVersion` و`built` و`from` (الرابط مع checksum) من `grype db status -o json` لنفس الـjob (`--scanner-db`)، وإعدادات غير مُرشِّحة: `only-fixed` و`only-notfixed` false، و`ignore-wontfix` فارغ، بلا `exclude` ولا VEX، وقائمة `ignore` مطابقة (sha256 قانوني) للقائمة الافتراضية المقاسة لـ0.122.1 (`tests/fixtures/grype_0.122.1_default_ignore.json`، متطابقة في 33 تقريرًا محليًا). أُضيف `GRYPE_DB_AUTO_UPDATE=false` بعد `grype db update` واحد. الملخص (receipt) يربط تحت `commit`: الأمر المنفذ (`invocation`)، وبيانات الأداة، وsha256 لـdb-status، وsha256 لكل تقرير مع receipt لكل تقرير (نوع المصدر، والهدف، وtimestamp). **اختبار:** تقرير مصطنع بـCPE صحيح وmatches فارغة وبلا descriptor يُرفض (exit 2)، وكذلك DB قديمة. **Mutations:** أُزيل كل شرط من 10 على حدة (الاسم، والإصدار، وحقول DB، والإعدادات، وhash الـignore، والتطبيق على source/الصورة/المباشر/المكوّن، وإلزامية الوسيطين)، فانكشف كل واحد في `tests/test_vuln_gate.py` (10 من 10). أول تشغيل للطفرات كشف أن الطفرات الثلاث على source والصورة والفحص المباشر لم تُكتشف، فأُضيفت لها اختبارات CLI. **حدود:** هذا اتساق مع ماسح وقاعدة مثبتين في نفس الـjob، وليس توقيعًا تشفيريًا؛ من يستطيع تنفيذ كود داخل الـjob يستطيع التزوير. الحالة: `UNVERIFIED` كضمان ضد مهاجم داخل CI |
| قاعدة Ubuntu Noble عليها 2 blocking (BLOCKER) | #559 | **`NOT_READY`، ينتظر upstream** | Docker Hub (library/ubuntu، الوسم noble) في 2026-12-15 ما زال `sha256:168a88cc…` (آخر تحديث 2026-12-03)، أي أنه لا يوجد digest أحدث. لم تُغيَّر الصورة. سيُعاد الفحص عند صدور digest يحمل glibc 2.39-0ubuntu8.13 |
| gawk (BLOCKER) | #561 | **`NOT_READY`، قرار المالك** | لم يُحذف gawk، ولم يُستبدل بـmawk، ولم يُبنَ من المصدر. ينتظر قرارًا صريحًا من المالك |
| تعارض عدد الـmutations في #558 (HIGH) | #558 | **FIXED** | 4/4 (القسم 9.4) و6/6 (القسم 10) و10/10 (هذا القسم) هي ثلاث مجموعات مختلفة. حُدد لكل منها الملف والـcommit وقائمة الطفرات |
| غياب `supply-chain` على #558 | #558 | **مُفسَّر** | #558 base هو `main`، و`.github/workflows/ci.yml` في `main` فيه job واحد فقط هو `test`. job الـ`supply-chain` يأتي من سلسلة #545–#547 غير المدموجة، فلا يمكن أن يظهر على PR يستهدف `main` مباشرة. #558 توثيق فقط، ولا يغيّر صورًا |
| pgvector (BLOCKER) | — | **`NOT_READY`** | لا يزال دليل digest الإنتاج مطلوبًا (manifest أو compose أو `docker inspect`). لم يُخمَّن من ملفات الاختبار |

### 11.1 CI على SHA النهائية بعد إعادة التكديس

| PR | SHA | run | `test` | E2E | `supply-chain` | agos-browser C/H/M/L/blocking |
|---|---|---|---|---|---|---|
| #551 | `635e7225` | 49581227794 | 5506 passed | 2 passed | FAIL، exit 1 | 667/2133/5723/445/2793 (Playwright 1.49.1، كما قبل) |
| #552 | `d4aa45d2` | 49581252167 | 5506 passed | 2 passed | FAIL، exit 1 | 0/10/2577/53/3 |
| #553 | `b6074e3b` | 49581261260 | 5506 passed | 2 passed | FAIL، exit 1 | 0/7/2574/52/0 |
| #559 | `fb2886f3` | 49581265055 | 5506 passed | 2 passed | FAIL، exit 1 | 0/0/301/23/0 |

في الأربعة كان exit 1، أي نتائج مانعة حقيقية، وليس exit 2 (مدخلات مرفوضة). معنى ذلك أن تحقق provenance قبِل كل تقارير Grype الحقيقية في CI، بما فيها تقارير `--component` لـChrome، ولم يغيّر أي عدد مقارنة بالتشغيلات السابقة. على #559: ubuntu:noble 0/2/80/7/2، وpython-slim/all-hand 31، وagos-sandbox 36 (هذا الفرع لا يحتوي #557)، وpgvector 44، وVault 27، وwaived = 0 في كل الأهداف.

الحالة الإجمالية: **`NOT_READY`**. لم يُدمج أي PR.

## 12. معالجة المراجعة الثالثة للمالك (2026-12-15/16)

### 12.1 البنود

| التوجيه | PR | الحالة | الدليل |
|---|---|---|---|
| فحص الحزم في #563 يجب أن يفشل عند غياب الحزمة، مع اختبارات سلبية وmutations | #564 | **FIXED في CI، غير مدموج** | أُغلق #563 وحل محله #564. `sandbox_worker/deb_pin.sh require pkg=ver` يفشل إذا غابت الحزمة، أو لم تكن حالتها `installed`، أو اختلف الإصدار. 25 اختبارًا في `tests/test_deb_pin.py`، و11 من 11 mutations اكتُشفت |
| بناء Debian قابل لإعادة الإنتاج | #564 | **FIXED في CI** | `deb_pin sources trixie 20261215T000000Z` يكتب مصادر snapshot.debian.org فقط (debian وdebian-security)، ويرفض أي مصدر آخر أو timestamp أو codename خاطئًا. الإصدارات مثبتة: libc6/libc-bin `2.41-12+deb13u6`، وlibssl3t64/openssl/openssl-provider-legacy `3.5.10-1~deb13u1`. الاختبارات تتحقق من كل stage فيه `apt-get` |
| إعادة تكديس السلسلة الحقيقية، مع إبقاء #562 للقياس فقط | #557 و#561 و#564 و#565 | **تم** | سلسلة sandbox أُعيد بناؤها (rebase) فوق سلسلة browser: main ← … ← #559 ← #557 ← #561 ← #564 ← #565، وصار base #557 هو `fix/browser-chromium-only`. لم تقع تعارضات، ومحليًا 5260 passed. #562 مسودة قياس لا تُدمج |
| gawk 5.4.x مع اختبارات MinRX، دون حذفه أو استبداله بـmawk | #565 | **`PARTIALLY_READY`** | انظر 12.2 |
| فصل pgvector وطلب الدليل من المالك | — | **`UNVERIFIED`** | الخادم غير متاح: `[مضيف SSH محجوب]` يعيد Cloudflare 1033/530 (النفق متوقف)، وأعيدت المحاولة في 2026-12-15 بنفس النتيجة. لم يُستنتج أي digest من CI أو من ملفات الاختبار |
| Vault وUbuntu وPython بالتوازي، مع فحص كل base | — | **`NOT_READY`** (تصحيح: لا انتظار سلبي؛ البدائل الهندسية في 13.6) | لا يوجد digest أحدث في 2026-12-15: python:3.12-slim `5b5fe805…` (2026-11-28)، وubuntu:noble `168a88cc…` (2026-12-03)، وvault 2.2.2 `dfa48c2f…` (الأحدث). كل base يبقى هدف فحص مستقلًا |
| لا دمج ما دامت supply-chain تفشل | الكل | **ملتزم** | لم يُدمج أي PR |

### 12.2 gawk 5.4.2 (#565)

- **المصدر:** `gawk-5.4.2.tar.xz`، sha256 `b95e4909533b5f988c6b5e5539b3b3ddf76e7d7df02ca2e5b5b7d6f62db78e6a`. تحقق التوقيع محليًا بمفتاح Arnold Robbins `D1967C63788713177D861ED7DF597815937EC0D2` من GNU keyring.
- **البناء:** في stage منفصل على نفس digest الـpython-slim ونفس الـsnapshot، مع حزم `-dev` بإصدارات دقيقة و`SOURCE_DATE_EPOCH`.
- **الاختبارات:**
  - `make check` بمستخدم غير root أعطى ALL TESTS PASSED.
  - اختبار `pma` يعمل في خطوة CI مستقلة على الملف الثنائي المشحون، لأن Docker يمنع `personality(ADDR_NO_RANDOMIZE)` في البناء. النتيجة مع `seccomp=unconfined`: PASS.
  - **تصحيح (13.5):** مع ملف seccomp الافتراضي لا تكون الذاكرة الدائمة "غير متاحة" فقط، بل ينهار gawk 5.4.2 بـSIGSEGV (rc 139) عند إعادة استخدام الملف. أما Debian 5.2.1 فيعمل في نفس الظروف. هذا تراجع سلوكي، وليس قيدًا قديمًا.
- **الصورة النهائية:**
  - لا تحتوي حزمة gawk من Debian.
  - `/usr/bin/awk` يشير إلى gawk عبر alternatives (أولوية 10 فوق mawk 5)، و`/usr/bin/gawk` موجود.
- **التوافق:** 60 حالة، منها 17 حالة regex.
  - 5.4.2 مع MinRX مطابق لـ`GAWK_GNU_MATCHERS=1` في كل الحالات.
  - الفرق عن 5.2.1 حالتان مراجعتان فقط: `--csv` صار متاحًا، و`intdiv0-parse-time`.
  - تصحيح: `--csv` أُضيف في 5.3.0، وليس في 5.2.1.
- **البوابة:**
  - gawk غير المملوك لحزمة يُعد فجوة تحت CPE الاثنين `gnu:gawk` و`fossies:gawk`، لأن NVD يضع CVE-2026-40467/-40468/-40469/-40553 تحت `fossies`. فحص `gnu:gawk:5.2.1` وحده لا يجد شيئًا.
  - لكل CPE canary إلزامي: إصدار معروف الثغرات يجب أن يطابق ≥1 في نفس DB، وإلا exit 2.
  - الإصدار تستخرجه البوابة نفسها (`--parse-version`)، ولم يبقَ regex خاص بـChrome في CI.
  - mutations: 11 من 11 اكتُشفت.

### 12.3 CI على SHA النهائية

| الفرع / PR | SHA | run | `test` | `supply-chain` | all-hand | agos-sandbox | ملاحظة |
|---|---|---|---|---|---|---|---|
| #557 بعد إعادة التكديس | `5062d712` | 49633842516 | pass | FAIL، 511 | 31 | 33 | قبل snapshot |
| #561 | `ef6679ca` | 49633844066 | pass | FAIL، 511 | 31 | 33 | توثيق فقط |
| #564 | `b4db1ca6` | 49633856114 | pass | FAIL، 449 | **0** | **2** | الاثنتان gawk 5.2.1 (CVE-2026-40468/-40469) |
| #565 | `47f5ee1a` | 49639915210 | (أُرفق في PR) | FAIL، 447 | **0** | **0** | gawk sha256 `48d193c5…`، وcanaries مطابقة، وpma PASS |
| #562 (قياس كل السلاسل + main) | `d8ac2b39` | 49643118683 | 5548 passed، E2E 2 | FAIL، **104** | 0 | 0 | offsite-backup pass (49643118721) |

على #562 (`d8ac2b39`)، القيم blocking لكل هدف:

| الهدف | blocking |
|---|---|
| python:3.12-slim `5b5fe805…` | 31 |
| pgvector `5b07d56d…` | 44 |
| vault 2.2.2 `dfa48c2f…` | 27 |
| ubuntu:noble `168a88cc…` | 2 |
| all-hand `a84734eb…` | 0 |
| agos-sandbox `d972c94f…` | 0 |
| agos-browser `1dc5ac48…` | 0 |
| agos-offsite `aed39d44…` | 0 |
| playwright، وgolang، وalpine:3.25، وsilo، وsftp:alpine، وsource | 0 |

نفس sha256 لملف gawk ظهر في بناءين مستقلين (49639915210 و49643118683)، وهذا دليل على قابلية إعادة الإنتاج.

الحالة الإجمالية: **`NOT_READY`**. لم يُدمج أي PR، ولا توجد استثناءات.

## 13. التوجيه التنفيذي الشامل (2026-12-16)

### 13.1 الـBaseline الحي

- **main:** `32c94377b722e849b065df12f5f3333a4dc51529`. الحماية تشترط `test` فقط (strict، enforce_admins). `supply-chain` **ليس فحصًا مطلوبًا** (انظر 13.8).
- **لم يُدمج أي PR** منذ #549. #563 مغلق وحل محله #564. #562 مسودة قياس لا تُدمج.

| السلسلة | الترتيب (base ← head) |
|---|---|
| البوابة والصور | main ← #539 ← #545 ← #546 ← #547 ← #550 ← #551 ← #552 ← #553 ← #559 ← #557 ← #561 ← #564 ← #565 ← **#566** |
| offsite | #547 ← #554 ← #555 ← #556 ← #560 |
| egress | main ← #540 ← #541 |
| readiness / OSS | main ← #542 ← #543؛ main ← #544؛ main ← #558 (هذا المستند) |
| القياس | #562 = #566 + #560 + main (مسودة) |

### 13.2 مصفوفة CI على آخر SHA لكل PR

| PR | head | `test` | `supply-chain` | أخرى | run |
|---|---|---|---|---|---|
| #539 | `b30397db` | pass | FAIL | | 49091957312 |
| #540 | `d78282c2` | pass | — (قبل البوابة) | | 49090183529 |
| #541 | `c3837afd` | pass | — | egress-netns pass | 49091978065 |
| #542 / #543 / #544 | `e8cf1d0c` / `4dfb7d18` / `42c6f052` | pass | — | | 49090922670 / 49091056553 / 49090852540 |
| #545 / #546 / #547 | `761f5f9d` / `9ea26a3f` / `623be92c` | pass | FAIL | offsite pass (#545) | 49531373137 / 49531375782 / 49531375074 |
| #550 / #551 / #552 / #553 / #559 | `be386e1c` / `635e7225` / `d4aa45d2` / `b6074e3b` / `fb2886f3` | pass | FAIL | | 49537746008 / 49581227794 / 49581252167 / 49581261260 / 49581265055 |
| #554 / #555 / #556 / #560 | `6a76c817` / `f66740a0` / `e172004d` / `a173451a` | pass | FAIL | offsite pass | 49540094546 / 49540370760 / 49540767268 / 49557087855 |
| #557 / #561 / #564 / #565 | `5062d712` / `ef6679ca` / `b4db1ca6` / `47f5ee1a` | pass | FAIL (511 / 511 / 449 / 447) | | 49633842516 / 49633844066 / 49633856114 / 49639915210 |
| #566 | `f09273c5` | pass | FAIL | artifact الأدلة موجود | 49678183522 |
| **#562** | `f60e0081` (merge `7a091eda`) | **5549 passed / 8 skipped، E2E 2 passed** | **FAIL، 104** | offsite pass (49678184242) | **49678184244** |

تصنيف الفشل: كل FAIL في `supply-chain` على السلاسل سببه findings حقيقية في الصور، وليس عطلًا في البنية التحتية. الأرقام 511/449/447 تخص فروعًا لا تحتوي إصلاحات سلسلة offsite. لم يُسجَّل في هذه الجولة أي فشل متقطع.

### 13.3 الاحتفاظ بالأدلة (#566)

- **artifact لكل تشغيل:** `supply-chain-evidence-<sha>-run<run>-<attempt>`، يُحتفظ به 90 يومًا مع `if: always()`.
- **المحتوى:** المجلد كاملًا:
  - SBOM الخام (CycloneDX للمصدر، وsyft-json لكل صورة)؛
  - كل تقارير Grype (sbom، direct، component، canary)؛
  - أدلة المكونات، و`db-status.json`، و`summary.json` و`summary.md`، وسجلات البناء؛
  - `run-manifest.json`: commit (merge ref)، و`pr_head_sha`، وrun، وattempt، والوقت، وإصدارات الأدوات، وimage ids، وsha256 لكل ملف.
- **تحقق:** على run 49678184244، الـ82 ملفًا مطابقة لـmanifest (0 مفقود، 0 اختلاف)، وdigest الـartifact هو `sha256:264a318e…`.
- **خطر متبقٍّ:** هذا ليس توقيعًا. خطوة داخل نفس الـjob تستطيع تزوير الملفات قبل الرفع. لذلك الـjob لا يرى أي secret، وهذا مثبت باختبار.
- **قرار سابق عُكس صراحة:** اختبار "لا upload-artifact في supply-chain" استُبدل بتحققات إيجابية بناءً على التوجيه 5/9. المستودع عام، لذلك تقارير الثغرات قابلة للتنزيل علنًا، وهي تخص صورًا عامة.

### 13.4 السجل لكل finding

انظر `docs/readiness/FINDINGS_REGISTER.md`: 104 سجلًا، مولَّدة من artifact التشغيل 49678184244.

| الهدف | blocking | المكونات |
|---|---|---|
| python:3.12-slim `5b5fe805…` | 31 | glibc 2.41-12+deb13u5 (CVE-2026-136270 وCVE-2026-84243، على libc6 وlibc-bin = 4)، وOpenSSL 3.5.9-1~deb13u1 (9 CVE × 3 حزم = 27). الإصلاح deb13u6 و3.5.10-1~deb13u1 |
| pgvector pg17 `5b07d56d…` | 44 (4 Critical) | Go stdlib 1.24.6، وglibc deb13u5، وlibxml2 (wont-fix) |
| vault 2.2.2 `dfa48c2f…` | 27 | Alpine: busybox/busybox-binsh/ssl_client 1.37.0-r31 (CVE-2026-140044 = 3)، وOpenSSL 3.5.9-r0 (libssl3/libcrypto3، 9 CVE × 2 = 18). Go: apache/thrift v0.24.0 (5 CVE)، وconsul-template v0.42.2-… (CVE-2026-87993) |
| ubuntu:noble `168a88cc…` | 2 | CVE-2026-136270 على libc6/libc-bin 2.39-0ubuntu8.12. الإصلاح 8.13 |

### 13.5 gawk PMA (قرار المالك 8.2)

- **الـsyscall بالضبط:** في `os_disable_aslr()` (`posix/gawkmisc.c` في 5.4.2): `personality(PER_LINUX | ADDR_NO_RANDOMIZE)` = `personality(0x0040000)`، ثم `execv("/proc/self/exe")`. إذا فشل الاستدعاء يكمل gawk بالـexec رغم ذلك.
- **ملف Docker الافتراضي:** يسمح فقط بالقيم 0x0 و0x8 و0x20000 و0x20008 و0xffffffff (moby/profiles default.json).
- **5.2.1:** المصدر لا يحتوي أي استدعاء لـ`personality`.
- **القياس:**

| الملف الثنائي | الظروف | النتيجة |
|---|---|---|
| 5.4.2 المشحون | CI، seccomp الافتراضي، nobody، بلا شبكة | **SIGSEGV rc=139** (`pma-study.json`) |
| Debian 5.2.1 | نفس الظروف | pass |
| 5.4.2 non-PIE | تجربة محلية فقط، مع منع `personality` | يعمل 3/3 |

- **الحكم:** هذا تراجع حقيقي عن 5.2.1. PMA **غير معروض** في sandbox، وهذا موثق في `SANDBOX_GAWK.md`.
- **ما لم يتغير:** لم يُضف أي seccomp profile. الملف الثنائي واختبار CI المنفصل باقيان.
- **تحليل التهديد:** السماح بالقيمة 0x0040000 يعطّل ASLR للـjob كله، ويُورَّث عبر exec. هذا إضعاف للدفاع في العمق، وليس كسرًا للعزل.

### 13.6 بدائل هندسية: Python وUbuntu وVault (لا انتظار سلبي، ولم يُنفَّذ أي منها)

- **لماذا لا يكفي المشتق:** الصور المشتقة (all-hand وagos-sandbox وagos-browser) = 0 بالفعل. لكن هدف الـbase نفسه يبقى أحمر ما دام `FROM` يشير إليه.
- **ما يعالج الهدف نفسه:** base لا يعتمد على digest upstream.

| البديل | ما يعالجه | الدليل (محلي، 2026-12-16) | المخاطر / الكلفة |
|---|---|---|---|
| **B1:** rootfs بـ`mmdebstrap` من snapshot.debian.org (trixie، `20261215T000000Z`) ثم `FROM scratch` + ADD | الهدف python-slim (OS) | بناءان متطابقان bit-for-bit، sha256 `bab89f6b…`. libc6 `2.41-12+deb13u6`، وopenssl `3.5.10-1~deb13u1`. Grype 0.122.1 على نفس DB: **0 Critical/High قابلة للإصلاح** (كل الـHigh الباقية wont-fix/not-fixed) | يحتاج CPython 3.12 مبنيًا من مصدر python.org (توقيع sigstore) بدل python-slim. يغيّر base لكل صور Python |
| **B1-noble:** نفس الفكرة من snapshot.ubuntu.com (`20261215T000000Z`) | الهدف ubuntu:noble | بناءان متطابقان، sha256 `dfb2a163…`. glibc `2.39-0ubuntu8.13`. **0 Critical/High** قابلة للإصلاح | يجب أن يبقى متوافقًا مع ما تتوقعه طبقة Playwright |
| **V1:** صورة مشتقة: ملف Vault 2.2.2 الرسمي (releases.hashicorp.com، SHA256SUMS + توقيع GPG) على alpine:3.25 المثبت | 21 من 27 (Alpine) | alpine:3.25 `69447917…` = 0 blocking | الـ6 في Go (thrift وconsul-template) تبقى، لأنها داخل الملف الثنائي |
| **V2:** بناء Vault من المصدر مع thrift 0.25.0 وconsul-template 0.43.0 | 27 من 27 | فرع main في upstream ما زال على thrift v0.24.0 | Vault غير رسمي ومعدَّل، يحتاج اختبار Transit كاملًا. الاستخدام الحالي CI فقط (dev server على 127.0.0.1 لاختبارات key_authority) |

لا أطبق أيًا من هذه البدائل قبل موافقة المالك، لأنها تغيّر base أو بنية أحد الأهداف. ولا يوجد أي استثناء.

### 13.7 pgvector (يبقى `UNVERIFIED`)

أمر للمالك، للقراءة فقط، دون أي متغيرات بيئة أو secrets:

```sh
docker inspect agos-db-1 --format '{{.Name}} {{.Config.Image}} {{.Image}} {{.State.Status}} {{.Created}}'
docker image inspect "$(docker inspect agos-db-1 --format '{{.Image}}')" \
  --format '{{json .RepoDigests}} {{.Id}} {{.Created}} {{.Os}}/{{.Architecture}}'
```

لا يُستنتج أي digest من CI أو من ملفات الاختبار.

### 13.8 خطر حوكمة

- **الوضع:** حماية main تشترط `test` فقط، و`supply-chain` ليس فحصًا مطلوبًا. أي PR يُدمج بـ`test` أخضر رغم findings حرجة.
- **المقترح للمالك:** إضافة `supply-chain` (وعند الحاجة `offsite`) كفحص مطلوب عبر Branch Protection، من المسار الرسمي وبيد المالك.
- **ما لم أفعله:** لم أغيّر أي إعداد حماية.

الحالة الإجمالية: **`NOT_READY`**.

## 14. التوجيه التنفيذي المستمر (2026-12-16، الجولة الرابعة)

### 14.1 إعادة التحقق

- main لا يزال `32c94377`، وهو نفسه في 13.1.
- الحماية: `test` فقط (app 15368، strict، enforce_admins). عدد Rulesets = 0. لم يُدمج أي PR.
- أسماء الـcheck-runs الفعلية هي `test` و`supply-chain` و`offsite` و`evidence-attest`، وكلها app 15368.

### 14.2 gawk PMA يفشل بأمان (#567، قرار المالك 2.1)

- **الرقعة:** `sandbox_worker/gawk_patches/0001-pma-fail-closed.patch`، sha256 مثبت في Dockerfile، وتغيّر `os_disable_aslr()` فقط.
- **السلوك:** إذا رُفض `personality(ADDR_NO_RANDOMIZE)` أو فشل الـre-exec، يطبع gawk `fatal: persistent memory (GAWK_PERSIST_FILE) is not available here` ويخرج بـexit 2. الـreincarnation المزوّرة تُرفض عبر `personality(0xffffffff)`.
- **CI (run 49734013184، merge `a5e43ae0` على #562):**
  - unconfined: `pma_check: PASS`.
  - الملف الافتراضي: `pma_refusal_check: PASS`، كل الحالات rc=2، وملف الـheap لم يُلمس، وplain و`-M` و`--csv` تعمل.
  - الدراسة: 5.4.2 = `rc=2` (كانت 139). 5.2.1 = pass.
  - `test` 5551 passed / 8 skipped. البوابة 104 كما كانت.
- **محليًا:** النسخة غير المرقّعة تفشل في السكربت نفسه (rc 139). وmake check للمرقّعة ومعه pma: ALL TESTS PASSED.
- **لم يتغير:** seccomp وPMA وPIE. لا mawk.

### 14.3 أصالة الأدلة (#568، التوجيه 2.6)

- **job منفصل `evidence-attest`:**
  - الصلاحيات: `actions: read` و`id-token: write` و`attestations: write`.
  - بلا checkout وبلا كود من المستودع.
  - يعيد التحقق من digest الـartifact ومن كل ملف مقابل الـmanifest والـrun، ثم يوقّع SLSA provenance v1.
- **`supply-chain`:** بقي `contents: read` فقط.
- **run 49734423088:** attestation فيه 83 subject، وRekor logIndex 4432148231.
- **تحقق مستقل:** `cosign verify-blob-attestation` = `Verified OK`. ملف عُدّل ببايت واحد = رُفض.
- **لا يثبت:** صدق التقارير، ولا الاستقلال عن كتّاب المستودع.
- **مراجعة البيانات الحساسة لـartifact run 49678184244:** لا tokens ولا مفاتيح ولا hosts داخلية.

### 14.4 توصية الحوكمة (قرار المالك وحده)

- **الوضع:**
  - main الحالي لا يحتوي job باسم `supply-chain`، فهو يصل مع #539.
  - `offsite` مقيد بالمسارات، فلا يصلح فحصًا مطلوبًا: PRs لا تلمسه ستبقى معلّقة.
  - `evidence-attest` يُتخطى لـPRs الـfork، فلا يصلح فحصًا مطلوبًا كذلك.
- **التوصية:** بعد وصول #539 إلى main، يضيف المالك يدويًا context `supply-chain` (app 15368، GitHub Actions) إلى الفحوص المطلوبة بجانب `test`. ولا يُطلب `offsite` ولا `evidence-attest`.
- **قبل ذلك:** إضافته الآن تعلّق كل PR يستند إلى main القديم حتى يُعاد بناؤه على #539.

### 14.5 نتائج جديدة غير CVE

| # | الخطورة | الموقع | المشكلة | الحالة |
|---|---|---|---|---|
| F-A1 | BLOCKER | `app/orchestrator.py:1068-1070, 1303, 1398`؛ `app/verification_chain.py:470-476` | مسار الخطة "simple" يتخطى كل تحقق، فينتهي بـ`done` و`{"pass": True}` حتى مع ادعاء كاذب (probe لـarchitecture audit) | إصلاح في #572 (`9c54ee06`، CI 49738264030 success، 5 من 7 اختبارات جديدة تفشل على main) — بانتظار مراجعة المالك. التفاصيل الكاملة للـ12 finding في #569 |
| F-A2 | HIGH | `app/agents.py:329,354`؛ `research/manager.py:431` | الإيصالات يكتبها المستدعي لا الـregistry. بعض الاستدعاءات بلا run receipt | مفتوح |
| F-A3 | HIGH | `app/admin.py:987-1019` | أنواع موافَق عليها تُنفَّذ خارج الـregistry والعقد وledger | مفتوح |
| F-A4 | HIGH | `app/main.py:547-548` | حالة الـrun في الذاكرة فقط بدون Supabase، وليس fail-closed | مفتوح |
| F-A5 | HIGH | toolsmith / MCP refresh | أدوات تُضاف للـregistry أثناء run، ولا يُثبَّت hash للتعريف | مفتوح |
| F-CI1 | MEDIUM | `.github/workflows/offsite-backup.yml:17`، `ci.yml:44` | `apt-get update` يعتمد على مستودع packages.microsoft.com في صورة ubuntu-26.04. الـ403 العابر أفشل offsite (run 49734013212)، ونجح عند إعادة التشغيل | مفتوح، مُراقَب |
