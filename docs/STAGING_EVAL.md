# تقييم AGOS على نموذج حقيقي في بيئة Staging (P3)

الأداة: `scripts/staging_eval.py` والاختبارات في `tests/test_staging_eval.py`.

## ما الذي تقيسه

- **الحالات:**
  - حالة لكل دور من الأدوار التسعة: researcher, analyst, coder, writer, strategist, teacher, designer, translator, assistant. كل حالة خطة مثبّتة بمهمة واحدة لهذا الدور، وتمرّ عبر المنسّق الحقيقي `orchestrator.run`.
  - حالة متعددة الوكلاء (`multi`) بالمخطِّط الحقيقي.
- **الفحوص الحتمية:**
  - `contains_any`/`contains_all` و`has_url`.
  - `max_words` و`min_list_items` و`min_tasks`.
  - `tool_any`: لا تنجح إلا بإيصال أداة `ok` حقيقي في سلسلة الإيصالات ("No Receipt, No Claim").
  - `verifier`: أحداث `verified` من المدقّق.
- **ما يُسجَّل لكل حالة:**
  - إعداد النموذج العام (الحقل `api_key` محجوب دائمًا)
  - المدخلات والمهام وأحكامها
  - النتيجة والحكم النهائي
  - استدعاءات الأدوات ونتائجها
  - الأعطال
  - الخط الزمني
  - ملخص الإيصالات وعناصرها
  - الفحوص والمجاميع
- **المخرجات:** `staging_eval.json` و`staging_eval.md`. رمز الخروج 1 إذا فشل أي فحص.

## الحمايات (guard / isolate)

- يرفض التشغيل إذا كان `AGOS_ENV` يساوي `prod` أو `production`.
- الوضع الحقيقي يتطلب ثلاثة متغيرات: `AGOS_EVAL_STAGING=1` و`AGOS_EVAL_MODEL` و`AGOS_EVAL_API_KEY`. المتغير `AGOS_EVAL_BASE_URL` اختياري، وقيمته الافتراضية OpenRouter.
- يرفض الكتابة داخل `/data` أو `/opt/agos-project`.
- قبل استيراد التطبيق يحذف متغيرات SUPABASE وقاعدة البيانات وTelegram وGoogle وWhatsApp وOpenRouter وأكواد الإدارة، ويستخدم مجلد حالة مؤقتًا، ويتأكد أن `store.URL` فارغ. النتيجة: لا اتصال ببيانات الإنتاج.
- مفتاح الإنتاج **لا يُستخدم**. يلزم مفتاح منفصل خاص بـ staging.

## أنواع الأدلة (لا خلط بينها)

| النوع | المعنى | الحالة |
|---|---|---|
| mock | اختبارات الوحدة بـ FakeLLM | موجود في `tests/` |
| scripted-model | `--model scripted`: نموذج مبرمج دون شبكة يمرّ عبر المنسّق والسجل والإيصالات والمدقّق الحقيقية | **مُنفّذ** (انظر أدناه) |
| real-model | `--model real` على نموذج حقيقي في staging | **UNVERIFIED**: لم يُوفَّر مفتاح نموذج staging، ولم يُستخدم مفتاح الإنتاج |

## نتيجة التشغيل المبرمج (scripted، دون شبكة)

الأمر: `python scripts/staging_eval.py --model scripted --out /tmp/se`. رمز الخروج 1، والمجاميع: **18 pass / 1 fail / 1 not_run**.

- **fail (researcher):** النموذج المبرمج يذكر رابطًا دون إيصال بحث حقيقي، لأن البحث معطّل في وضع عدم الاتصال. فحص `tool_any` يرفض الادعاء لعدم وجود إيصال. هذا متعمّد، ويثبت أن الفحص يمكن أن يفشل.
- **not_run (coder):** التنفيذ (`can_exec`) معطّل في هذه البيئة. لم يُحتسب نجاحًا.
- **الأدوار السبعة الأخرى والحالة المتعددة:** نجحت، وسلسلة الإيصالات سليمة (`chain ok`).

هذا دليل على صحة **آلية التقييم** فقط، وليس على **جودة نموذج حقيقي**.

## كيف يشغّله المالك على نموذج حقيقي (staging فقط)

على جهاز أو حاوية staging منفصلة، لا على خادم الإنتاج:

```
AGOS_EVAL_STAGING=1 AGOS_EVAL_MODEL=<model-id> AGOS_EVAL_API_KEY=<staging-key> \
  python scripts/staging_eval.py --model real --out ./eval-out [--only researcher,multi] [--timeout 600]
```

ثم يراجع `eval-out/staging_eval.md`. لا تُرفع المخرجات إلى git إذا احتوت محتوى حساسًا (المفتاح محجوب تلقائيًا).
