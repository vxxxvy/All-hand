# دليل تشغيل: سلطة المفاتيح الخارجية — التهيئة، الهجرة، التدوير، التعطّل

مرجع التصميم: `docs/architecture/ADR-0001-EXTERNAL-KEY-AUTHORITY.md`. لا يُنفَّذ أي بند هنا على الإنتاج دون موافقة صريحة
من المالك ونسخة احتياطية مُتحقَّق منها. هذا الدليل لا يغيّر `AGOS_BYOK_KEK` ولا يدوّره؛ إزالته من البيئة خطوة منفصلة
في نهاية الهجرة وبموافقة المالك.

## 1. التهيئة (مرة واحدة، لدى السلطة — بيد المالك/فريق الأمن)

على خادم Vault/OpenBao مستقل عن مضيف AGOS (مشروع أو حساب أمني منفصل، TLS، HA، audit device إلى وجهة لا يكتبها AGOS):

```hcl
# policy: agos-data   (هوية التطبيق لتغليف DEK فقط)
path "transit/encrypt/agos-data" { capabilities = ["update"] }
path "transit/decrypt/agos-data" { capabilities = ["update"] }

# policy: agos-integrity   (هوية التوقيع فقط — رمز مختلف)
path "transit/hmac/agos-integrity"   { capabilities = ["update"] }
path "transit/verify/agos-integrity" { capabilities = ["update"] }
```

```sh
vault secrets enable transit
vault write -f transit/keys/agos-data type=aes256-gcm96          # exportable=false, allow_plaintext_backup=false (الافتراضي)
vault write    transit/keys/agos-integrity type=hmac key_size=32
```

- الرموز: هوية عبء عمل (AppRole/JWT/Kubernetes auth) تصدر رمزين قصيري العمر بسياستين مختلفتين، يكتبهما Vault Agent في
  `AGOS_KMS_DATA_TOKEN_FILE` و`AGOS_KMS_INTEGRITY_TOKEN_FILE` (صلاحية 0400 لمستخدم التطبيق). لا رمز root ولا رمز طويل العمر
  على المضيف.
- لا يملك أي من الرمزين: قراءة المفتاح، تصديره، نسخه احتياطيًا، تدويره، تعديل إعداداته، حذفه، أو إنشاء رموز
  (يتحقق منه `test_data_and_integrity_identities_are_separate_and_cannot_manage_keys` على خادم sandbox؛ يجب إعادة
  التحقق منه على الخادم الإنتاجي قبل القبول).

متغيرات التطبيق: `AGOS_KEY_AUTHORITY=vault-transit`، `AGOS_KMS_ADDR=https://...`، `AGOS_KMS_CACERT`، `AGOS_KMS_MOUNT`،
`AGOS_KMS_DATA_KEY`، `AGOS_KMS_INTEGRITY_KEY`، ملفا الرمزين، `AGOS_ENV=production` (يدخل في AAD).

## 2. الهجرة من KEK إلى السلطة الخارجية

1. نسخة احتياطية كاملة مُتحقَّق منها (`deploy/BACKUPS.md`، `deploy/OFFSITE.md`) وتسجيل SHA-256 للملفات:
   `vault.json`، `keyring.json`، `accounts.bin`، `operations.sqlite3`، `telegram_state.sqlite3`، `run_effects.sqlite3`،
   `browser_sessions/`، وتصدير جدولي `telegram_state` و`run_effects` إن كان Postgres مستخدمًا.
2. تطبيق `migrations/007_key_inventory_snapshot.sql` (بموافقة المالك؛ دالتان للقراءة فقط) ثم التحقق:
   `select public.agos_scan_fingerprint('telegram_state')` يعيد كائنًا لا null. بدونه يفشل الجرد مغلقًا.
   يتطلب 003؛ إن طُبق 006 لاحقًا فأعد تطبيق 007 (آمن التكرار). البصمة سلسلة خطية بذاكرة ثابتة (قيس: 8.5 مليون صف في
   نحو 83 ثانية على PG18)؛ مهلة العميل `AGOS_KEY_INVENTORY_FP_TIMEOUT_S` (افتراضيًا 600 ثانية)، و`statement_timeout`
   لدور الواجهة في القاعدة يسري أيضًا: ارفعه لنافذة الصيانة إن كان الجدول بهذا الحجم. انتهاء المهلة مانع، لا نجاح.
   ثم إيقاف التطبيق وكل مثيل legacy (نافذة صيانة؛ لا كتابة أثناء الجرد)، ثم في بيئة الأداة:
   `AGOS_KEY_AUTHORITY=vault-transit AGOS_KEY_LEGACY_READ=1` مع بقاء `AGOS_BYOK_KEK` مؤقتًا.
3. تشغيل تجريبي: `python -m app.key_migration` — لا يكتب أي ملف (ولا ينشئ مفتاح مجال أو ملف قفل)، ويطبع الجرد لكل
   مخزن (`inventory`) وما سيتغيّر (`would`). يُسجَّل `inventory.sha256`. أي `bad_seal` في الخزنة يُراجع يدويًا.
   صفوف السجل التي لا يتحقق ختمها بأي مفتاح (`needs_review.operations_unverifiable`) لا يُعاد توقيعها أبدًا، ويُفحص
   محتواها الخام رمزًا رمزًا (`operations.unverifiable[].tokens`: current/legacy/plain/foreign/unclassified) لأن اسم
   الحقل نفسه غير موثوق. كل صف منها يمنع الإغلاق — والنافذة مفتوحة أو مغلقة — حتى يُسوّى صراحةً (الخطوة 4أ).
   قراءة Postgres (`telegram_state`، `run_effects`) تتم عبر PostgREST بصفحات keyset على المفتاح الأساسي مع
   `Prefer: count=exact` و`Content-Range` لكل صفحة، وبصمة اتساق من الخادم قبل القراءة وبعدها تُقارن بالبصمة المحسوبة من
   الصفوف المقروءة (`read`: rows/pages/largest_page/consistent/fingerprint؛ يتطلب migration 007). أي قراءة
   لا يُثبت اكتمالها (`incomplete_read`) مانع، والهجرة لا تكتب شيئًا عندها. قيمة `db-max-rows` في PostgREST لا تؤثر على
   الصحة (الصفحة القصيرة ليست نهاية)، لكن يجب إيقاف التطبيق: كتابة أثناء القراءة تُكتشف وتُفشل الجرد.
4. التطبيق: `python -m app.key_migration --apply`. يعيد التشفير (الخزنة، القيم المختومة في العمليات ومنها رموز OTP
   المفتوحة، الحسابات، المتصفح، Telegram) ثم يطبع `after` (جرد جديد) ويخرج بـ 2 إن بقي مانع في `after.blocking`.
4أ. تسوية صف غير قابل للتحقق (النافذة مفتوحة فقط، بقرار المالك بعد المراجعة):
   `python -m app.key_migration --quarantine-op <OP_ID> --reason "..." [--ack-foreign]`.
   لا يغيّر الصف ولا يحذفه ولا يعيد توقيعه. يكتب سجل حفظ (`op_quarantine`) موقّعًا من سلطة السلامة مع `trusted: false`:
   SHA-256 للصف كما وُجد (ops + steps + claims)، تصنيف كل رمز (بالـ hash لا بالقيمة)، ونسخة من كل قيمة legacy معاد
   تشفيرها بمفتاح مجال الحجر (`agos-operations-quarantine-v1`) لتبقى قابلة للمراجعة بعد إزالة KEK
   (`operations.quarantine_open`). الرموز foreign (base64 لا يفتحها أي مفتاح للسجل) تحتاج `--ack-foreign` صريحًا.
   التسوية تسقط تلقائيًا إن تغيّر الصف بعدها (`quarantine: changed`) أو عُدّل السجل (`bad_record`).
5. effects: صفوف `legacy_needs_settlement` (started/unknown/قيد المراجعة) تُسوّى بقرار المالك عبر مسار المراجعة المعتاد
   قبل الإغلاق. صفوف `legacy_done_replay_conflict` تُراجع: بعد الإغلاق، إعادة الاستدعاء نفسه تُعرض كتعارض للمراجعة
   بدل إعادة النتيجة المسجّلة. القبول صريح: `--ack-effects-replay`.
6. البوابة: `python -m app.key_migration --close-check --attest [--ack-effects-replay]` والنافذة ما زالت مفتوحة.
   يخرج بـ 2 ولا يكتب شيئًا إن بقي مانع؛ وإلا يكتب `legacy_closure.json` موقّعًا من سلطة السلامة.
7. إغلاق النافذة: إزالة `AGOS_KEY_LEGACY_READ` و`AGOS_BYOK_KEK` من بيئة التشغيل (يُحفظ KEK offline مع النسخ القديمة
   فقط). إعادة التشغيل؛ بدون دليل صالح يرفض التطبيق العمل (`legacy_closure_unattested`) — هذا مقصود. ثم:
   `python -m app.key_migration --inventory --ack-effects-replay` يجب أن يخرج بـ 0، وقراءة سر لكل خدمة، و`/health`.
8. إيصال الهجرة: مخرجات الأوامر (أعداد ومعرّفات فقط) + `inventory.sha256` قبل/بعد + SHA-256 للملفات + الوقت + من وافق.

حذف KEK نهائيًا (لا مجرد إزالته من البيئة) قرار منفصل للمالك بعد انتهاء مدة الاحتفاظ بالنسخ القديمة المشفرة به.

### التراجع (قبل الخطوة 7 فقط)

استعادة النسخة الاحتياطية من الخطوة 1 وإرجاع `AGOS_KEY_AUTHORITY=legacy-kek`. بعد إغلاق النافذة لا يوجد تراجع آمن
تلقائي: ما كُتب بعد الهجرة مشفّر بمفاتيح السلطة فقط. لذلك لا تُغلق النافذة قبل نجاح البوابة في الخطوة 6.

## 3. تدوير مفتاح البيانات

1. `vault write -f transit/keys/agos-data/rotate` (بيد المالك).
2. `python -m app.key_migration --rewrap` — يعيد تغليف كل DEK ومفتاح مجال بالإصدار الأحدث دون إعادة تشفير أي قيمة.
   تشغيله مرة ثانية يطبع `{"entries": 0, "domain_keys": 0}`.
3. بعد التحقق: `vault write transit/keys/agos-data/config min_decryption_version=<latest>` — ما غُلّف بإصدار أقدم يصبح
   غير قابل للفك (fail closed). لا تُرفع قبل الخطوة 2 (`test_rotation_without_rewrap_then_raising_min_version_fails_closed`).
4. النسخ الاحتياطية الأقدم ما زالت تحتاج الإصدارات الأقدم: لا تُقلَّم (`trim`) الإصدارات قبل انتهاء مدة الاحتفاظ.

### تدوير مفتاح السلامة

`vault write -f transit/keys/agos-integrity/rotate`. الأوسمة القديمة تبقى صالحة للتحقق ما دام
`min_decryption_version` لم يُرفع. رفعه يجعل كل إيصال وختم أقدم `tampered` — لا يُرفع إلا بعد إعادة توقيع (أداة لاحقة)
أو بقرار موثّق بقبول ذلك.

## 4. تعطّل السلطة أو اشتباه اختراق

- السلطة غير متاحة: AGOS يرفض القراءة والكتابة المحمية (`kms_unavailable`، `no_receipt_key`). هذا مقصود. لا تُعِد
  `legacy-kek` ولا تضع KEK لتجاوز التعطّل.
- اشتباه تسريب رمز: إلغاؤه لدى السلطة (`vault token revoke` أو إلغاء الهوية). يسري فورًا على الخزنة والتوقيع، وخلال 60
  ثانية على مفاتيح المجالات المخزّنة مؤقتًا في الذاكرة. مراجعة سجل تدقيق السلطة لكل استدعاء بالرمز.
- اشتباه اختراق المضيف: إلغاء الرمزين، تدوير مفتاح البيانات + `--rewrap` من بيئة نظيفة، ومراجعة سجل التدقيق. أسرار
  الخدمات نفسها (OAuth، مفاتيح API) تُدوَّر لدى مزوّديها (`docs/security/TOKEN_ROTATION.md`).

## 5. ما لم يُتحقق منه

لم يُنفَّذ أي بند من هذا الدليل على الإنتاج. لا توجد سلطة إنتاجية بعد (BLOCKED على المالك). التحقق الفعلي تم على
Vault 2.2.2 في وضع dev فقط (محليًا وفي CI؛ كان 1.21.4 حتى 2026-12-15).
