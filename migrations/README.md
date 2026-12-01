# Migrations

ملفات SQL مرقمة تُطبق بالترتيب على قاعدة Supabase.

- `001_baseline.sql`: يوثق الجدولين `runs` و`memories` كما يتوقعهما الكود الحالي. يستخدم `if not exists`، فلا يغير قاعدة موجودة.
- `002_memory_provenance.sql`: مصدر الذاكرة (PR #398).
- `003_telegram_state.sql`: جدول جديد `public.telegram_state` لحالة Telegram الدائمة (المحادثات المعلقة، أسئلة الوكلاء، قرارات الخطط والتوضيح، رموز الربط، منع تكرار التحديثات، تسليم النتائج). إضافي فقط، ولا يغيّر أي جدول أو صف موجود. يمكن تشغيله أكثر من مرة دون أثر.
  - الأعمدة: `attempts` (عدد محاولات المعالجة أو الإرسال) و`next_at` (موعد إعادة المحاولة) والنوع `outbox` (رسائل صادرة تنتظر تأكيد Telegram)، مع فهرس `telegram_state_due`. محتوى التحديث الوارد والرسالة الصادرة يُحفظ مشفرًا (`sealed`) ويُمسح بعد الإنجاز أو الإرسال المؤكد.
  - الانتقال من SQLite: عند أول اتصال ناجح بالجدول ينسخ التطبيق كل صفوف ملف SQLite إلى Postgres (المفاتيح الموجودة تبقى كما هي)، ثم يتحقق أن كل مفتاح موجود، ثم يعيد تسمية الملف إلى `.migrated-<الوقت>` (لا يحذفه). إن فشل أي جزء يرفض التطبيق استخدام أي من المخزنين (`/health` ← `telegram_state.cutover.blocked`) ولا يتجاهل SQLite. الانقطاع أثناء النسخ يُستكمل في التشغيل التالي.
  - حد الضمان: الإرسال إلى Telegram «مرة على الأقل لكل جزء». الرسالة الطويلة تُقسم، ويُحفظ قبول كل جزء (`parts_done`) قبل إرسال التالي، فالاستعادة تكمل بعد آخر جزء مقبول. إن قبل Telegram جزءًا وانقطع التطبيق قبل حفظ قبوله يُعاد ذلك الجزء وحده مرة واحدة؛ لا تُسجل `sent` أبدًا قبل رد نجاح من Telegram (لا يوفر Telegram مفتاح idempotency).
  - التراجع: `003_telegram_state.down.sql` يحذف هذا الجدول وحده؛ `runs` و`memories` لا تُمسّان. يُفقد بالتراجع ما كان معلقًا في Telegram فقط.
  - التوافق: الكود الجديد على قاعدة بلا 003 يعمل ويحفظ الحالة في ملف SQLite على وحدة البيانات (`/health` ← `telegram_state.backend = "sqlite"` و`reason = "migration_003_not_applied"`). بعد تطبيق 003 أعد تشغيل التطبيق لينتقل إلى Postgres. الكود القديم يتجاهل الجدول.
  - الصلاحيات: RLS مفعّل بلا سياسات، مثل `runs` و`memories`. الصلاحيات صريحة في الملف ولا تعتمد على الإعدادات الافتراضية: يُسحب من `service_role` (الدور الذي يستخدمه PostgREST مع مفتاح الخدمة، ويتجاوز RLS) كل ما قد يكون أخذه عبر Default Privileges (`revoke all`)، ثم يُمنح select/insert/update/delete فقط، و`anon` و`authenticated` تُسحب منهما كل الصلاحيات؛ كل دور يُمسّ فقط إن كان موجودًا. اختبار `test_migration_grants_service_role_exactly_four_privileges_whatever_the_defaults` يثبت ذلك على Postgres وPostgREST حقيقيين في حالتين: Default Privileges أوسع (ALL لـ service_role وanon وauthenticated) وبلا Default Privileges. واختبار المقارنة `test_without_the_revoke_the_wider_defaults_would_leak_into_service_role` يثبت أن حذف سطر `revoke` يترك لـ service_role سبع صلاحيات. على الإنتاج: بعد التطبيق شغّل `deploy/p1_1_verify.sh grants` ثم `probe` (انظر `deploy/P1-1_PRODUCTION_CHECKS.md`). إن كان اسم الدور في الإنتاج غير `service_role` فالتحقق يظهر ذلك ولا يُفترض.
  - الاختبار: `tests/test_tg_state_postgres.py` يطبق 001 و002 و003 على Postgres حقيقي مع PostgREST 12.2.3، ويشغل 003 مرتين، ثم التراجع مرتين، ثم 003 من جديد.

**قاعدة:** لا يُطبق أي ملف على قاعدة الإنتاج دون موافقة المالك الصريحة.

للتطبيق، افتح Supabase ← SQL Editor ← الصق محتوى الملف ← Run. للتراجع عن 003 الصق محتوى `003_telegram_state.down.sql` بالطريقة نفسها.
