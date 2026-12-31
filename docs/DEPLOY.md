# نشر AGOS على الخادم

النطاق: `/opt/agos-project` فقط، ومشروع Compose المسمى `agos`، والمنفذ `127.0.0.1:8090`. الحدود الكاملة في
[`docs/ops/SERVER_ACCESS.md`](ops/SERVER_ACCESS.md).

> **تحذير: لا تستخدم `up -d` بدون `--no-deps` عند تحديث التطبيق فقط — قد يعيد إنشاء `db` ضمن سلسلة الاعتماديات.**
>
> الأمر الوحيد المسموح لتحديث التطبيق هو `sudo docker compose -p agos up -d --no-deps app`.
>
> **ما حدث فعلًا في 2026-12-24:** الأمر `up -d app runner` (بدون `--no-deps`) أعاد إنشاء حاوية `db`. البيانات سليمة لأنها في bind mount (`data/pgdata`)، وتحققتُ من الجداول الـ23، لكن الخطر حقيقي.

## الطريقة المعتمدة: سكربت واحد

```bash
cd /opt/agos-project
bash app-src/scripts/deploy.sh --check   # فحص مسبق فقط، لا يغيّر شيئًا
bash app-src/scripts/deploy.sh           # النشر
```

ينفّذ `scripts/deploy.sh` الخطوات التالية بالترتيب، ويتوقف عند أول فشل:

1. **فحص مسبق** بـ`sudo docker compose -p agos ps`. يسجل وقت إنشاء حاوية `db`، ويتوقف إن لم تكن تعمل.
2. يتأكد أن `runs_live = 0` من `/api/admin/health`، عبر طلب داخل حاوية التطبيق بمتغيرها `AGOS_ADMIN_CODE`. لا يُطبع الرمز ولا يُمرَّر في سطر أوامر.
3. **نسخ احتياطية** بصلاحية 600 (`umask 077`):
   - `backups/agos_predeploy_<ts>.sql` من `pg_dump`، ويُرفض الملف الفارغ.
   - `env_predeploy_<ts>`.
   - `compose_predeploy_<ts>.yml`.
   - `prev_commit_<ts>`.
4. يحدّث الكود بـ`git -C app-src pull --ff-only origin main`.
5. يبني الصورة ويمرر الـcommit:
   ```bash
   sudo docker compose -p agos build --build-arg AGOS_BUILD_COMMIT=<HEAD> --build-arg AGOS_BUILD_TIME=<now> app
   ```
6. يستبدل حاوية التطبيق وحدها:
   ```bash
   sudo docker compose -p agos up -d --no-deps app
   ```
7. **تحقق بعد النشر:**
   - `/health` يعيد ok.
   - وقت إنشاء `db` لم يتغير، وإلا يتوقف ويطلب التحقيق.
   - `build.commit` في `/api/admin/health` يساوي الـcommit المنشور وليس `unknown`.

## الطريقة اليدوية (الخطوات نفسها)

```bash
cd /opt/agos-project && ts=$(date -u +%Y%m%dT%H%M%SZ) && umask 077
sudo docker compose -p agos ps                                  # فحص مسبق: سجّل حالة db
sudo docker inspect -f '{{.Created}}' $(sudo docker compose -p agos ps -q db)
sudo docker compose -p agos exec -T db pg_dump -U agos_admin -d agos -n public -n agos > backups/agos_predeploy_$ts.sql
install -m 600 .env backups/env_predeploy_$ts
git -C app-src rev-parse HEAD > backups/prev_commit_$ts && git -C app-src pull --ff-only origin main
sudo docker compose -p agos build --build-arg AGOS_BUILD_COMMIT=$(git -C app-src rev-parse HEAD) \
     --build-arg AGOS_BUILD_TIME=$(date -u +%FT%TZ) app
sudo docker compose -p agos up -d --no-deps app
sudo docker inspect -f '{{.Created}}' $(sudo docker compose -p agos ps -q db)   # يجب أن يطابق ما قبله
```

## حالة سياسة الأدوات (`AGOS_POLICY_STATE_DIR`)

هذا المتغير إلزامي في الإنتاج. يجب أن يشير إلى volume منفصل خارج `data/vault`، يملكه uid ‏10001 بصلاحية 700. يرد `/ready` بـ503 في ثلاث حالات: إن لم يُضبط، أو لم يكن قابلًا للكتابة، أو كان داخل مجلد الخزنة.

بعد أول نشر بهذا التغيير، يشغّل المالك مرة واحدة:

```bash
sudo docker compose -p agos exec app python -m app.cli policy init --force
```

قبل ذلك تُحظر كل أداة ليست `read`، ومنها ضبط Telegram. التفاصيل وتعريف compose في [`deploy/POLICY_STATE.md`](../deploy/POLICY_STATE.md).

## التراجع

```bash
git -C app-src checkout $(cat backups/prev_commit_<ts>)
sudo docker compose -p agos build --build-arg AGOS_BUILD_COMMIT=$(git -C app-src rev-parse HEAD) app
sudo docker compose -p agos up -d --no-deps app
```

## المشغّل الخاص

يُنشر المشغّل الخاص بإجراء مستقل: [`docs/RUNNER_DEPLOY.md`](RUNNER_DEPLOY.md) و`scripts/deploy_runner.sh`، بالأمر `up -d --no-deps runner`.

## إعادة إنشاء `db` (إجراء منفصل بموافقة المالك)

لا يحدث هذا ضمن نشر التطبيق أبدًا. يلزم فقط عند تغيير صورة PostgreSQL أو إعداداتها، وبعد **موافقة صريحة من المالك**.

1. `runs_live = 0`.
2. **نسخة احتياطية إلزامية** يُتحقق منها قبل أي خطوة:
   ```bash
   sudo docker compose -p agos exec -T db pg_dump -U agos_admin -d agos -n public -n agos > backups/agos_predb_$ts.sql
   ```
   ثم `test -s` على الملف، و`head` للتأكد من أنه dump حقيقي.
3. نسخة من `data/pgdata` بـ`sudo cp -a data/pgdata backups/pgdata_predb_$ts` إن سمحت المساحة.
4. `sudo docker compose -p agos up -d --no-deps db`. لا تستخدم `down -v` أبدًا، ولا تحذف أي volume.
5. تحقق من عدد الجداول ومن الصفوف الأخيرة في `runs`، ثم أعد تشغيل التطبيق بـ`up -d --no-deps app`.

## اختبار

`tests/test_deploy_guide.py` يفحص كل ملفات `docs/` و`deploy/` و`scripts/`: كل `docker compose ... up -d` يجب أن يحمل `--no-deps`. ويتحقق أيضًا من أن السكربت يقارن وقت إنشاء `db` قبل النشر وبعده، ويرفض `build.commit = unknown`.
