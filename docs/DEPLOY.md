# نشر AGOS على الخادم

النطاق: `/opt/agos-project` فقط، ومشروع Compose المسمى `agos`، والمنفذ `127.0.0.1:8090`. الحدود الكاملة في
[`docs/ops/SERVER_ACCESS.md`](ops/SERVER_ACCESS.md).

> **تحذير: لا تستخدم `up -d` بدون `--no-deps` عند تحديث التطبيق فقط — قد يعيد إنشاء `db` ضمن سلسلة الاعتماديات.**
>
> الأمر الوحيد المسموح لتحديث التطبيق هو `sudo docker compose -p agos up -d --no-deps app`.
>
> **ما حدث فعلًا في 2026-12-24:** الأمر `up -d app runner` (بدون `--no-deps`) أعاد إنشاء حاوية `db`. البيانات سليمة لأنها في bind mount (`data/pgdata`)، وتحققتُ من الجداول الـ23، لكن الخطر حقيقي.

## الطريقة المعتمدة: سكربت واحد، وصورة بنتها CI

منذ AUDIT_24 G-H3 لا يبني الخادم صورة التطبيق. تبني CI (المهمة `app-image` في `ci.yml`) الصورة من commit على `main` بعد نجاح `test` و`supply-chain`، وترفعها إلى `ghcr.io/vxxxvy/all-hand:sha-<commit>`، وتوقّع المهمة `app-image-attest` بصمتها. يتحقق `evidence-scan` في المستودع الخاص من التوقيع، ويفحص تلك البصمة نفسها، ويسجلها في `manifest.json` تحت المفتاح `app_image`. التفاصيل في [`docs/ops/IMAGE_BY_DIGEST.md`](ops/IMAGE_BY_DIGEST.md).

```bash
cd /opt/agos-project
bash app-src/scripts/deploy.sh --evidence-commit <sha> --manifest-path scans/<commit>/rescan-<UTC>/manifest.json --check   # فحص فقط
bash app-src/scripts/deploy.sh --evidence-commit <sha> --manifest-path scans/<commit>/rescan-<UTC>/manifest.json           # النشر
```

`<sha>` هو commit في All-hand-evidence على فرع `evidence` (الـcommit الذي أضاف فيه `evidence-scan` الملف)، و`--manifest-path` مسار الملف فيه. يقرأ السكربت الملف بنفسه بـgit من نسخة All-hand-evidence على الخادم (`evidence/` بجانب `.env`، أو `$AGOS_EVIDENCE_DIR`)، ولا يقبل ملفًا يقدمه المشغّل (REVIEW_14 §3-3). يحتاج الخادم لذلك إلى نسخة من All-hand-evidence بمفتاح قراءة فقط، وإلى `gh` مع رمز يقرأ attestations، ولم يُجهَّز أي منهما بعد (الإنتاج مجمّد، والقرار للمالك).

ينفّذ `scripts/deploy.sh` الخطوات التالية بالترتيب، ويتوقف عند أول فشل:

1. **الصورة:**
   - يتأكد أن `origin` لنسخة الأدلة هو `vxxxvy/All-hand-evidence`، ويجلب فرع `evidence`، ويرفض commit ليس عليه.
   - يقرأ الملف بـ`git show <sha>:<path>`. يقبله `scripts/app_image_manifest.py` إن كان لـ`vxxxvy/All-hand` من نوع `rescan`، وكان commit الملف هو commit مساره، وفيه `app_image` بالصورة `ghcr.io/vxxxvy/all-hand` وبصمة `sha256:`.
   - ثم يتحقق بنفسه، قبل أي `docker pull`، من أصل البصمة:
     ```bash
     gh attestation verify oci://ghcr.io/vxxxvy/all-hand@<digest> --repo vxxxvy/All-hand \
       --signer-workflow vxxxvy/All-hand/.github/workflows/ci.yml --source-ref refs/heads/main \
       --source-digest <commit> --deny-self-hosted-runners
     ```
     ويتوقف إن فشل. الحقلان `attestation` و`scanned` في الملف ادعاءان، ولا يُعتمد عليهما في ذلك.
   - ثم يرفض ملف Compose إن كان فيه `build:` للتطبيق، أو لم تكن صورته `${AGOS_APP_IMAGE}`.
2. **فحص مسبق** بـ`sudo docker compose -p agos ps`. يسجل وقت إنشاء حاوية `db`، ويتوقف إن لم تكن تعمل.
3. يتأكد أن `AGOS_ENV=production` صريح في `.env`، وأن `runs_live = 0` من `/api/admin/health` عبر طلب داخل حاوية التطبيق بمتغيرها `AGOS_ADMIN_CODE`. لا يُطبع الرمز ولا يُمرَّر في سطر أوامر.
4. **نسخ احتياطية** بصلاحية 600 (`umask 077`):
   - `backups/agos_predeploy_<ts>.sql` من `pg_dump`، ويُرفض الملف الفارغ.
   - `env_predeploy_<ts>`.
   - `compose_predeploy_<ts>.yml`.
   - `app-image_predeploy_<ts>.env` إن وُجد.
   - `prev_commit_<ts>`.
5. يجلب `main`، ويتحقق أن commit الـmanifest عليه، ثم `git -C app-src checkout --detach <commit>`.
6. `sudo docker pull <image>@<digest>`، ثم يتحقق أن وسم `org.opencontainers.image.revision` وأن `AGOS_BUILD_COMMIT` في الصورة يساويان الـcommit.
7. يكتب `app-image.env` (`AGOS_APP_IMAGE=<image>@<digest>`)، ثم يستبدل حاوية التطبيق وحدها:
   ```bash
   sudo docker compose -p agos --env-file .env --env-file app-image.env up -d --no-deps --pull never app
   ```
8. **تحقق بعد النشر:**
   - `/health` يعيد ok.
   - وقت إنشاء `db` لم يتغير، وإلا يتوقف ويطلب التحقيق.
   - `build.commit` يساوي الـcommit المنشور وليس `unknown`.
   - الحاوية تشغّل الصورة المثبتة نفسها.

**قالب Compose:** في المستودع الخاص `deploy/docker-compose.production.yml`، بلا أسرار. خدمة `app` فيه بلا `build:` وصورتها `${AGOS_APP_IMAGE:?}`. كل أمر `docker compose` يدوي يحتاج إذن `--env-file .env --env-file app-image.env`.

**أول نشر بهذه الطريقة:** السكربت القديم على الخادم يبني محليًا. لذا يُجلب السكربت الجديد أولًا بـ`git -C app-src fetch origin main && git -C app-src checkout --detach <commit>`، ويُستبدل `docker-compose.yml` بالقالب (تبقى نسخته في `backups/`)، ثم يُشغَّل الأمر أعلاه. هذا قرار المالك؛ الإنتاج مجمّد بالتوجيه 10.

## التراجع

```bash
install -m 644 backups/app-image_predeploy_<ts>.env app-image.env
git -C app-src checkout --detach $(cat backups/prev_commit_<ts>)
sudo docker compose -p agos --env-file .env --env-file app-image.env up -d --no-deps --pull never app
```

لا يُبنى شيء عند التراجع. الصورة السابقة موجودة محليًا، وما زالت في GHCR بالبصمة نفسها.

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
