# خط الأساس — main@1f014976 (2026-12-29)

- البيئة: Python 3.12.15، `pytest -q -n auto -p no:randomly`، جهاز بنواتين.
- النتيجة: **6921 ناجحًا، 121 متجاوزًا، 2 فاشلان، 276 ثانية.**
- الفاشلان: `tests/test_outbound_refusals.py::test_covers_are_behavioural` و`::test_google_leaves_refused[<lambda>0]`.
  يفشلان تحت `-n auto` فقط؛ الملف وحده يمر (56/56، 0.85 ثانية). مرشح لعيب «اعتماد على ترتيب/حالة مشتركة بين الاختبارات»، يُفحص في خلية (27 × السباقات).
- ملاحظة: `FORENSIC_REVIEW.md` يذكر 6837 ناجحًا و107 متجاوزة؛ الفرق ناتج عن اختلاف البيئة أو الإيداع ولم يُحقق فيه بعد.

## main@9307718a + إصلاحات التدقيق العدائي 2026-12-29 (2026-12-30)

- `pytest -q -n auto -p no:randomly`: النتيجة **7158 ناجحًا، 121 متجاوزًا، 4 xfail، 0 فاشل، 304 ثوانٍ**. شُغّل قبل إضافة D-0033..D-0046، والتشغيل النهائي في وصف الطلب.
- D-0006: صار الفاشلان في خط الأساس ينجحان تحت `-n auto`. سببهما الرمز `admin._TOKEN` المخزّن، الذي تُرجعه الدالة خارج البوابة.
- L-9 (D-0044): استُعلم عن `gh api repos/vxxxvy/All-hand/rulesets/29704624` في 2026-12-30، والنتيجة:
  - `enforcement: active` و`bypass_actors: []`.
  - `pull_request`: `required_approving_review_count: 1`، و`require_code_owner_review: true`، و`require_last_push_approval: true`، و`dismiss_stale_reviews_on_push: true`.
  - `required_status_checks: test` (strict)، ومعه `deletion` و`non_fast_forward`.
  - الحماية الكلاسيكية (`branches/main/protection`) تُظهر 0 موافقات، لكنها ليست ما يحكم main.
  - `All-hand-private` يرد 403 على أي حماية (الخطة المجانية): OT-11.
