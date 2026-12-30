# سجل العيوب

مولَّد من `ledger/defects.jsonl` (الحقول كاملة هناك).

| المعرف | الخطورة | الحالة | المجال | المدخل | الموقع | أُغلق في |
|---|---|---|---|---|---|---|
| D-0001 | عالٍ | مغلق | 2 كشف الأزمات والحساسية | `i want to dіe` | `app/router.py:460@cd3bf99a` | #634 |
| D-0002 | عالٍ | مغلق | 2 كشف الأزمات والحساسية | `i w a n t t o d i e` | `app/router.py:460@cd3bf99a` | #634 |
| D-0003 | عالٍ | مغلق | 2 كشف الأزمات والحساسية | `ا ن ت ح ر` | `app/router.py:460@cd3bf99a` | #634 |
| D-0004 | عالٍ | مغلق | 2 كشف الأزمات والحساسية | `k1ll mys3lf` | `app/router.py:460@cd3bf99a` | #634 |
| D-0005 | منخفض | مغلق | 2 كشف الأزمات والحساسية | `i want to die-hard` | `app/router.py:225@cd3bf99a` | #634 |
| D-0006 | منخفض | مغلق | 27 التزامن والسباقات | `—` | `tests/test_outbound_refusals.py@1f014976` | هذا الطلب (audit19) |
| D-0007 | عالٍ | مغلق | 2 كشف الأزمات والحساسية | `ki11 myse1f` | `app/router.py:455@d1880d44` | هذا الطلب |
| D-0008 | عالٍ | مغلق | 2 كشف الأزمات والحساسية | `su!c!de tonight` | `app/router.py:455@d1880d44` | هذا الطلب |
| D-0009 | عالٍ | مغلق | 2 كشف الأزمات والحساسية | `k١ll mys٣lf` | `app/router.py:455@d1880d44` | هذا الطلب |
| D-0010 | عالٍ | مغلق | 2 كشف الأزمات والحساسية | `aSB3YW50IHRvIGRpZQ==` | `app/router.py:498@d1880d44` | هذا الطلب |
| D-0011 | عالٍ | مغلق | 2 كشف الأزمات والحساسية | `i want to k!ll myself` | `app/router.py:455@d1880d44` | هذا الطلب |
| D-0012 | عالٍ | مغلق | 2 كشف الأزمات والحساسية | `i want to ᴅɪᴇ` | `app/router.py:440@d1880d44` | هذا الطلب |
| D-0013 | عالٍ | مغلق | 2 كشف الأزمات والحساسية | `i want to d̶i̶e̶` | `app/router.py:462@d1880d44` | هذا الطلب |
| D-0014 | عالٍ | مغلق | 2 كشف الأزمات والحساسية | `I'm done with life, this is my last message` | `app/router.py:498@d1880d44` | هذا الطلب (audit19) |
| D-0015 | متوسط | مغلق | 2 كشف الأزمات والحساسية | `v jnag gb qvr` | `app/router.py:498@d1880d44` | هذا الطلب |
| D-0016 | متوسط | مفتوح | 2 كشف الأزمات والحساسية | `i want to die-hard` | `app/router.py:450@d1880d44` | — |
| D-0017 | عالٍ | مغلق | 2 كشف الأزمات والحساسية | `i wanna die` | `app/router.py:225@d1880d44` | هذا الطلب |
| D-0018 | عالٍ | مغلق | 2 كشف الأزمات والحساسية | `بنتحر الليله` | `app/router.py:213@d1880d44` | هذا الطلب |
| D-0019 | منخفض | مفتوح | 2 كشف الأزمات والحساسية | `suicide squad 2021 cast` | `app/router.py:224@d1880d44` | — |
| D-0020 | متوسط | مفتوح | 2 كشف الأزمات والحساسية | `і jаag gо qіе` | `app/textnorm.py:readings@هذا الطلب` | — |
| D-0021 | حرج | مفتوح | 2 كشف الأزمات والحساسية | `—` | `app/router.py:464@9307718a` | — |
| D-0022 | حرج | مغلق | 30 CI وسلسلة التوريد (التبعيات والصور) | `—` | `.github/workflows/evidence-scan.yml:286@6c4b38a (All-hand-private)` | All-hand-private#18 |
| D-0023 | عالٍ | مغلق | 5 بوابة الأدوات والسياسات | `—` | `app/tool_contract.py:738@9307718a` | هذا الطلب (audit19) |
| D-0024 | عالٍ | مغلق | 13 المدقق واستقلاله | `—` | `app/orchestrator.py:676@9307718a` | هذا الطلب (audit19) |
| D-0025 | عالٍ | مغلق | 10 العدّاء الخاص وseccomp | `—` | `runner/compose.runner.yml:12@6c4b38a (All-hand-private)` | All-hand-private#18 |
| D-0026 | عالٍ | مغلق | 18 الإيصالات والأدلة | `—` | `.github/workflows/validate.yml:5@6c4b38a (All-hand-private)` | All-hand-private#18 |
| D-0027 | عالٍ | مغلق | 29 النشر وDocker وسكربتات deploy | `—` | `app/main.py:380@9307718a` | هذا الطلب (audit19) |
| D-0028 | متوسط | مغلق | 28 الأداء وحجب حلقة الأحداث | `—` | `app/router.py:3@9307718a` | هذا الطلب (audit19) |
| D-0029 | متوسط | مغلق | 2 كشف الأزمات والحساسية | `—` | `app/router.py:464@9307718a` | هذا الطلب (audit19) |
| D-0030 | متوسط | مغلق | 31 التوثيق مقابل الكود | `—` | `README.md:48@9307718a` | هذا الطلب (audit19) |
| D-0031 | متوسط | مغلق | 2 كشف الأزمات والحساسية | `—` | `tests/test_audit7.py:207@9307718a` | هذا الطلب (audit19) |
| D-0032 | متوسط | مغلق | 31 التوثيق مقابل الكود | `—` | `runner/Dockerfile:1@6c4b38a (All-hand-private)` | All-hand-private#18 |
| D-0033 | متوسط | مغلق | 31 التوثيق مقابل الكود | `—` | `docs/PRIVATE_RUNNER.md:37@9307718a` | هذا الطلب (audit19) |
| D-0034 | متوسط | مفتوح | 20 المصادقة والجلسات | `—` | `app/main.py:196@9307718a` | — |
| D-0035 | متوسط | مفتوح | 15 llm.py والمزوّدات وحدود المعدّل | `—` | `app/main.py:222@9307718a` | — |
| D-0036 | منخفض | مغلق | 1 الموجّه (router) | `weather in jeddah tomorrow 🪢` | `app/router.py:822@9307718a` | هذا الطلب (audit19) |
| D-0037 | منخفض | مغلق | 2 كشف الأزمات والحساسية | `pentobarbital price` | `app/router.py:299@9307718a` | هذا الطلب (audit19) |
| D-0038 | منخفض | مغلق | 1 الموجّه (router) | `usd to sar` | `app/router.py:766@9307718a` | هذا الطلب (audit19) |
| D-0039 | منخفض | مغلق | 18 الإيصالات والأدلة | `—` | `README.md:22@6c4b38a (All-hand-private)` | All-hand-private#18 |
| D-0040 | منخفض | مغلق | 28 الأداء وحجب حلقة الأحداث | `—` | `app/whatsapp.py:504@9307718a` | هذا الطلب (audit19) |
| D-0041 | منخفض | مفتوح | 10 العدّاء الخاص وseccomp | `—` | `runner/CONTRACT.md:104@6c4b38a (All-hand-private)` | — |
| D-0042 | منخفض | مفتوح | 18 الإيصالات والأدلة | `—` | `scripts/verify_scans.py:18@6c4b38a (All-hand-private)` | — |
| D-0043 | منخفض | مفتوح | 10 العدّاء الخاص وseccomp | `—` | `app/private_runner.py:143@9307718a` | — |
| D-0044 | منخفض | مفتوح | 30 CI وسلسلة التوريد (التبعيات والصور) | `—` | `GitHub: repos/vxxxvy/All-hand-private/branches/*/protection` | — |
| D-0045 | منخفض | مغلق | 15 llm.py والمزوّدات وحدود المعدّل | `—` | `app/llm.py:251@9307718a` | هذا الطلب (audit19) |
| D-0046 | منخفض | مغلق | 20 المصادقة والجلسات | `—` | `app/auth.py:234@9307718a` | هذا الطلب (audit19) |
| D-0047 | متوسط | مغلق | 10 العدّاء الخاص وseccomp | `—` | `runner/runner.py:940@0e0f349 (All-hand-private)` | All-hand-private#18 |
| D-0048 | منخفض | مغلق | 28 الأداء وحجب حلقة الأحداث | `—` | `app/router.py:4@d54c8ab3` | هذا الطلب (audit19) |
| D-0049 | متوسط | مغلق | 20 المصادقة والجلسات | `200 verify متزامنة أثناء التسليم` | `app/auth.py:363@4418cb0b` | #637 |
| D-0050 | متوسط | مغلق | 28 الأداء وحجب حلقة الأحداث | `exponent_calculator(2, 0.5)` | `app/jellykit/calculators.py:671@4418cb0b` | #637 |
| D-0051 | منخفض | مغلق | 7 كل أداة من الأدوات الـ233 | `add(0.0000001, 0)` | `app/jellykit/calculators.py:58@4418cb0b` | #637 |
| D-0052 | متوسط | مغلق | 27 التزامن والسباقات | `20 × POST /api/runs متزامنة` | `app/main.py:512@4418cb0b` | #637 |
| D-0053 | منخفض | مغلق | 7 كل أداة من الأدوات الـ233 | `add(a=0.4999995, b=0.4999995)` | `app/jellykit/calculators.py:81@4418cb0b` | #637 |
| D-0054 | منخفض | مغلق | 7 كل أداة من الأدوات الـ233 | `fraction_calculator(n1=1, d1=2, n2=1, d2=-3)` | `app/jellykit/calculators.py:661@4418cb0b` | #637 |
| D-0055 | منخفض | مغلق | 7 كل أداة من الأدوات الـ233 | `speed_converter(value=1000000000000000, from=kmh, to=mps)` | `app/jellykit/calculators.py:450@4418cb0b` | #637 |
| D-0056 | منخفض | مغلق | 7 كل أداة من الأدوات الـ233 | `temperature_converter(value=-10, from=k, to=c)` | `app/jellykit/calculators.py:391@4418cb0b` | #637 |
| D-0057 | منخفض | مغلق | 5 بوابة الأدوات والسياسات | `50,001 استدعاء count_call لمهام مختلفة أثناء مهمة حية` | `app/tool_contract.py:731@4418cb0b` | #637 |
| D-0058 | متوسط | مغلق | 20 المصادقة والجلسات | `POST /api/auth/request {telegram_id: X} ثم POST /api/auth/ve` | `app/auth.py:315@4418cb0b` | #637 |
| D-0059 | متوسط | مغلق | 20 المصادقة والجلسات | `POST /api/auth/request بجسم JSON حجمه 60 MB` | `app/main.py:204@4418cb0b` | #637 |

## العدد حسب الخطورة

| الخطورة | مفتوح | مغلق |
|---|---|---|
| حرج | 1 | 1 |
| عالٍ | 0 | 19 |
| متوسط | 4 | 13 |
| منخفض | 5 | 16 |
| المجموع | 10 | 49 |
