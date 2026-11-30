# تقرير الاستلام وسجل التسليم — 2026-11-30 (الجلسة الثانية)

> **تحديث 08:30 UTC:** صار الوصول إلى الخادم متاحًا ومثبتًا (انظر `docs/ops/SERVER_ACCESS.md`). نُشر `a19933cb` على الإنتاج بعد نسخة احتياطية، وفُعّل `AGOS_AUTO_RESUME=1`. البند 1 في القسم 3 لم يعد مطلوبًا. ثم أُعيد تصميم الواجهة (PR ui-v3).

هذا الملف يكفي لوكيل آخر ليكمل من النقطة نفسها. كل ادعاء معه دليله.

## 1. الحالة عند الاستلام (قبل أي تغيير)

| السؤال | الجواب | الدليل |
|---|---|---|
| آخر commit على main | `95fb8175` (#473، 2026-11-30 09:32 +0300) | `git log origin/main` |
| هل يطابق الإنتاج؟ | غير مؤكد: لا يوجد وصول SSH (المفتاح `[مفتاح محجوب]` ليس عندي، و`/health` لا يعرض رقم commit) | — |
| الفروع | 447 فرعًا بعيدًا، 11 وسمًا منها `archive/pre-reset-2026-11-24` | `git branch -r \| wc -l` |
| PRs | 472: ‏464 مدمجًا، 8 مغلقًا، 0 مفتوحًا | `gh pr list --state all` |
| Issues | واحدة مفتوحة: #442 (A3، الدفعة 3) | `gh issue list` |
| CI | أخضر على main (ci + offsite-backup) | `gh run list` |
| الأسرار في Git | لم يُعثر على أي قيمة من دليل الوصول في تاريخ Git كله (المستودع عام) | فحص كل القيم |
| الإنتاج | https://agos.waslareev.dpdns.org: `/` 200، `/health` ok، `history: supabase`، sandbox ok، الخزنة 0 أسرار، WhatsApp معطل، آخر نسخة احتياطية `20261130T051348Z` | فحص 07:42 UTC |
| A3 | التشغيل `3bf2d005ac08` في `paused_quota` بعد 20 ردًا عند `agent:t1:2` (Pollinations 402). **لا يوجد مُجدول داخل التطبيق** يستأنفه في 03:10 كما ذُكر سابقًا | الكود قبل #474 |
| A3 آخر تشغيل كامل | `b6634b2bb202` = `partial`: t2 نجحت 8/10، t1 وt3 وt4 وt5 فشلت، المراجعة النهائية 2/10 (حد 16k) | HANDOVER_2026-11-30 |
| A4 | لم يُشغَّل قط | #442 |
| نموذج الإنتاج | `LLM_MODEL=openai/gpt-4.1-mini` **مدفوع** عند اختيار «منصة» | دليل الوصول |

## 2. ما أُنجز في هذه الجلسة

| البند | الحالة | الدليل |
|---|---|---|
| موجّه نماذج مجاني أولًا مع تبديل تلقائي (OpenRouter :free → Gemini → Groq → Pollinations)، وحظر المدفوع دون `AGOS_ALLOW_PAID_MODELS=1` | مدمج ولم ينشر | #474 → `2bb7a23d`، `tests/test_providers_router.py` |
| مُجدول استئناف تلقائي للمهام المتوقفة بالحصة (`app/resumer.py`، يفعَّل بـ`AGOS_AUTO_RESUME=1`) | مدمج ولم ينشر | #474 |
| مشغّل موحد `main.launch()` لكل القنوات + `LAUNCH_HOOKS` | مدمج ولم ينشر | #474 |
| Telegram قناة المالك: مهام، تقدم، أسئلة، موافقات، أسرار إلى الخزنة | مكتمل محليًا، في المراجعة | #475، `tests/test_telegram.py`، `docs/architecture/TELEGRAM.md` |
| أداة `ask_owner` للوكلاء (HITL أثناء التشغيل) | مكتمل محليًا | #475 |
| ملفات حقيقية docx/xlsx/pptx/pdf/csv، كل ملف يُفتح للتحقق قبل التسليم | مكتمل محليًا | #475، `tests/test_formats.py`، فحص بصري عبر LibreOffice |
| قفل تخمين رمز الوصول (5 أخطاء/15 دقيقة لكل IP) | مكتمل محليًا | #475 |
| سجل المتطلبات الموحد | مكتمل | `docs/roadmap/REQUIREMENTS_REGISTER.md` |
| سيناريوهات القبول العشرة | مكتمل (الوثيقة)، التنفيذ الحي ينتظر النشر | `docs/product/E2E_ACCEPTANCE.md` |

الاختبارات محليًا: 621 ناجحًا، 16 متخطى (Python 3.14؛ CI على 3.12).
التكلفة: 0 دولار. لم يُستخدم أي نموذج أو خدمة مدفوعة.

## 3. ما يحتاج المالك (فقط هذا)

1. **مسار النشر:** مفتاح SSH ‏`[مفتاح محجوب]` (من «دليل الوصول الشامل — منصة وَصْلَة»، القسم 3) أو أن ينفذ المالك أوامر النشر أدناه بنفسه.
2. **رمز بوت Telegram** بعد النشر: يُلصق في الإعدادات ← حساب AGOS ← Telegram (يُحفظ مشفرًا)، لا في المحادثة.
3. اختياري: مفاتيح مجانية `GEMINI_API_KEY` (Google AI Studio) و`GROQ_API_KEY` تُحفظ في الخزنة أو عبر `/secret` في البوت.
4. معلقة من قبل: Google OAuth Client، وجهة النسخ الاحتياطي خارج الخادم، تدوير الأسرار التي كُشفت سابقًا، قرار `ALLOW_CODE_EXEC`.

## 4. خطوات النشر الآمن (عند توفر الوصول)

```
# 1) نسخة احتياطية أولًا
cd /opt/agos-project && sudo docker compose exec -T db pg_dump -U agos_admin -d agos -n public -n agos > backups/agos_$(date -u +%Y%m%dT%H%M%SZ).sql
# 2) لا مهام جارية: curl -s http://127.0.0.1:8090/health | jq .runs_live  (يجب 0)
# 3) سجّل الـcommit الحالي للتراجع
cd /opt/agos-project/app-src && git rev-parse HEAD > /tmp/agos_prev_commit && git pull
# 4) أضف في /opt/agos-project/.env:  AGOS_AUTO_RESUME=1
# 5) البناء والتشغيل (المشروع agos فقط)
cd /opt/agos-project && sudo docker compose build app && sudo docker compose up -d app
# 6) تحقق: /health فيه models وauto_resume وtelegram؛ GET /api/formats كلها true
# التراجع: cd app-src && git checkout $(cat /tmp/agos_prev_commit) ثم build/up كما في 5
```
لا migrations في هذه الدفعات. ممنوع: `docker compose down -v`، `docker system prune`، أي حاوية خارج المشروع `agos`، إعادة تشغيل الخادم، تعديل مسارات النفق الأخرى.

## 5. الخطوة التالية بالضبط

1. انتظار CI على #475 ثم الدمج (`gh pr merge 475 --merge`، دون حذف الفرع).
2. بعد النشر: ربط Telegram وتنفيذ السيناريوهات 4 و9 و10 حيًا وتسجيل الأدلة في `docs/product/E2E_ACCEPTANCE.md`.
3. استئناف A3 ‏`3bf2d005ac08` (يحتاج مفتاح العميل المالك لذلك التشغيل — متصفح الوكيل السابق) أو تشغيل A3 جديد من حساب المالك المربوط بـTelegram، ثم A4، وتحديث #442 بالصيغة الثابتة.
4. فجوات تالية: المشاريع (R-218)، المهارات (ACCEPTANCE_SCENARIO الخطوة 5)، تثبيت إصدار trafilatura في الاختبار المحلي.

## 6. ملاحظات تقنية للوكيل التالي

- الاختبارات تستبدل `main.LLM` و`main.Orchestrator` و`main.resolve_config` و`store.load` — حافظ على هذه الأسماء.
- أي commit ينتهي بـ`Co-authored-by: Perplexity <noreply@perplexity.ai>`.
- تشغيل الاختبارات: `python3 -m pytest -q -p no:cacheprovider --deselect tests/test_research_manager.py::test_trafilatura_main_text_for_html`.
- اختبار PDF يحتاج خطًا عربيًا (Amiri): مثبت في Dockerfile وفي CI؛ محليًا عبر `AGOS_PDF_FONT`.
