# AGOS — Baseline الجاهزية (المرحلة صفر)

**الحالة الإجمالية: `NOT_READY`**. يوجد blockers مثبتة (القسم 4). هذا المستند لا يغيّر أي سلوك، ولا يمنح أي موافقة، ولا يفعّل أي استثناء.

## 0. سجل الحالة الحي (يُحدَّث مع كل تغيير؛ الأحدث أولًا)

| التاريخ | البند | الحالة | الدليل / المرجع |
|---|---|---|---|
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
| HEAD المفحوص | `a485a69a8ddac02391108e0685c84612d66e7845` (Merge #538، 2026-12-13) |
| تاريخ الفحص | 2026-12-15 |
| working tree | نظيف (`git status --short` فارغ) |
| عدد الفروع البعيدة | 506 |
| owner-approval.json | غير موجود في أي ref مفحوص (يُشار إلى مساره فقط في `app/env_readiness.py` على #542) |

## 2. الـPRs المفتوحة (لم يُدمج أو يُغلق أي منها)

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
