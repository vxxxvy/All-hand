# دراسة WhatsApp Cloud API (واجهة Meta الرسمية) لـ AGOS

تاريخ التحقق: 2026-11-30. كل معلومة أدناه مأخوذة من وثائق Meta الرسمية للمطورين أو شروطها، والرابط بجانبها. لم يُستخدم أي حساب Meta حقيقي، ولم تُرسل أي رسالة حقيقية، ولم تُستخدم أي أتمتة غير رسمية لـ WhatsApp Web (ممنوعة).

ملاحظة مهمة: نقلت Meta جزءًا من الوثائق إلى المسار الجديد `developers.facebook.com/documentation/business-messaging/whatsapp/...`، والروابط القديمة `developers.facebook.com/docs/whatsapp/...` ما زالت تعمل. ذُكر الاثنان حيث استُخدما.

## 1. نموذج التسعير الحالي (تغيّر في 2026-10-01)

- منذ 2025-07-01 تحاسب Meta **لكل رسالة** (per-message pricing)، و**فقط على الرسالة التي سُلِّمت** للمستخدم، لا على المرسلة ولا على رسائل المستخدم إلى النشاط. كل رسالة لها فئة واحدة وتكلفة واحدة على الأكثر. ([Meta: Pricing](https://developers.facebook.com/docs/whatsapp/pricing))
- الفئات: **Marketing وUtility وAuthentication** (رسائل قوالب)، و**Service** (رسائل غير قالبية)، و**Meta Business Agent** (رسائل وكيل Meta الذكي بسعر لكل token). ([Meta: Pricing](https://developers.facebook.com/docs/whatsapp/pricing))
- **تغيير 2026-10-01 (مهم لتصميم AGOS):** أعادت Meta المحاسبة على ما كان مجانيًا:
  - رسائل **Service** صارت مدفوعة، مع **حد مجاني 1000 رسالة خدمة مُسلَّمة شهريًا لكل رقم نشاط**، يُعاد ضبطه شهريًا (منتصف الليل بتوقيت حساب المراسلة)، ولا يُرحَّل. المحاسبة تبدأ من الرسالة 1001. ([Meta: Pricing](https://developers.facebook.com/docs/whatsapp/pricing))
  - رسائل **Utility** المرسلة ردًّا داخل نافذة خدمة العملاء صارت مدفوعة (كانت مجانية منذ 2025-07-01)؛ ونوع التسعير في webhook الحالة تغيّر من `free_customer_service` إلى `regular`. ([Meta: Pricing](https://developers.facebook.com/docs/whatsapp/pricing))
  - بلا وسيلة دفع على حساب المراسلة، تسلِّم Meta رسائل الخدمة ضمن الحد المجاني فقط، ولا تسلِّم ما بعده. ([Meta: Pricing](https://developers.facebook.com/docs/whatsapp/pricing))
  - **التفاعلات (reactions)** وحدها تبقى مجانية للجميع ولا تُحسب من الألف. ([Meta: WhatsApp changelog](https://developers.facebook.com/docs/whatsapp/business-platform/changelog))
- **ما المجاني إذن؟** (1) رسائل المستخدم إلى النشاط؛ (2) أول 1000 رسالة خدمة شهريًا لكل رقم؛ (3) كل الفئات (عدا Meta Business Agent) داخل **نافذة نقطة الدخول المجانية (FEP)**، التي تُفتح فقط عندما يراسلك المستخدم عبر إعلان Click-to-WhatsApp من تطبيق Android/iOS وترد داخل نافذة الخدمة، وتبقى حتى 7 أيام. ([Meta: Pricing](https://developers.facebook.com/docs/whatsapp/pricing))
- الأسعار تختلف حسب بلد المستلم وتُنشر في بطاقات أسعار؛ آخر تحديث شامل لها في 2026-10-01 (16 عملة، منها SAR)، وحدّثت Meta أسعار السعودية تحديدًا في 2026-04-01. ([Meta: WhatsApp changelog](https://developers.facebook.com/docs/whatsapp/business-platform/changelog))
- webhook الحالة يحمل كائن `pricing` (`billable` و`pricing_model: "PMP"` و`type` و`category`)، وقيم `type`: `regular` (مدفوعة) و`free_customer_service` و`free_entry_point` و`free_group_customer_service`. ([Meta: Status webhook reference](https://developers.facebook.com/documentation/business-messaging/whatsapp/webhooks/reference/messages/status))

**قرار AGOS:** لا نفترض أن أي رسالة مجانية إلا رد الخدمة داخل النافذة **وضمن هامش أمان** من الألف الشهرية (يتوقف AGOS عند 900 حسب عدّاده). كل قالب يُصنَّف مدفوعًا. لا نعتمد على FEP (يعتمد على إعلانات مدفوعة).

## 2. نافذة خدمة العملاء (24 ساعة)

- تبدأ نافذة 24 ساعة عندما يراسل المستخدم النشاط أو يتصل به، وتُعاد إلى 24 ساعة مع كل رسالة/اتصال جديد منه. ([Meta: Pricing](https://developers.facebook.com/docs/whatsapp/pricing))
- داخل النافذة يمكن إرسال أي رسالة غير قالبية (نص، صور، مستندات، تفاعلية...)؛ بعد إغلاقها **لا يُرسل إلا قالب معتمد مسبقًا**. ([Meta: Send messages](https://developers.facebook.com/docs/whatsapp/cloud-api/guides/send-messages))
- عنوان الإرسال: `POST https://graph.facebook.com/<VERSION>/<PHONE_NUMBER_ID>/messages`، والمثال الرسمي يستخدم `v27.0`. ([Meta: Send messages](https://developers.facebook.com/docs/whatsapp/cloud-api/guides/send-messages)) أحدث إصدار Graph API هو v27.0 (صدر 2026-11-04). ([Meta: Graph API changelog](https://developers.facebook.com/docs/graph-api/changelog))

## 3. رقم الاختبار وحدود الـ sandbox

- عند البدء تُنشأ تلقائيًا حسابات اختبار ورقم نشاط تجريبي، بحدود مراسلة مخففة، **ولا تحتاج وسيلة دفع لإرسال القوالب**. ([Meta: About the platform](https://developers.facebook.com/documentation/business-messaging/whatsapp/about-the-platform))
- رقم الاختبار يراسل فقط الأرقام المضافة لقائمة المستلمين (حتى **5 أرقام** تُوثَّق برمز)، وإلا يظهر الخطأ `131030 Recipient phone number not in allowed list`. ([Meta: Sandbox account](https://developers.facebook.com/documentation/business-messaging/whatsapp/calling/sandbox)، و[Meta: Embedded Signup sandbox](https://developers.facebook.com/documentation/business-messaging/whatsapp/embedded-signup/overview))
- أرقام 555 التي تُطلب حديثًا: حتى رقمين، وحتى اعتماد اسم العرض ترسل 5 رسائل فقط في 24 ساعة متحركة. ([Meta: Embedded Signup](https://developers.facebook.com/documentation/business-messaging/whatsapp/embedded-signup/overview))
- حد المراسلة للمحافظ الجديدة: 250 مستخدمًا فريدًا خارج نافذة الخدمة في 24 ساعة متحركة، على مستوى المحفظة. ([Meta: Messaging limits](https://developers.facebook.com/docs/whatsapp/messaging-limits))

## 4. Webhook: التحقق والتوقيع

- **GET للتحقق:** ترسل Meta `hub.mode=subscribe` و`hub.challenge` و`hub.verify_token` عند ضبط/تعديل Callback URL أو Verify token. قارن `hub.verify_token` بالقيمة المخزنة؛ إن طابقت أعد **200 ونص `hub.challenge`**، وإلا أعد حالة 4xx. ([Meta: Create a webhook endpoint](https://developers.facebook.com/documentation/business-messaging/whatsapp/webhooks/create-webhook-endpoint)، و[Meta: Webhooks getting started](https://developers.facebook.com/docs/graph-api/webhooks/getting-started))
- **POST والتوقيع:** كل إشعار يحمل `X-Hub-Signature-256: sha256=<hash>`؛ احسب HMAC-SHA256 للحمولة بمفتاح **App Secret** وقارنه بما بعد `sha256=`؛ عند عدم التطابق اعتبر الحمولة غير صالحة. ([Meta: Create a webhook endpoint](https://developers.facebook.com/documentation/business-messaging/whatsapp/webhooks/create-webhook-endpoint))
- لا توجد API لجلب webhooks السابقة، فيجب تخزينها عند الاستلام. ([Meta: Create a webhook endpoint](https://developers.facebook.com/documentation/business-messaging/whatsapp/webhooks/create-webhook-endpoint))
- الحمولة حتى **3 MB**؛ أي رد غير 200 يجعل Meta تعيد المحاولة بتكرار متناقص **حتى 7 أيام**، وقد تصل نسخ مكررة؛ والحقل الذي يُشترك فيه هو `messages` (الرسائل الواردة وحالات الرسائل الصادرة). ([Meta: Set up webhooks](https://developers.facebook.com/docs/whatsapp/cloud-api/guides/set-up-webhooks))
- يدعم webhook خيار mTLS إضافيًا. ([Meta: Create a webhook endpoint](https://developers.facebook.com/documentation/business-messaging/whatsapp/webhooks/create-webhook-endpoint))
- شكل الرسالة الواردة: `entry[].changes[].value` فيه `metadata.phone_number_id` و`contacts[]` و`messages[]` (`from`، `from_user_id`، `id`، `timestamp`، `type`، `text.body`). ([Meta: Text messages webhook](https://developers.facebook.com/documentation/business-messaging/whatsapp/webhooks/reference/messages/text))
- **معرّفات BSUID:** منذ أبريل 2026 تظهر `from_user_id`/`user_id`، وقد يغيب `from` (رقم الهاتف) إذا فعّل المستخدم اسم مستخدم ولم يتوفر رقمه. ([Meta: Business-scoped user IDs](https://developers.facebook.com/documentation/business-messaging/whatsapp/business-scoped-user-ids)) AGOS يخزن الاثنين، لكنه يرد حاليًا بالرقم فقط.

## 5. رموز الوصول

- **User access token** (الذي يولده زر Generate access token): للتجربة الأولى فقط، **ينتهي سريعًا** ويلزم توليد جديد كل بضع ساعات. ([Meta: Access tokens](https://developers.facebook.com/docs/whatsapp/access-tokens))
- **System User access token:** الموصى به للمطور المباشر الذي يصل لبيانات نشاطه فقط؛ طويل العمر ولا يحتاج تدخل مستخدم؛ يُمنح الصلاحيات `business_management` و`whatsapp_business_management` و`whatsapp_business_messaging`. ([Meta: Access tokens](https://developers.facebook.com/docs/whatsapp/access-tokens)، و[Meta: Get started](https://developers.facebook.com/docs/whatsapp/business-management-api/get-started))
- AGOS يحتاج System User token فقط (سر `WHATSAPP_TOKEN`).

## 6. الموافقة المسبقة (Opt-in)

- يجب الحصول على opt-in قبل مراسلة الناس على WhatsApp: أن يكون الشخص قد أعطى رقمه، وأن يوافق على تلقي رسائل لاحقة من نشاط محدد؛ مع ذكر اسم النشاط بوضوح، والالتزام بالقانون المعمول به. ([Meta: Get opt-in](https://developers.facebook.com/docs/whatsapp/overview/getting-opt-in))
- AGOS لا يبدأ أي محادثة: الرد الحر فقط لمن راسل أولًا (داخل نافذته)، والقوالب محجوبة افتراضيًا. إن فعّل المالك الرسائل المدفوعة فمسؤوليته إثبات opt-in للمستلم.

## 7. قيد سياسة مهم: مزودو الذكاء الاصطناعي (البند 4.7)

- تحظر شروط WhatsApp Business Solution على **مزودي الذكاء الاصطناعي** (نماذج لغوية، مساعدات عامة...) استخدام المنصة عندما يكون الذكاء الاصطناعي هو **الوظيفة الأساسية** المقدَّمة (لا العرضية)، بتقدير Meta، مع استثناءات لبعض الدول. ([WhatsApp Business Solution Terms](https://whatsapp.com/legal/business-solution-terms))
- أثره على AGOS: لا نجعل واتساب واجهة دردشة عامة مع وكلاء AGOS. التصميم الحالي: صندوق وارد للمالك وردود يكتبها/يعتمدها المالك لعملاء نشاطه. **لا يوجد وكيل يرد آليًا**، ولا أداة واتساب للوكلاء في هذا الإصدار. أي توسع لاحق يحتاج قرار المالك ومراجعة الشروط.

## 8. خطوات المالك (عندما يقرر)

أسماء القوائم في الخطوات 4 و5 من واجهة Meta العامة وقد تتغير؛ المرجع الرسمي هو الروابط المذكورة.

1. **حساب Meta Business (Business portfolio)** في business.facebook.com باسم النشاط. (مجاني؛ لا يُنشئه أي وكيل.)
2. **تطبيق Meta** في [App Dashboard](https://developers.facebook.com/apps) من نوع Business، وإضافة حالة الاستخدام «Connect with customers through WhatsApp»، ثم API Setup لربط حساب المراسلة. ([Meta: Get started](https://developers.facebook.com/documentation/business-messaging/whatsapp/get-started)، و[Meta: WhatsApp use case](https://developers.facebook.com/documentation/development/create-an-app/whatsapp-use-case))
3. **رقم الهاتف:** للاختبار استخدم رقم الاختبار التلقائي وأضف رقمك الشخصي لقائمة المستلمين (حتى 5). للإنتاج أضف رقمًا حقيقيًا ووثّقه برسالة/اتصال. انسخ **Phone number ID**.
4. **System User token:** Business settings → Users → System users → أنشئ مستخدمًا (Admin)، وامنحه التطبيق وحساب WhatsApp، وولّد رمزًا بالصلاحيات الثلاث في القسم 5.
5. **App Secret:** App settings → Basic → App secret.
6. **Verify token:** اختر سلسلة عشوائية طويلة (32+ حرفًا) بنفسك.
7. **أدخل الأسرار في AGOS فقط عبر واجهة الخزنة** (الإعدادات → حساب AGOS → الأسرار المحفوظة)، **لا في المحادثة ولا في أي رسالة**: `WHATSAPP_TOKEN` و`WHATSAPP_PHONE_NUMBER_ID` و`WHATSAPP_APP_SECRET` و`WHATSAPP_VERIFY_TOKEN`.
8. **Webhook:** في App Dashboard → WhatsApp → Configuration (أو Use cases → Customize → Configuration): Callback URL = `https://agos.waslareev.dpdns.org/api/whatsapp/webhook`، وVerify token = القيمة نفسها من الخطوة 6، ثم Verify and save، ثم اشترك في الحقل `messages`. ([Meta: Set up webhooks](https://developers.facebook.com/docs/whatsapp/cloud-api/guides/set-up-webhooks))
9. **التكلفة:** بلا وسيلة دفع لا تُسلَّم إلا رسائل الخدمة ضمن الألف الشهرية (وقوالب رقم الاختبار). لا تضف وسيلة دفع ولا `WHATSAPP_ALLOW_PAID=1` إلا بقرار مالي صريح.
