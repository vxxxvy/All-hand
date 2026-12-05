# جاهزية التكاملات الخارجية (P4)

القاعدة: **لا إجراء خارجي حي إلا بحساب اختبار يوفّره المالك وموافقة صريحة منه.** هذه الوثيقة لا تحوّل أي دليل mock إلى ادعاء تكامل حي.

## سلّم الحالات

- **verified live:** نُفّذ ضد الخدمة الحقيقية بحساب حقيقي، وله دليل (إيصال/سجل).
- **verified in staging:** نُفّذ ضد الخدمة الحقيقية بحساب اختبار في staging.
- **mock-only:** مختبر فقط بمحاكٍ أو بخادم/موقع اختبار محلي.
- **unavailable:** لا يوجد مسار تحقق متاح (لا حساب ولا بيئة).
- **failed:** حاولنا ففشل.

## الحالة الحالية

| التكامل | الكود | ما تم التحقق منه | الحالة |
|---|---|---|---|
| Gmail (إرسال، اختبار ذاتي، OTP من البريد) | `app/admin.py` (`gmail_send` و`POST /api/admin/mail/test` و`/api/admin/google/*`) و`app/mail_otp.py` (Gmail API أو IMAP) | اختبارات بمحاكٍ HTTP: `tests/test_mail_send_ledger.py` و`tests/test_mail_test_ledger.py` و`tests/test_approvals_mail_*.py` و`tests/test_operational_mail_otp.py`. تغطي سجل الآثار ومفتاح Idempotency وعدم إعادة الإرسال عند نتيجة مجهولة | **mock-only**. وجود الاختبار الذاتي للمالك لا يعني أني شغّلته: الحي **UNVERIFIED** |
| WhatsApp Cloud API | `app/whatsapp.py`: webhook بتوقيع HMAC، نافذة 24 ساعة، سقوف يومية، رسائل مدفوعة معطّلة افتراضيًا (`WHATSAPP_ALLOW_PAID`) | `tests/test_whatsapp.py` و`tests/test_approvals_recovery_all_kinds.py` بمحاكٍ لـ Graph API | **mock-only** |
| MCP | `app/mcp_client.py` (streamable HTTP وstdio داخل بيئة العزل فقط) و`app/tool_admin.py` | `tests/test_mcp.py` ضد خادم MCP حقيقي (SDK الرسمي) من المستودع `tests/mcp_fixtures/server.py`، عبر HTTP (JSON وSSE) وstdio | **mock-only** (خادم الاختبار محلي)؛ خوادم الطرف الثالث **unavailable/UNVERIFIED** |
| Browser Worker | `browser_worker/` و`app/browser_sessions.py` | `tests/test_browser_sessions.py` (عامل محاكٍ). `tests/integration/test_browser_sessions_live.py`: كود العامل الحقيقي مع Chromium حقيقي ضد موقع `*.test` محلي، نجح محليًا 2/2، ويعمل في CI بعد P2. Docker E2E (`tests/integration/test_browser_sessions_docker.py`) يحتاج `AGOS_DOCKER_E2E=1` وما زال متخطّى | **mock-only** (موقع محلي)؛ لا موقع خارجي حي |
| Telegram / مزوّد LLM | `app/telegram.py` و`app/llm.py` | اختبارات بـ MockTransport وFakeLLM. يستخدمها المالك في الإنتاج حسب إفادته | **UNVERIFIED** من جهتي (لم أقرأ من الخادم) |

## إجراءات التحقق المعزولة (للمالك، كلٌّ بموافقة صريحة)

هذه إجراءات مقترحة، **ولم يُنفَّذ أيٌّ منها**. نفّذها على نسخة staging منفصلة (حاوية وحجم بيانات مستقلان، لا `/data` الإنتاج)، ثم أرسل المخرجات (الإيصالات والسجل، دون أسرار).

### Gmail
1. حساب Google اختبار مخصص، غير حساب العمل.
2. اربطه في staging من صفحة المالك (`/api/admin/google/start`).
3. نفّذ `POST /api/admin/mail/test` مع `Idempotency-Key` ثابت. الرسالة تُرسل إلى الحساب نفسه فقط.
4. المتوقع: الحالة `confirmed` (وُجدت الرسالة بوسم SENT)، وإيصال في سجل الآثار. إعادة الطلب بالمفتاح نفسه تعيد الإيصال ولا ترسل مرة ثانية.
5. لـ OTP: أرسل من مرسل مسموح رسالة فيها رمز، وتحقّق أن `mail_otp.check` يجده وأن `consume` يستهلكه مرة واحدة فقط.

### WhatsApp
1. رقم اختبار من Meta (WhatsApp test number) وتطبيق Meta للتطوير. لا تستخدم رقم العمل.
2. اضبط في vault staging: `WHATSAPP_TOKEN` و`WHATSAPP_PHONE_NUMBER_ID` و`WHATSAPP_APP_SECRET` و`WHATSAPP_VERIFY_TOKEN`. اترك `WHATSAPP_ALLOW_PAID` غير مفعّل.
3. سجّل webhook staging. التحقق (GET) يجب أن ينجح بـ verify token فقط.
4. أرسل رسالة من رقم اختبار مسجّل، وتأكد من ظهورها في `/api/admin/whatsapp/inbox` ومن رفض أي payload بتوقيع خاطئ.
5. رد داخل نافذة 24 ساعة عبر `/api/admin/whatsapp/request` بموافقة المالك، وتحقق من الإيصال ومن السقف اليومي.

### MCP (طرف ثالث)
1. اختر خادم MCP عامًا للقراءة فقط (بلا كتابة)، عبر HTTPS.
2. أضفه في staging (`POST /api/admin/mcp/servers`). أدواته تكون افتراضيًا غير مفعّلة أو تحتاج موافقة.
3. حدّث الأدوات (`/refresh`)، فعّل أداة قراءة واحدة، وشغّلها عبر المنسّق. المتوقع: استدعاء عبر بوابة السجل، وإيصال.
4. خوادم stdio لا تعمل إلا داخل بيئة التنفيذ المعزولة. بدونها تُرفض (`stdio_needs_sandbox`).

### Browser Worker
1. فعّل `AGOS_DOCKER_E2E=1` في CI أو staging لتشغيل `tests/integration/test_browser_sessions_docker.py` على صورة العامل الحقيقية.
2. للحي: موقع اختبار يملكه المالك وحساب اختبار فيه. نفّذ تسجيل دخول يدوي عبر `/api/admin/browser-sessions/login` (المالك يُدخل البيانات بنفسه، دون تجاوز MFA/CAPTCHA)، ثم احفظ الجلسة واقرأ صفحة عبر `read_with_session`.
3. المتوقع: رفض العناوين الداخلية والـ metadata، وإيصال للقراءة.

## ما يلزم من المالك
- حسابات اختبار: Google، ورقم Meta تجريبي، وموقع مع حساب اختبار، وخادم MCP يختاره.
- بيئة staging منفصلة، أو موافقة على حاوية staging منفصلة على الخادم ضمن `/opt/agos-project` (لم تُطلب ولم تُنفَّذ).
- موافقة صريحة لكل إجراء حي.
