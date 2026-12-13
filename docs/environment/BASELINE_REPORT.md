# AGOS — تقرير الحالة الأساسية لبيئة استيراد OSS (المرحلة 0)

**الحالة:** COMPLETE (المرحلة 0). حُدِّث بعد دمج PR #530 و#534 و#536 بقرار المالك (2026-12-13، انظر §2.1)  
**المرجع:** «التوجيه التنفيذي الشامل لبناء بيئة استيراد مشاريع OSS الحقيقية»، §13 المرحلة 0 و§20  
**نوع الفحص:** قراءة فقط. لم يُعدَّل كود، ولم يُتصل بأي خادم، ولم يُستورد أي مشروع، ولم يُنشأ أي حساب أو منظمة.  
**تاريخ الفحص:** 2026-12-13 (UTC)

**القرار الحالي: `ENVIRONMENT_NOT_READY`.** لا يجوز بدء أي استيراد حقيقي. السبب الحاسم هو أن حاجز الخروج الشبكي غير موجود
(Gate C). وفوقه: الخادم غير مفحوص (Gate A)، ولا يوجد Runner معزول لأحمال OSS (Gate B)، ولا نسخ احتياطي للمرايا (Gate D).

---

## 1. نقطة المرجع

| البند | القيمة | الدليل |
|---|---|---|
| المستودع | `reeveero-tech/All-hand` — **عام (PUBLIC)** | `gh repo view` |
| الفرع الافتراضي | `main` | `gh repo view` |
| HEAD على `main` | `eae601fe7ec33c4964c56a9bb69ec4d73f3548d6` (دمج PR #535، 2026-12-13 00:56 UTC) | `git log -1` |
| CI على هذا HEAD | `ci` run `49048333574` — success | `gh run list -b main` |
| حالة نسخة العمل | نظيفة، مطابقة لـ`origin/main` | `git status -sb` |

**ملاحظة أمنية:** المستودع عام. أي تقرير لاحق عن الخادم المنزلي (عناوين، مواصفات الشبكة، الموقع، أسماء المضيفين)
لا يُكتب هنا قبل قرار المالك عن مكان حفظه (انظر `DECISIONS_REQUIRED.md` ق-1).

## 2. حالة PR #535 وPR #536

| PR | العنوان | الحالة | الدليل |
|---|---|---|---|
| #535 | السياسة الموحدة + عقد المانيفست الحتمي (L0–L7) | **مدموج** في `main` (`eae601fe`) | `gh pr view 535` |
| #536 | مرآة قابلة للاستعادة (تاريخ كامل، LFS، submodules) | **مفتوح، غير مدموج**، ليس draft. آخر HEAD `b505b1c3`. CI `49078618446` = SUCCESS (`test`). `reviewDecision` فارغ: **لا توجد مراجعة موافقة رسمية مسجلة على GitHub** | `gh pr view 536` |

### 2.1 الدمج بأمر المالك (2026-12-13)

طلب المالك دمج الطلبات المفتوحة بالترتيب. قواعد حماية `main` (`gh api …/branches/main/protection`): الفحص `test` إلزامي،
والفرع يجب أن يكون محدّثًا (`strict: true`)، و0 مراجعات إلزامية، والدمج التلقائي معطّل في المستودع.

| PR | المحتوى | الدمج |
|---|---|---|
| #536 | أداة المرآة + `MIRROR_RESTORE.md` + الاختبارات | `536c4099911d6b6ee12b5195734ed21d59c09aa3`. دُمج أولًا لأن #530 و#534 رُفضا لتأخرهما عن `main` (`BEHIND`)، فاختلف الترتيب عن الأقدم أولًا |
| #530 | `ARCHITECTURE_PLAN.md`، `OPEN_SOURCE_TOOLS.md`، `UI_MOCKUP.html` (توثيق) | `e772052c227135d0a714023145d45e8c55306ba9`، بعد تحديث الفرع ونجاح `test` (run `49083170577`) |
| #534 | `OSS_INTEGRATION_STRATEGY_V2.md` (توثيق) | `3b8a0ec4f030cf6232ae1fbf929bff1a8eab8e8e`، بعد تحديث الفرع ونجاح `test` (run `49084380769`) |

`docs/ecosystem/OSS_INTEGRATION_POLICY.md` (من #535) ينص على أنه يحل محل ما يتعارض معه في #530 §D (`not vendored wholesale`)
وفي #534. دمج #530 و#534 لا يغيّر ذلك: السياسة هي المرجع النافذ، وأُضيفت في رأس كل من الوثيقتين ملاحظة بذلك.

### تعارضات مع التوجيه (موثقة، لم يُعدَّل شيء)

1. **[MEDIUM — أُغلق]** §2 البند 5 و6 من التوجيه يذكران `docs/ecosystem/MIRROR_RESTORE.md` و`app/oss_mirror.py`
   كمراجع قائمة، وكانا عند الفحص في PR #536 فقط. **أُغلق بدمج #536 في `main`** (`536c4099`) بأمر المالك.
2. **[LOW — حسمه المالك]** §2 البند 6 يقول إن PR #536 «خضع لمراجعة وقبول على مستوى الكود». لا يوجد review بحالة APPROVED
   على GitHub (قواعد الحماية لا تشترطه: `required_approving_review_count = 0`). دُمج بأمر المالك الصريح في 2026-12-13.
   **الدمج قبول للكود، وليس تصريحًا باستيراد حقيقي** (§2 البند 6 من التوجيه).
3. **[LOW] §10 من التوجيه** يعطي مثال manifest بحقول متداخلة (`project:`, `source.commit_sha`…). المخطط النافذ في المستودع
   هو §5 من `OSS_INTEGRATION_POLICY.md` بحقول مختلفة (`project_id`, `imported_commit`, `source.git_history`…).
   التوجيه نفسه يقول إن مثاله توضيحي، فالمرجع هو مخطط المستودع. لم يُنشأ مخطط منافس.

## 3. جرد ما هو موجود

| القدرة | الموقع | الحالة | الدليل المتحقق منه في هذا الفحص |
|---|---|---|---|
| سياسة استيعاب OSS | `docs/ecosystem/OSS_INTEGRATION_POLICY.md` (206 سطرًا) | على `main`، نافذة | قُرئت كاملة |
| مدقق المانيفست الحتمي (L0–L7 تراكمي، رفض overclaim) | `app/oss_manifest.py`، `tests/test_oss_manifest.py` | على `main` | محليًا: `72 passed`؛ `python -m app.oss_manifest check manifests/*.yaml` ⇒ `_template.yaml` سليم، L0 معلن = L0 مُسند |
| خطوة CI للمانيفستات | `.github/workflows/ci.yml` | على `main` | الخطوة `the OSS manifests obey the policy contract` موجودة |
| مانيفستات مشاريع حقيقية | `manifests/` | **لا يوجد سوى `_template.yaml`** | `ls manifests` — صحيح ومتوقع: لم يُستورد شيء |
| أداة mirror/verify/restore/recover | `app/oss_mirror.py` (1297 سطرًا) | على `main` منذ دمج #536 | محليًا على `b505b1c3` (Python 3.14، git-lfs): `tests/test_oss_mirror.py` ⇒ `94 passed, 1 warning`، 0 skipped |
| توثيق المرآة وخريطة القبول | `docs/ecosystem/MIRROR_RESTORE.md` | على `main` منذ دمج #536 | قُرئ |
| حاجز الشبكة في أداة المرآة | `app/oss_mirror.py` | `egress_guard: "dns-check-only"` — فحص داخل العملية يحلل الاسم ويرفض العناوين الخاصة/المحلية قبل الاتصال، و`GIT_ALLOW_PROTOCOL=file` في restore | **ليس حاجزًا مفروضًا.** لا يمنع DNS rebinding ولا redirects ولا اتصالات build scripts. التوثيق نفسه يعترف بذلك |
| صندوق تنفيذ الأدوات | `sandbox_worker/` | حاوية بلا شبكة (`network_mode: none` حسب التعليق)، وno-new-privileges، وقدرات مقلّصة. **تعمل كـroot داخل الحاوية** لتبديل uid كل workspace | Dockerfile قُرئ. إعداد compose موثق في `sandbox_worker/README.md` مع تجارب رفض على خادم الإنتاج بتاريخ 2026-11-30 (لا شبكة، لا قراءة بين workspaces، fork bomb، ذاكرة). الحالة الحالية على الخادم: **UNVERIFIED** |
| حاوية toolsmith لمرة واحدة | `app/toolsmith.py` | `--network none --read-only --cap-drop ALL no-new-privileges --pids-limit 64 --memory 256m --cpus 1 --user 65534` | السطور 51–53. مخصصة لأدوات صغيرة، لا لبناء مشاريع OSS |
| عدم تمرير docker.sock للتطبيق | `docs/HANDOVER_2026-11-30.md:61` | قرار موثق | التحقق على الخادم الفعلي: **UNVERIFIED** |
| سجل أدوات دائم + مستويات صلاحية | `app/tool_registry.py`، `docs/architecture/TOOL_REGISTRY.md` | موجود | الاختبارات `tests/test_tool_registry.py` موجودة (لم تُشغَّل هنا) |
| عقود الأدوات | `app/tool_contract.py`، `tests/test_tool_contract.py` | موجود | لم تُشغَّل هنا |
| الإيصالات وسلسلة التحقق | `app/receipts.py`، `app/verification_chain.py`، `tests/test_operational_receipts.py` | موجود | لم تُشغَّل هنا |
| Orchestrator | `app/orchestrator.py`، `tests/test_operational_orchestrator.py` | موجود | لم تُشغَّل هنا |
| ذاكرة هجينة Graph + Vector (+BM25) | `app/memory_hybrid.py`، `app/memory.py`، `migrations/004_memory_hybrid.sql`، `docs/architecture/MEMORY_HYBRID.md` | موجود | CI يشغّل `test_memory_hybrid_postgres.py` على Postgres+pgvector حقيقي (`AGOS_REQUIRE_EMBED=1`) |
| نسخ احتياطي خارج الخادم مشفّر (age) واستعادة مختبرة | `deploy/offsite-*.sh`، `deploy/OFFSITE.md`، `.github/workflows/offsite-backup.yml` | موجود **لقاعدة بيانات AGOS فقط**. معطّل حتى يختار المالك وجهة (`DISABLED`) | توثيق + اختبار round-trip في CI |
| فحص الأسرار | `gitleaks` 8.30.1 مثبت بـSHA-256 في CI، على التاريخ كاملًا والملفات | موجود | `ci.yml` |
| إظهار الاختبارات المتخطاة | `pytest -q -rs` مع متغيرات `AGOS_REQUIRE_*` تمنع التخطي الصامت | موجود | `ci.yml` |
| صور مثبتة بـdigest | Vault في CI فقط (`hashicorp/vault@sha256:…`) | جزئي | `python:3.12-slim` في `sandbox_worker/Dockerfile` وفي CI **بـtag لا digest** |

## 4. الفجوات مقابل بوابات §12

| البوابة | الحالة | الفجوات الرئيسية |
|---|---|---|
| A — المضيف والسعة | **UNVERIFIED** | لم يُفحص أي خادم. الخادم المنزلي غير موصوف في المستودع. الخادم الموثق الوحيد (`docs/ops/SERVER_ACCESS.md`) خادم إنتاج **مشترك يستضيف مشاريع أخرى**، ولا يصلح Runner لـOSS غير موثوق دون قرار (ق-2) |
| B — Runner والعزل | **FAIL** | لا يوجد Runner لأحمال mirror/build/test. لا يوجد فصل للعمال الخمسة في §5.2. لا تشغيل rootless مثبت (الصندوق الحالي root داخل الحاوية). لا quotas للقرص. الصور غير مثبتة بـdigest |
| C — الشبكة | **FAIL** (حاسم) | `dns-check-only` فقط. لا proxy/netns/firewall مفروض. لا اختبارات rebinding/redirect/IPv6/bypass/fail-closed من داخل Runner |
| D — التخزين والاستعادة | **FAIL** للمرايا | النسخ الخارجي يغطي قاعدة البيانات فقط وهو معطّل. لا تقسيم تخزين للمرايا/LFS/OCI/cache. لا RPO/RTO معتمدين |
| E — المرآة وسلامة المصدر | **جزئي** | الكود والاختبارات قوية (94 اختبارًا: tampering، resealed digest، crash recovery)، ومدموجة الآن. لم تُختبر بعد داخل Runner معزول، ولا مراجعة مستقلة (§13 المرحلة 5). القيود الموثقة: nested submodules غير مرآة، وحد `MAX_OBJECT_SCAN` |
| F — سلسلة التوريد | **FAIL** | لا أداة SBOM (لا syft/cyclonedx/trivy/grype في المستودع). لا فحص ثغرات للصور. فحص الأسرار موجود. عملية مراجعة التراخيص موصوفة في السياسة، لكنها غير مؤتمتة |
| G — التكامل داخل AGOS | **موجود جزئيًا، UNVERIFIED لـOSS** | Orchestrator وRegistry وContracts وReceipts وGraph+Vector موجودة بالكود. لا يوجد Adapter ولا مسار L5/L6 لأي مشروع OSS. لم يُختبر هنا أن أداة المرآة تُستدعى عبر المسار المركزي (هي CLI مستقلة حاليًا) |
| H — الحوكمة والتشغيل | **FAIL** | لا Runbook حوادث خاص بـRunner. لا موافقة مالك موثقة على أول استيراد (متوقع) |

## 5. ما يمكن تنفيذه بأمان دون قرارات المالك

كلها تغييرات في المستودع، قابلة للعكس، دون اتصال خارجي أو تشغيل مشروع حقيقي، وكل واحدة في PR صغير:

1. `ENVIRONMENT_DESIGN.md` و`THREAT_MODEL.md`: تصميم Runner rootless، وفصل العمال، وحاجز egress مفروض.
   الخيارات: netns بلا مسار افتراضي + وسيط CONNECT بقائمة سماح، أو nftables على المضيف، أو كلاهما.
2. بيئة اختبار محلية اصطناعية (fixtures Git/LFS/submodules) واختبارات egress سلبية تعمل داخل حاوية في CI:
   rebinding، redirect، IP مباشر، IPv6، metadata، proxy bypass، build-script egress، وfail-closed.
3. تثبيت `python:3.12-slim` وبقية الصور بـdigest.
4. إضافة توليد SBOM وفحص ثغرات مثبتي الإصدار والـchecksum في CI.
5. ربط أداة المرآة بالمانيفست (الخطوة المؤجلة في `MIRROR_RESTORE.md`) — صار ممكنًا بعد دمج #536.
6. مسودة `INCIDENT_RESPONSE.md` لـRunner.

## 6. البيانات المطلوبة لفحص الخادم المنزلي (§4)

لن تُجمع قبل إذن المالك. تُجمع بأوامر قراءة فقط ودون `sudo` قدر الإمكان، وتُنزع منها العناوين والمعرفات قبل أي حفظ:

- **العتاد/النظام:** `lscpu`، و`free -h`، و`lsblk -o NAME,SIZE,TYPE,ROTA,MOUNTPOINT`، و`df -hT`، و`uname -r`، و`/etc/os-release`،
  و`smartctl -H` (يحتاج صلاحية — بإذن فقط).
- **العزل:** `/sys/fs/cgroup/cgroup.controllers` (cgroup v2)، و`/proc/sys/kernel/unprivileged_userns_clone` أو
  `/proc/sys/user/max_user_namespaces`، وحالة AppArmor/SELinux، ووجود `podman`/`docker` rootless و`newuidmap` و`/etc/subuid`، وseccomp.
- **التحديثات:** آخر تحديث أمني وحالة unattended-upgrades أو ما يكافئها.
- **الشبكة:** نوع الاتصال، وسرعة فعلية مقاسة (لا نظرية)، وlatency/فقد الحزم على فترة، وCGNAT نعم/لا، وIPv6 نعم/لا،
  وresolver المستخدم، وحدود استهلاك المزود. **لا** IP عام ولا موقع في أي ملف عام.
- **التشغيل:** هل الخادم مخصص أم مشترك مع أجهزة/خدمات أخرى في المنزل؟ UPS؟ الحرارة تحت الحمل؟
- **النسخ:** هل توجد وجهة نسخ خارج الخادم؟ قرص منفصل؟
- **الوصول:** كيف يصل المالك والوكيل (SSH عبر نفق؟)، وMFA، ومن يملك الجذر.

## 7. UNVERIFIED (لم يمكن إثباته في هذا الفحص)

- وجود الخادم المنزلي ومواصفاته وشبكته — كله.
- هل الخادم المنزلي هو نفسه الخادم الموثق في `SERVER_ACCESS.md` أم جهاز آخر.
- أن إعداد compose الحالي على الخادم ما زال مطابقًا لـ`sandbox_worker/README.md` (آخر تحقق موثق 2026-11-30)، وعدم تركيب docker.sock فعليًا.
- اختبارات Registry/Contract/Receipts/Orchestrator/Memory: موجودة ويشغّلها CI، لكنها لم تُشغَّل يدويًا في هذا الفحص.
  الاعتماد على CI run `49048333574`.
- منظمة المرايا على GitHub: لم يُبحث عنها ولم تُنشأ.

## 8. الاختبارات المشغّلة في هذا الفحص

| الاختبار | المرجع | passed | failed | skipped | warnings |
|---|---|---|---|---|---|
| `tests/test_oss_manifest.py` | `main` `eae601fe` | 72 | 0 | 0 | 1 (DeprecationWarning من مكتبة خارجية) |
| `tests/test_oss_mirror.py` | PR #536 `b505b1c3` | 94 | 0 | 0 | 1 (نفسه) |
| `python -m app.oss_manifest check manifests/*.yaml` | `main` | سليم | — | — | — |

بيئة التشغيل: sandbox مؤقت، Python 3.14.8 (CI يستخدم 3.12)، git-lfs متاح. لم تُشغَّل أي اختبارات تحتاج Docker أو شبكة أو أسرارًا.

## 9. الخطوة التالية

انتظار مراجعة المالك لهذا التقرير و`DECISIONS_REQUIRED.md`. أصغر خطوة تالية مقترحة بعد الموافقة:
البند 5.1 (`ENVIRONMENT_DESIGN.md` + `THREAT_MODEL.md`) — توثيق فقط، دون أي تغيير في الخادم.
