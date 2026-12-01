# P1-1: فحوصات الإنتاج (يشغّلها المالك فقط)

الحالة الحالية لهذه البنود: **UNVERIFIED**. لا يملك المطوّر وصولًا إلى الخادم، والنتائج أدناه لا تُعدّ مثبتة حتى يرفق المالك ملفات الإيصال.

كل خطوة تكتب مخرجاتها وبصمتها (sha256) في `receipts/p1_1_<step>_<UTC>.txt`. لا يطبع السكربت أي سر، ولا يعيد تشغيل أي حاوية، ولا يغيّر أي إعداد.

## 1. التخزين (قراءة فقط، قبل 003 أو بدونه)

```sh
cd /opt/agos-project && sudo bash deploy/p1_1_verify.sh storage
```

يعرض الفحص:

- `docker inspect … .Mounts` للحاوية `app`.
- `findmnt -T` لمجلد ملف SQLite داخل الحاوية.
- ما إذا كان المجلد قابلًا للكتابة لمستخدم التطبيق.
- `/health` ← `telegram_state`.

**المقبول:**

- المجلد (الافتراضي `/data/vault`) على bind mount أو volume، وليس `overlay` أو `tmpfs`.
- `writable=yes`.
- `sqlite_storage.persistent = true`.

ملاحظة: `deploy/BACKUPS.md` يذكر `./data/vault:/vault:ro` لحاوية النسخ الاحتياطي، وهذا دليل غير مباشر فقط؛ الفحص هو الإيصال.

## 2. الصلاحيات (قراءة فقط، بعد أن يطبّق المالك 003 بنفسه)

```sh
sudo bash deploy/p1_1_verify.sh grants
```

**المقبول:**

- `table=telegram_state` (أو `table=public.telegram_state` حسب search_path)، و`rls=true`، و`policies=0`.
- في «full ACL»: لا سطر `PUBLIC`، ولا يظهر لـ service_role إلا DELETE,INSERT,SELECT,UPDATE.
- الدور الذي يستخدمه PostgREST مع مفتاح الخدمة يملك select/insert/update/delete فقط، أي `truncate=false` و`references=false` و`trigger=false`.
- `anon` و`authenticated` لا يملكان شيئًا: كل القيم `false`، وهي صلاحيات فعلية تشمل الموروث من PUBLIC ومن عضوية الأدوار.
- `public_privileges=none`: لا صلاحية ممنوحة لـ PUBLIC، لأن ما يُمنح لـ PUBLIC يرثه كل دور.
- أسطر الحكم: `verdict anon=yes`، و`verdict authenticated=yes`، و`verdict service_role=yes`. الصلاحيات المفحوصة تتبع إصدار الخادم (سطر `## checked:`)، وتشمل `maintain` على Postgres 17+.
- سطر العضويات: يُفضّل أن يكون `none`. إن ظهر دور فيه (`service_role <- X`) ومعه `verdict ...=NO`، فمصدر الصلاحية الزائدة هو منح الدور X عبر العضوية. لا تزيلها Migration 003، ومعالجتها قرار للمالك.

إن كان دور مفتاح الخدمة في هذا الخادم باسم آخر غير `service_role` فسيظهر ذلك هنا. في هذه الحالة يجب منحه الصلاحيات الأربع صراحة بموافقة المالك، لا افتراضها.

## 3. اختبار كتابة وقراءة فعلي من التطبيق (بعد 003)

```sh
sudo bash deploy/p1_1_verify.sh probe
```

يشغّل `python -m app.tg_state probe` داخل حاوية التطبيق بإعداداتها الإنتاجية نفسها. يكتب صفًا مؤقتًا `probe:<ms>` ثم يقرؤه ويحدّثه ويحذفه، وينتهي الصف تلقائيًا خلال 10 دقائق في كل الأحوال.

**المقبول:**

- `"backend": "postgres"`.
- `"ok": true`.
- `probe_rows_left=0`.

إن ظهر `_SchemaMissing` مباشرة بعد التطبيق، فذلك لأن PostgREST لم يُعد تحميل مخطّطه بعد. أعد الخطوة بعد ثوانٍ.

## ما لا يفعله هذا الملف

- لا يطبّق Migration 003؛ تطبيقه قرار المالك وحده.
- لا يدمج أي PR.
- لا يغيّر بيانات الإنتاج: صف الاختبار وحده يُكتب ثم يُحذف.
