# نشر المشغّل الخاص (runner)

كود المشغّل في المستودع الخاص [`vxxxvy/All-hand-private`](https://github.com/vxxxvy/All-hand-private)، في المجلد `runner/`،
وعقده في [`PRIVATE_RUNNER.md`](PRIVATE_RUNNER.md). على الخادم يُبنى من `/opt/agos-project/runner-src/runner`، والملف
`runner-src/REVISION` يحفظ الـcommit المنشور. الخدمة `runner` على شبكة داخلية بلا مخرج، وبلا أسرار عدا مفتاح HMAC
المشترك مع التطبيق. هذا المفتاح في الملف `runner_key` (مالكه root، بصلاحية 0400)، يُركَّب للقراءة فقط في
`/run/secrets/runner_key` ويُدلّ عليه بـ`AGOS_RUNNER_KEY_FILE`. يقرؤه العداء كـroot ثم ينزل نهائيًا إلى uid 10001، فلا
يراه أي job ولا أي عملية `docker exec`. لم يعد في `runner.env` ولا في بيئة الحاوية، وليس في المستودع ولا في
ملف compose. وملف compose نفسه ليس في المستودع: هو على الخادم في `/opt/agos-project/docker-compose.yml`. خطوات الانتقال من `runner.env` في [`PRIVATE_RUNNER.md`](PRIVATE_RUNNER.md) (Migrating from
`env_file`). **الترتيب:** العداء أولًا ثم التطبيق، لأن التطبيق الجديد يشترط التوقيع الثاني الذي يرسله العداء الجديد فقط.

**بديل حماية الفرع:** المستودع الخاص بلا branch protection (خطة GitHub المجانية). لذلك لا ينشر السكربت commit إلا إذا
أكد GitHub ثلاثة شروط (`scripts/runner_deploy_gate.py`، AUDIT_24 G-M6):
1. أن الـcommit هو رأس pull request مدموج أو commit الدمج نفسه.
2. أن على هذا الطلب مراجعة `APPROVED` من حساب مُدرَج في ملف `REVIEWERS` على فرع main في `vxxxvy/All-hand` وغير مؤلفه،
   على رأسه الأخير، ولم تنسخها بعدها مراجعة أحدث من المراجع
   نفسه (`CHANGES_REQUESTED` أو `DISMISSED`). الدمج وحده لم يعد كافيًا: من يملك صلاحية الكتابة كان يستطيع أن يفتح طلبًا
   ويدمجه بنفسه. ولا يكفي أي حساب آخر له صلاحية الكتابة (REVIEW_14 §3-4). ويُقرأ الملف عبر API من main، لا من نسخة
   محلية، وإن غاب أو كان فارغًا أو تالفًا يُرفض كل نشر.
3. أن آخر تشغيل لوظيفة CI ‏`test` على الـcommit نجح، بحسب وقت البدء عبر كل الإعادات. كان السكربت يأخذ أول نتيجة.

ويحتاج ذلك `gh` على جهاز المشغّل. وأي خطأ في القراءة، أو صفحة قد تكون مقتطعة (100 عنصر)، يعني رفض النشر. والتجاوز للمالك فقط، ويحتاج
الأمرين معًا: `AGOS_DEPLOY_UNREVIEWED=1` والخيار `--owner-override`. وأحدهما وحده يرفض النشر. وقبل أي خطوة على الخادم
يُكتب سطر في `backups/unreviewed_deploys.log` فيه الوقت (UTC) والـcommit والمشغّل (`id -un@hostname`)، وإن تعذرت الكتابة لا
يُنشر شيء.

**القاعدة:** لا يُخزَّن على الخادم ولا في أي مستودع أي مفتاح أو token لـGitHub. المشغّل يُنشر بالأمر
`sudo docker compose -p agos up -d --no-deps runner` فقط، ولا يمس `db` ولا التطبيق.

## الخيارات

| الخيار | كيف يعمل | الحالة |
|---|---|---|
| (أ) GitHub App بصلاحية قراءة على المستودع الخاص فقط | الخادم يطلب token قصير العمر (ساعة) عند كل نشر، بمفتاح App خاص | **يحتاج المالك**: إنشاء App وتثبيتها يتمان من حساب المالك على GitHub. ومفتاح الـApp سيكون سرًا على الخادم، فيحتاج مكانًا مقبولًا له، مثل ملف 600 خارج المشروع |
| (ب) webhook من CI موقّع بـHMAC | CI في المستودع الخاص يبني الصورة ثم يستدعي نقطة نشر على الخادم بتوقيع HMAC | **يحتاج المالك**: يتطلب نقطة دخول جديدة على الخادم عبر النفق، وتغيير النفق أو cloudflared ممنوع علينا. ويتطلب سرًا في إعدادات CI |
| (ج) deploy key ثانٍ للقراءة | مفتاح SSH للقراءة فقط على المستودع الخاص، محفوظ على الخادم | **غير متاح**: مفاتيح النشر معطلة في الحساب (GitHub أعاد 422 عند الإضافة في التوجيه الثاني). ويترك سرًا دائمًا على الخادم |
| (د) سكربت نشر من جهاز المشغّل | `scripts/deploy_runner.sh`: يأخذ `git archive` لـcommit مثبت من نسخة محلية، وينقله عبر ssh، ويتحقق منه بـsha256 على الخادم، ثم يبني ويستبدل `runner` وحده | **المعتمد الآن**: لا أسرار جديدة، والخادم لا يصل إلى GitHub أصلًا |

**القرار:** (د) هو المطبق والمختبر. للانتقال إلى (أ) أو (ب) يلزم المالك أن:
1. ينشئ GitHub App على `vxxxvy` بصلاحية `contents: read` على `All-hand-private` فقط، ويثبتها.
2. أو يوافق على نقطة webhook جديدة، وما يتبعها من تغيير في النفق.

لا نحاول تجاوز هذا.

## الاستخدام (الخيار د)

من جهاز فيه نسخة من المستودع الخاص، ووصول ssh باسم `agos-server`:

```bash
scripts/deploy_runner.sh ~/All-hand-private                # آخر origin/main
scripts/deploy_runner.sh ~/All-hand-private 9493026        # commit محدد
scripts/deploy_runner.sh ~/All-hand-private origin/main --pin   # ويثبت AGOS_RUNNER_CONTRACT الجديد في .env
```

ماذا يفعل:
1. يتحقق أن الـcommit من PR مدموج وأن CI نجح عليه، ثم ينشئ `git archive` لمجلد `runner/` منه، ويحسب sha256 للأرشيف ولـ`contract.json`.
2. على الخادم:
   - فحص مسبق بـ`ps`، وتسجيل وقت إنشاء `db`.
   - التحقق من sha256 للأرشيف بعد وصوله.
   - نقل النسخة القديمة إلى `backups/runner-src_prev_<ts>`، وكتابة `REVISION`.
3. `sudo docker compose -p agos build runner` ثم `sudo docker compose -p agos up -d --no-deps runner`.
4. التحقق:
   - الحالة healthy.
   - السجل يذكر `contract <sha16> egress none`.
   - والسجل يذكر `key: file, then uid 10001; uid 10001; seccomp on; reaper on`، وبيئة الحاوية خالية من المفتاح.
   - `runner/tests/smoke_image.py` يعمل داخل الحاوية كـroot (`exec -u 0`) ويقرأ ملف المفتاح بنفسه، فلا يمر المفتاح في سطر أوامر. ويتحقق من التوقيع الثاني ومن صد هجمات التدقيق (قراءة `/proc/1/environ`، وsocket شبكي، والإفلات بـsetsid).
   - وقت إنشاء `db` لم يتغير.
5. مع `--pin`:
   - نسخة من `.env` إلى `backups/env_prerunnerpin_<ts>`.
   - تحديث `AGOS_RUNNER_CONTRACT`.
   - بعدها يجب نشر التطبيق بـ`scripts/deploy.sh`، الذي يعيد إنشاء التطبيق بـ`--no-deps` ليقرأ القيمة الجديدة.

   حتى يُنشر التطبيق، ترفض أدوات `local:` و`oss:` و`pip:` بخطأ `contract_mismatch`، وهذا مقصود: التطبيق لا يثق بمشغّل
   لا يطابق عقده. لذلك ينفَّذ السكربت والتطبيق متتاليين و`runs_live = 0`.

## ترتيب النشر عند تغيير العقد

1. دمج PR المستودع الخاص، وCI أخضر (اختبارات المشغّل وsmoke داخل الصورة بلا شبكة).
2. `scripts/deploy_runner.sh <clone> origin/main --pin`.
3. `bash app-src/scripts/deploy.sh` على الخادم ([`DEPLOY.md`](DEPLOY.md)).
4. `POST /api/admin/runner/ping` ينجح، لأن ping يرفض بـ`contract_mismatch` أي مشغّل لا يطابق العقد المثبت. و`build.commit` في `/api/admin/health` يساوي main.

## التراجع

```bash
# على الخادم
mv runner-src runner-src.bad && mv backups/runner-src_prev_<ts> runner-src
sudo docker compose -p agos build runner && sudo docker compose -p agos up -d --no-deps runner
install -m 600 backups/env_prerunnerpin_<ts> .env      # إن كان العقد قد تغيّر
bash app-src/scripts/deploy.sh
```
