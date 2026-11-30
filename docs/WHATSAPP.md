# AGOS WhatsApp (WhatsApp Cloud API الرسمية)

الحالة: **مبني ومختبر محليًا** ضد خادم Graph API وهمي. **يحتاج اختبار إنتاج** (رفض الطلبات غير الموقعة فقط)، و**يحتاج المالك** (حساب Meta وأسرار) لأي تشغيل حقيقي. **لا يحتاج مالًا** ما دام `WHATSAPP_ALLOW_PAID` غير مضبوط. الحقائق والمصادر في [`docs/research/WHATSAPP_CLOUD_API.md`](research/WHATSAPP_CLOUD_API.md).

## الخيارات التي قورنت

| الخيار | القرار |
|---|---|
| WhatsApp Cloud API الرسمية (Meta تستضيف) | **مختار**: رسمي، بلا خادم إضافي، webhook موقّع. |
| استضافة ذاتية (On-Premises) | تحتاج خادمًا وتشغيلًا إضافيًا. مرفوض. |
| مزود وسيط (Twilio وغيره) | رسوم إضافية فوق رسوم Meta وحساب جديد. مرفوض (لا خدمات مدفوعة). |
| أتمتة WhatsApp Web غير الرسمية | **ممنوعة** (تخالف الشروط وتعرض الرقم للحظر). |

## التصميم

- وحدة جديدة `app/whatsapp.py` (router خاص بها). تعديلات صغيرة فقط: `app/main.py` (تسجيل الـ router وحقل `whatsapp` في `/health`)، `app/approvals.py` (نوع `whatsapp.send`)، `app/admin.py` (تنفيذ الموافقة)، `app/vault.py` (أسماء الأسرار)، `web/*` (قسم WhatsApp).
- التخزين: ملف `whatsapp.json` بجانب الخزنة (`/data/vault/whatsapp.json`، أو `AGOS_WHATSAPP_PATH`)، صلاحيات 600، كتابة ذرية. **لا قاعدة بيانات ولا migration.** يحتفظ بآخر 2000 رسالة واردة و2000 حالة و5000 معرّف لمنع التكرار، ونوافذ 24 ساعة لكل رقم، وعدادات يومية وشهرية، وسجل ما أُرسل.
- الميزة **معطلة** حتى توجد في الخزنة الأسرار الأربعة: `WHATSAPP_TOKEN` و`WHATSAPP_PHONE_NUMBER_ID` و`WHATSAPP_APP_SECRET` و`WHATSAPP_VERIFY_TOKEN`. أُضيفت إلى قائمة الأسماء المعروفة في الخزنة مع `WHATSAPP_ALLOW_PAID` (الاسم القديم `WHATSAPP_ACCESS_TOKEN` بقي في القائمة كما هو ولا يُستخدم).

### المسارات

| المسار | الحماية | الوظيفة |
|---|---|---|
| `GET /api/whatsapp/webhook` | `hub.verify_token` (مقارنة ثابتة الزمن) | يعيد `hub.challenge` نصًا عند التطابق و`hub.mode=subscribe`؛ وإلا 403. يرفض challenge ليس رمزًا بسيطًا (400) فلا يعكس HTML. معطل → 403. |
| `POST /api/whatsapp/webhook` | `X-Hub-Signature-256` HMAC-SHA256 بـ App Secret على الجسم الخام، `hmac.compare_digest` | معطل → 503. أكبر من 3 MB → 413. توقيع ناقص/خاطئ → 401 ولا يُخزن شيء. 600 طلب موقّع/دقيقة → 429. يخزن الرسائل والحالات لرقمنا فقط. |
| `GET /api/admin/whatsapp` | رمز المالك | الحالة، الأسرار الناقصة (بالأسماء)، عنوان webhook، العدادات. |
| `GET /api/admin/whatsapp/inbox` | رمز المالك | الوارد مع حالة النافذة لكل رسالة، الحالات، المرسل. |
| `POST /api/admin/whatsapp/request` | رمز المالك | **ينشئ طلب AGOS فقط**؛ لا يرسل. |
| `POST /api/admin/requests/{id}/approve` | رمز المالك | للنوع `whatsapp.send`: يعيد فحص الحارس والحدود، ثم claim ذري، ثم إرسال واحد إلى Graph. |

### منع الإعادة (replay)

Meta لا توقّع طابعًا زمنيًا، لذلك: (1) كل رسالة/حالة تُخزن مرة واحدة حسب معرّفها (إعادة Meta أو المهاجم لا تكرر شيئًا)؛ (2) الرسالة التي طابعها الزمني أقدم من 8 أيام (Meta تعيد حتى 7) أو في المستقبل تُسجل `stale` **ولا تفتح نافذة 24 ساعة**؛ (3) النافذة تُحسب من طابع رسالة العميل، لا من وقت الاستلام.

### حارس التكلفة

| الرسالة | الشرط | التصنيف |
|---|---|---|
| نص حر (service) | النافذة مفتوحة لهذا الرقم **و** عدّاد خدمة AGOS هذا الشهر < 900 | مجاني تقديريًا، يحتاج موافقة |
| نص حر بعد 900 | يُحجب، إلا إذا `WHATSAPP_ALLOW_PAID=1` | مدفوع، يحتاج موافقة |
| نص حر والنافذة مغلقة | **يُحجب دائمًا** (Meta لا تسمح به) | — |
| قالب (marketing/utility/authentication) | **محجوب تمامًا** ما لم يحفظ المالك `WHATSAPP_ALLOW_PAID` = `1` في الخزنة | مدفوع، يعرض الفئة، يحتاج موافقة |

- الفحص يتم عند إنشاء الطلب **وعند الموافقة** (قد تُغلق النافذة أو يُلغى الإذن بينهما؛ الطلب يبقى معلقًا ولا يُرسل شيء).
- حدود يومية صلبة (يوم UTC): 50 رسالة كلها، و10 مدفوعة. `WHATSAPP_DAILY_CAP` و`WHATSAPP_DAILY_PAID_CAP` في البيئة **تخفض فقط**. العد يُحجز قبل الإرسال تحت قفل، فلا تتجاوزه موافقات متزامنة.
- قيد معروف: عدّاد الألف الشهرية هو ما أرسله AGOS فقط وبتوقيت UTC؛ إن استخدم الرقم نفسه تطبيق آخر فالعدد الحقيقي أكبر، ولذلك هامش 100.

### نموذج الأمان

- الأسرار تُقرأ من الخزنة في الخادم فقط، ولا تظهر في الاستجابات أو ملف الوارد أو سجل الطلبات أو `/health` (الذي يعرض `{"enabled": bool}` فقط). رسالة خطأ Graph تُنقّى من الرمز (`[redacted]`) قبل تخزينها.
- لا إعادة محاولة تلقائية: إرسال فاشل يُسجل `failed`، والموافقة الثانية 409.
- لا أداة واتساب للوكلاء في هذا الإصدار (انظر البند 4.7 من شروط WhatsApp في الدراسة).

## الاختبارات

`tests/test_whatsapp.py` (11 اختبارًا) يشغّل خادم HTTP محليًا يمثل `graph.facebook.com` ويضبط `WHATSAPP_GRAPH_BASE` عليه:
معطل بلا الأسرار الأربعة؛ challenge صحيح/خاطئ/mode خاطئ/حقن HTML؛ توقيع صحيح/مفقود/مزور/سر خاطئ/خوارزمية خاطئة/جسم معدّل؛ الحجم والتكرار والإعادة القديمة والرقم الآخر؛ تخزين الحالات؛ منطق النافذة (داخل/بعد 24 ساعة)؛ حجب المدفوع (بلا إذن، إذن=0، إلغاء الإذن قبل الموافقة)؛ حارس الألف الشهرية؛ جولة موافقة كاملة ترسل مرة واحدة بالضبط وبالجسم المتوقع وعدم كسر البريد؛ الحدود اليومية؛ عدم ظهور الرمز/السر/رمز التحقق في السجلات والأخطاء والملفات و`/health`.

```bash
python -m pytest -q tests/test_whatsapp.py tests/test_approvals.py tests/test_admin_vault.py
```

## النشر (للوكيل الجذر)

- لا تغيير في compose ولا متغيرات بيئة مطلوبة. الملف يُنشأ في مجلد الخزنة الموجود (`/data/vault`) الذي يُنسخ احتياطيًا أصلًا مع الخزنة.
- اختياري: `WHATSAPP_GRAPH_VERSION` (الافتراضي `v27.0`)، `WHATSAPP_DAILY_CAP`/`WHATSAPP_DAILY_PAID_CAP` (تخفيض فقط). **لا تضبط `WHATSAPP_GRAPH_BASE` في الإنتاج** (للاختبارات فقط).
- يحتاج `AGOS_PUBLIC_URL=https://agos.waslareev.dpdns.org` (موجود أصلًا لـ Google OAuth) ليظهر عنوان webhook الصحيح في الواجهة.

## خطة اختبار الإنتاج (بلا حساب المالك)

بعد النشر، من أي جهاز (لا تغيّر شيئًا في الإنتاج):

```bash
B=https://agos.waslareev.dpdns.org
curl -s $B/health | python3 -c 'import json,sys; print(json.load(sys.stdin)["whatsapp"])'   # متوقع {'enabled': False}
# التحقق يفشل بلا رمز وبرمز خاطئ (متوقع 403، والنص لا يحتوي 12345)
curl -s -o /dev/null -w '%{http_code}\n' "$B/api/whatsapp/webhook?hub.mode=subscribe&hub.challenge=12345"
curl -s -w ' %{http_code}\n' "$B/api/whatsapp/webhook?hub.mode=subscribe&hub.verify_token=wrong&hub.challenge=12345"
# POST غير موقّع ومزوّر: متوقع 503 (معطل) الآن، و401 بعد أن يضبط المالك الأسرار
curl -s -w ' %{http_code}\n' -X POST -H 'content-type: application/json' -d '{"object":"whatsapp_business_account"}' $B/api/whatsapp/webhook
curl -s -w ' %{http_code}\n' -X POST -H 'content-type: application/json' -H "X-Hub-Signature-256: sha256=$(printf '0%.0s' {1..64})" -d '{"object":"whatsapp_business_account"}' $B/api/whatsapp/webhook
# صفحات المالك محمية: متوقع 401
curl -s -o /dev/null -w '%{http_code}\n' $B/api/admin/whatsapp
curl -s -o /dev/null -w '%{http_code}\n' -X POST -H 'content-type: application/json' -d '{"to":"966500000000","text":"x"}' $B/api/admin/whatsapp/request
```

ملاحظة: إن مرّ Cloudflare بطلب POST بلا جسم صالح فقد يرد هو بحالة أخرى؛ المهم ألا تكون 200.

بعد أن يضبط المالك الأسرار (بنفسه): Meta ترسل GET التحقق عند الضغط على Verify and save، ويُتوقع نجاحه؛ ثم رسالة من هاتف المالك إلى رقم الاختبار تظهر في «WhatsApp» بالإعدادات بنافذة مفتوحة؛ ثم طلب رد ← موافقة ← تصل الرسالة مرة واحدة. أي قالب يبقى محجوبًا.

## قرارات المالك

1. هل يُنشأ حساب Meta Business وتطبيق ورقم (اختبار أولًا)؟
2. هل يُسمح يومًا برسائل مدفوعة (`WHATSAPP_ALLOW_PAID=1` + وسيلة دفع في Meta)؟ الافتراضي: لا.
3. هل يُسمح لاحقًا لوكلاء AGOS باقتراح ردود واتساب (عبر الطلبات)؟ يحتاج مراجعة البند 4.7.
