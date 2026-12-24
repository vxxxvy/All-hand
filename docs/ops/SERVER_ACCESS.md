# الوصول إلى خادم AGOS — حدود صارمة (بدون أسرار)

> **تحذير:** الخادم `moot` مشترك ويستضيف مشاريع أخرى (منها منصة وَصْلَة). صلاحية أي وكيل يعمل على AGOS محصورة في:
> `/opt/agos-project`، ومشروع Compose المسمى `agos` (الحاويات `agos-*`)، والشبكة `agos_net`، والمنفذ `127.0.0.1:8090`، والنطاق `agos.waslareev.dpdns.org`.
> ممنوع فتح أي مجلد آخر في `/opt` أو `/root`، أو لمس أي حاوية خارج `agos-*`، أو `docker compose down -v`، أو `docker system prune`، أو إعادة تشغيل الخادم، أو تعديل النفق أو الشبكات أو الجدار الناري. إن لم يكن أثر الأمر محصورًا في AGOS بيقين، فلا تنفذه واسأل المالك.

## أين بيانات الوصول
- **الدليل الكامل (فيه مفتاح SSH):** «دليل الوصول — مشروع AGOS، الإصدار 3». عند المالك، ونسخة منه على الخادم في `/opt/agos-project/agos-access-guide.md` (صلاحيات 600). **لا يُرفع إلى هذا المستودع لأنه عام.**
- طريقة الاتصال: `cloudflared` + `ssh` إلى `ssh.waslareev.dpdns.org` بالمستخدم `wasla` والمفتاح `~/.ssh/wasla_deploy`. جُرّبت ونجحت في 2026-11-30.
- من دليل وَصْلَة لم يُنقل إلا قسم SSH؛ لا يُستخدم شيء آخر منه.

## النشر الآمن (مختصر)
> الإجراء الكامل والمعتمد في [`docs/DEPLOY.md`](../DEPLOY.md) (السكربت `scripts/deploy.sh`). **لا تستخدم `up -d` بدون `--no-deps` عند تحديث التطبيق فقط — قد يعيد إنشاء `db` ضمن سلسلة الاعتماديات.**

1. `runs_live` = 0 من تشخيص المالك (`/health` العام يعيد `{"status":"ok"}` فقط منذ فصل الفحص العام عن التشخيص):
   `sudo docker compose -p agos exec -T app python -c 'import json,os,urllib.request; rq=urllib.request.Request("http://127.0.0.1:8000/api/admin/health", headers={"X-Admin-Code": os.environ["AGOS_ADMIN_CODE"]}); h=json.load(urllib.request.urlopen(rq, timeout=10)); print(h["runs_live"], h["build"])'`
2. `pg_dump` إلى `backups/agos_predeploy_<ts>.sql` **مع `umask 077`** (أو `chmod 600` بعده؛ النسخ السابقة خرجت بصلاحية 664)، ونسخة من `.env` (`install -m 600`)، وحفظ الـcommit الحالي في `backups/prev_commit_<ts>`.
3. `git pull --ff-only origin main` في `app-src`، ثم
   `sudo docker compose -p agos build --build-arg AGOS_BUILD_COMMIT=$(git -C app-src rev-parse HEAD) --build-arg AGOS_BUILD_TIME=$(date -u +%FT%TZ) app && sudo docker compose -p agos up -d --no-deps app`
   (إن كان ملف compose يعرّف `build.args` فمرّرها هناك).
4. تحقق: `/health` = `{"status":"ok"}`، و`build.commit` في `/api/admin/health` يساوي الـcommit المنشور (دليل بالمحتوى لا افتراض)، و`/api/formats` والواجهة.
5. التراجع: `git checkout <prev_commit>` ثم build و`up -d --no-deps app`.

## سجل النشر
| التاريخ (UTC) | من → إلى | النسخة الاحتياطية | النتيجة |
|---|---|---|---|
| 2026-11-30 08:24 | `a0f9176a` (#472) → `a19933cb` (#475) | `agos_predeploy_20261130T082431Z.sql` | `/health` ok، الصيغ الست true، `auto_resume` مفعّل |
| 2026-11-30 08:50 | `a19933cb` (#475) → `d766d4ae` (#476 واجهة v3، #477 حظر الحصة الدائم) | `agos_predeploy_20261130T085027Z.sql` | `/health` ok، الحظر قُرئ من القاعدة بعد إعادة التشغيل (free_hold_until=1796084809) ولم يُستأنف شيء مبكرًا، الواجهة الجديدة تعمل على الموقع العام بلا أخطاء JS ولا تجاوز عرض عند 390px |
| 2026-11-30 09:53 | `8b4a0035` (#478) → `6b8132e8` (#479 واجهة v4 بـshadcn/ui + دخول المالك برمز Telegram) | `agos_predeploy_20261130T095353Z.sql` | `/health` ok، `/api/auth/state` enabled=true وبوت agos_a_bot، `/api/runs` يرجع 401 بلا جلسة (محليًا وعلنًا)، `/classic` 200، طلب رمز لمعرّف المالك أُرسل فعلًا (sent=true) ومعرّف آخر رُفض |
| 2026-11-30 10:00 | `6b8132e8` (#479) → `68a976e1` (#481 مسار الطوارئ X-Admin-Code) | `agos_predeploy_20261130T100053Z.sql` | `/health` ok، `X-Admin-Code` يفتح `/api/admin/session` (200) و`/api/runs` بلا جلسة 401 |
| 2026-11-30 21:00 | `68a976e1` (#481) → `5cdf0792` (#482 عمليات AGOS، الحسابات، استقبال الأسرار من Telegram) | `agos_predeploy_20261130T210002Z.sql` (نُقلت إلى `backups/quarantine/` لأنها تحوي بيانات حادثة 40ba70b3b0e5) | `/health` ok، `/api/accounts` و`/api/runs` يرجعان 401 بلا جلسة، الواجهة الجديدة تُقدَّم علنًا، الكاشف يعمل داخل الحاوية. لم يُجرَّب استقبال سر حقيقي من Telegram |
