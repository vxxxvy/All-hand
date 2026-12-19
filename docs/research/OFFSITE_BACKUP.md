# نسخة احتياطية خارج الخادم لـ AGOS: مقارنة الخيارات المجانية

التاريخ: 2026-11-30. كل حد مذكور هنا قُرئ من صفحة المزوّد الرسمية في هذا التاريخ، والرابط بجانبه. ما لم تذكره الصفحة الرسمية مكتوب صراحة "لم تذكره الصفحة".
لم يُنشأ أي حساب ولم يُفعّل أي خدمة. القرار للمالك.

## الحجم المطلوب

النسخة اليومية اليوم نحو 1.3 MB (19 جدولًا) ومعها ملف الخزنة (صغير). مع الاحتفاظ بـ 30 نسخة على الطرف البعيد يكون المجموع قرابة 40 MB، أي أقل من 1% من أي حصة مجانية أدناه. السكربت يرفض تجاوز `OFFSITE_MAX_MB=8000` (8 GB) حماية من فاتورة مفاجئة.

## المقارنة

| الخيار | الحد المجاني | الخروج (egress) | بطاقة ائتمان؟ | خطر رسوم مفاجئة | الاحتفاظ/الحذف التلقائي | عدم القابلية للتعديل (lock) |
|---|---|---|---|---|---|---|
| Backblaze B2 | أول 10 GB مجانًا دائمًا؛ عمليات A وB وC مجانية، وD بعد 2,500 يوميًا ([التسعير](https://www.backblaze.com/cloud-storage/pricing)) | مجاني حتى 3 أضعاف متوسط التخزين الشهري، ثم $0.01/GB ([التسعير](https://www.backblaze.com/cloud-storage/pricing)) | لا: "No credit card required" ([B2](https://www.backblaze.com/cloud-storage))، و"you don't need to give us a credit card to create an account" ([مدونة Backblaze](https://www.backblaze.com/blog/free-isnt-always-free-a-guide-to-free-cloud-tiers/)) | منخفض: بلا بطاقة لا يوجد ما يُخصم منه، ويمكن ضبط سقوف يومية وتنبيهات عند 75% و100% ([السقوف والتنبيهات](https://www.backblaze.com/docs/cloud-storage-data-caps-and-alerts)). ماذا يحدث عند تجاوز 10 GB بلا بطاقة: لم تذكره الصفحة | قواعد دورة حياة؛ الحذف يخفي الملف افتراضيًا والنسخ القديمة تبقى للأبد ما لم تُضبط ([Lifecycle](https://www.backblaze.com/docs/cloud-storage-lifecycle-rules))، لذلك نضبط `HARD_DELETE=true` | Object Lock متاح بلا تكلفة إضافية، بوضعي governance وcompliance ([Object Lock](https://www.backblaze.com/docs/cloud-storage-object-lock)) |
| Cloudflare R2 | 10 GB-month تخزين، مليون عملية A، 10 ملايين عملية B شهريًا، Standard فقط ([التسعير](https://developers.cloudflare.com/r2/pricing/)) | مجاني ([التسعير](https://developers.cloudflare.com/r2/pricing/)) | نعم عمليًا: يلزم "R2 subscription" عبر checkout ([البدء](https://developers.cloudflare.com/r2/get-started/))، وسياسة الفوترة تطلب وسيلة دفع صالحة قبل تفعيل الاشتراكات وقد تحجز مبلغًا مؤقتًا على البطاقة ([سياسة الفوترة](https://developers.cloudflare.com/billing/understand/billing-policy/)) | متوسط: لا سقف؛ ما فوق المجاني يُحاسب بـ $0.015/GB-month و$4.50 لكل مليون عملية A ([التسعير](https://developers.cloudflare.com/r2/pricing/)). عند فشل وسيلة الدفع تتوقف الحاويات وقد تُحذف البيانات بعد 30 يومًا ([سياسة الفوترة](https://developers.cloudflare.com/billing/understand/billing-policy/)) | قواعد lifecycle بالعمر والبادئة ([Lifecycles](https://developers.cloudflare.com/r2/buckets/object-lifecycles/)) | Bucket locks لمدة أو تاريخ أو دائمًا، وتتقدم على قواعد الحذف ([Bucket locks](https://developers.cloudflare.com/r2/buckets/bucket-locks/)) |
| Google Drive (حساب AGOS، نطاق drive.file) | 15 GB مشتركة بين Gmail وDrive وPhotos ([Google One](https://support.google.com/googleone/answer/9312312)) | لا رسوم؛ حصص API فقط ([حدود Drive API](https://developers.google.com/workspace/drive/api/guides/limits)) | لا | منخفض جدًا (لا فوترة)، لكن امتلاء الحساب يوقف Gmail أيضًا | لا توجد قواعد حذف تلقائي في الطرف البعيد؛ يحذف السكربت الأقدم بنفسه | لا يوجد |
| Oracle Cloud Always Free | 20 GB لكل فئات Object Storage و50,000 طلب API شهريًا ([Oracle Free](https://www.oracle.com/cloud/free/)) | 10 TB شهريًا ([Oracle Free](https://www.oracle.com/cloud/free/)) | نعم، بطاقة للتحقق من الهوية، ولا تقبل البطاقات المسبقة الدفع أو الافتراضية ([Oracle Free](https://www.oracle.com/cloud/free/)) | منخفض إلى متوسط (حساب مدفوع لاحقًا قد يفتح الفوترة) | Lifecycle policies بعدد الأيام ([Oracle](https://docs.oracle.com/en-us/iaas/Content/Object/Tasks/usinglifecyclepolicies.htm)) | Retention rules، ويمكن قفلها نهائيًا ([Oracle](https://docs.oracle.com/en-us/iaas/Content/Object/Tasks/usingretentionrules.htm)) |
| GitHub (مستودع خاص / Releases) | الملف المفرد في المستودع حتى 100 MiB، والحجم المستحسن أقل من 1 GB ([GitHub](https://docs.github.com/en/repositories/working-with-files/managing-large-files/about-large-files-on-github))؛ ملف Release أقل من 2 GiB بلا حد إجمالي ([Releases](https://docs.github.com/en/repositories/releasing-projects-on-github/about-releases)) | Releases بلا حد معلن ([Releases](https://docs.github.com/en/repositories/releasing-projects-on-github/about-releases)) | لا | منخفض، لكن خطر شروط الاستخدام: "Git is not designed to serve as a backup tool" ([GitHub](https://docs.github.com/en/repositories/working-with-files/managing-large-files/about-large-files-on-github))، ويحق لـ GitHub تقييد الحساب عند الاستخدام المفرط ([سياسة الاستخدام](https://docs.github.com/en/site-policy/acceptable-use-policies/github-acceptable-use-policies)) | يدوي | لا |
| جهاز ثانٍ عبر sftp/rsync | مساحة قرص الجهاز | لا رسوم | لا | لا شيء | يحذف السكربت الأقدم | يمكن بلقطات النظام على الجهاز الثاني فقط |

ملاحظات:
- مستودع AGOS الحالي **عام**؛ لا تُرفع إليه أي نسخة ولو مشفرة. خيار GitHub يعني مستودعًا خاصًا منفصلًا، ولا نوصي به بسبب نص GitHub أعلاه.
- Google Drive عبر rclone يحتاج معرّف OAuth خاصًا بالمالك؛ عميل rclone المشترك يتوقف خلال 2026، والتطبيقات المتروكة في وضع Testing تنتهي صلاحية تفويضها بعد أسبوع ([rclone Drive](https://rclone.org/drive/)). أي يجب نشر تطبيق OAuth الخاص بـ AGOS، وإلا تتوقف النسخ كل أسبوع. لهذا لم نربطه افتراضيًا.

## التوصية

1. **الأساسي: Backblaze B2.** الوحيد بين خيارات التخزين السحابي الذي يقول صراحة إنه لا يحتاج بطاقة، و10 GB مجانية تكفي أكثر من 200 ضعف حاجتنا، وObject Lock مجاني يحمي النسخ حتى لو اختُرق الخادم ومفتاح الرفع.
2. **البديل: Cloudflare R2** إذا كانت لدى المالك وسيلة دفع مسجلة أصلًا في Cloudflare ويقبل ذلك. الخروج مجاني وفيه Bucket locks، لكنه بلا سقف إنفاق.
3. **بديل إضافي بلا أي مزوّد:** جهاز ثانٍ يملكه المالك عبر sftp (مجرَّب محليًا).

كل الخيارات تعمل بالكود نفسه؛ الفرق فقط في ملف `offsite.env`.

## نموذج الأمان

- التشفير على الخادم قبل الرفع بـ age (X25519 وChaCha20-Poly1305 بقطع 64 KiB مع علامة القطعة الأخيرة، والفك يجب أن يفشل إذا انتهى الملف قبل القطعة الأخيرة) ([مواصفة age](https://age-encryption.org/v1)). المزوّد لا يرى إلا نصًا مشفرًا.
- على الخادم **المفتاح العام فقط**. المفتاح الخاص عند المالك خارج الخادم، فلا يستطيع من يخترق الخادم أو حساب التخزين فك النسخ البعيدة.
- ملف الخزنة مشفر أصلًا بـ `AGOS_BYOK_KEK`، ثم يُشفر مرة ثانية بـ age (حماية مزدوجة). المفتاح `AGOS_BYOK_KEK` غير موجود في النسخة عمدًا؛ يحفظه المالك مع مفتاح age.
- مفاتيح المزوّد في `offsite.env` (صلاحية 600) فقط، ولا تُطبع: كل رسالة حالة أو خطأ تمر على أداة تحجب أي قيمة سرية (مختبر).
- مفتاح الرفع يجب أن يكون محصورًا في حاوية واحدة. لأنه يستطيع الحذف، نوصي بتفعيل Object Lock (B2) أو Bucket lock (R2) لمدة 14 يومًا، وهي أقل من مدة الاحتفاظ 30 يومًا فلا تتعارض مع التنظيف.

## ما يفعله المالك (خطوات الإعداد)

مشترك لكل الخيارات، على حاسوبه هو:
1. `age-keygen -o agos-offsite.key` ثم `age-keygen -y agos-offsite.key` لإظهار المفتاح العام `age1...`.
2. يحفظ `agos-offsite.key` و`AGOS_BYOK_KEK` ونسخة من `.env` خارج الخادم (مدير كلمات مرور + نسخة ورقية).
3. يرسل للوكيل الجذر المفتاح **العام** فقط وبيانات المزوّد أدناه (عبر الخزنة أو قناة خاصة، لا في Git ولا في تقرير).

Backblaze B2: إنشاء حساب بالبريد → B2 → Create Bucket (Private، اسم مثل `agos-backups`، تفعيل Object Lock إن رغب) → Application Keys → مفتاح مقيد بهذه الحاوية بصلاحية Read and Write → إرسال keyID وapplicationKey. اختياريًا: Caps & Alerts بسقف $0.

Cloudflare R2: لوحة Cloudflare → R2 → إضافة اشتراك R2 (يطلب وسيلة دفع) → Create bucket `agos-backups` → Manage API tokens → Object Read & Write لهذه الحاوية فقط → إرسال Account ID وAccess Key ID وSecret. اختياريًا Bucket lock 14 يومًا.

جهاز ثانٍ: مستخدم `agos` بصلاحية sftp فقط ومجلد `upload`، والمفتاح العام SSH الذي يولّده الوكيل الجذر، وبصمة مفتاح الجهاز (known_hosts).

بعد ذلك يتبع الوكيل الجذر الخطوات الدقيقة في `deploy/OFFSITE.md` (قسم Enable).

## التكلفة

صفر في الخيارات الثلاثة الموصى بها ضمن الأحجام الحالية. R2 هو الوحيد منها الذي يربط بطاقة ويمكن نظريًا أن يحاسب عند تجاوز الحصة؛ حاجتنا (~40 MB) أقل بكثير من 10 GB، والسكربت يتوقف ويُنبه عند 8 GB.

## الاختبارات (مجرَّبة محليًا)

- `tests/test_offsite_backup.py`: 11 اختبارًا (rclone وage حقيقيان، وجهة محلية).
- `tests/integration/offsite_roundtrip.sh`: 21 فحصًا في docker: `db-backup.sh` الحقيقي على pgvector → MinIO (S3) وsftp → سرد → تنزيل → تحقق → فك → `pg_restore` في قاعدة مؤقتة → تطابق عدد الصفوف، مع المفتاح الخطأ والملف المقطوع وانقطاع الشبكة والتنظيف.
- ملاحظة: صور `minio/minio` لم تعد متاحة على Docker Hub ورابط الملف التنفيذي في dl.min.io أعاد 410 وقت الاختبار، فاستُخدمت النسخة المجتمعية `pgsty/minio` (MinIO RELEASE.2026-08-04)، ثم في 2026-12-15 خلفها المُصان `pgsty/silo` (RELEASE.2026-12-07، distroless) بالواجهات ومتغيرات `MINIO_*` نفسها.
- **لم يُختبر** على R2 أو B2 أو Drive الحقيقية (يحتاج حساب المالك). هذا "يحتاج اختبار إنتاج" بعد إنشاء الحساب.
