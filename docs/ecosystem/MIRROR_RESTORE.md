# مرآة قابلة للاستعادة — التشغيل والأدلة

الأداة: `app/oss_mirror.py` · الاختبارات: `tests/test_oss_mirror.py` · السياسة: §§4 و5 و11 في
`docs/ecosystem/OSS_INTEGRATION_POLICY.md`

## المشكلة التي تحلها

`git clone` ينجح والمشروع غير قابل للاستعادة. استنساخ shallow يبدو كاملًا حتى تحتاج تاريخًا؛ مرآة لم تُجلب
ملفات LFS الخاصة بها تُفتح اليوم وتفشل يوم الاستعادة؛ مستودع أُعيد بلا commits الـsubmodules يشير إلى أشجار
لا يملكها أحد. لذلك لا تُنتج هذه الأداة «نسخة تفتح»، بل **حزمة** ومعها سجل إثبات، و`restore` يُعيد اشتقاق
السجل من الحزمة وحدها بينما المصدر الأصلي مفصول.

## بنية الحزمة

```
<dest>/repo.git              مرآة bare للمصدر: كل المراجع، تاريخ كامل، بلا ملف shallow
<dest>/submodules/<id>.git   مرآة bare لكل مستودع submodule يشير إليه أي مرجع
<dest>/lfs/objects/…         ملفات LFS منسوخة خارج repo.git كي لا تعتمد الاستعادة عليه
<dest>/agos-mirror.json      سجل الإثبات لآخر تشغيل
```

## الاستخدام

```bash
python -m app.oss_mirror mirror <source> <dest> [--expected-sha <40hex>] [--allow-file]
python -m app.oss_mirror verify <dest>
python -m app.oss_mirror restore <dest> <work> [--ref <branch|tag|sha>]
python -m app.oss_mirror recover <dest>          # بعد انقطاع أثناء الاستبدال
```

`restore --ref` يستعيد فرعًا أو وسمًا من المرآة لا رأس المصدر فقط. ومقاليد الـsubmodules تُختار بـ(المسار،
gitlink commit، الاسم) معًا: الاسم نفسه قد يشير إلى مستودعين مختلفين على فرعين، والقاموس باسم واحد كان يخدم
الفرعين بسجل واحد.

- المصدر الافتراضي المسموح: `https` فقط. المصادر المحلية أو `file://` تحتاج `--allow-file` صراحةً (الاختبارات).
- `ssh` غير مسموح افتراضيًا.
- رمز الخروج 1 يعني وجود `gaps` (نقص مُسجّل)، لا رسالة نجاح؛ و2 يعني رفضًا قبل البدء.

## ما يتحقق منه `mirror`

| البند | كيف يُتحقق | ماذا يعني الفشل |
| --- | --- | --- |
| تاريخ كامل | `git clone --mirror --no-local` ثم وجود `repo.git/shallow` يُرفض | المصدر نفسه shallow ⇒ استثناء |
| SHA | `commit.head` من `rev-parse`، ومقارنته بـ`--expected-sha` إن مُرّر | عدم التطابق ⇒ رفض، لا تسجيل |
| المراجع | `git show-ref` كاملًا في `history.refs` | — |
| السلامة | `git fsck --strict` | استثناء |
| LFS | كل pointer في قاعدة الكائنات يُقرأ نصه، ويُقارن **`size` المُعلن في الـpointer** بحجم الملف على القرص، **ثم تُحسب `sha256` للملف وتُقارن بالـoid**؛ وكل مقطع من مسار الكائن يُرفض إن كان رابطًا رمزيًا، والمسار النهائي يجب أن يبقى داخل الحزمة | `lfs_missing` / `lfs_disk_size_mismatch` / `lfs_symlink` في `gaps` |
| Submodules | gitlinks في كل مرجع، و`.gitmodules` **لكل مرجع على حدة**، ومرآة كل مستودع، ووجود الـcommit المثبّت | `submodule_commit_missing` |
| سلامة مرآة submodule | `shallow` مرفوض، `fsck --strict`، وعدد المراجع والـcommits مسجّل في السجل، **وبصمة حتمية لمجموعة المراجع (الاسم وSHA لكل مرجع) تُسجَّل وتُعاد اشتقاقها وتُقارن** | `submodule_shallow` / `submodule_fsck_failed` / `submodule_refs_fingerprint_missing` |
| تحديث مرآة قائمة | فشل `fetch` يوقف العملية ولا يُنتج سجلًا يوحي بالنجاح | استثناء، والسجل السابق يبقى كما هو |
| ذرّية التحديث | البناء يجري في مجلد staging ثم يُستبدل بعد نجاح كل الفحوص | فشل متأخر (بعد نجاح `fetch`) لا يغيّر الحزمة السابقة |
| هوية سجل submodule | (المسار، gitlink commit، الاسم، **بصمة sha256 للعنوان الخام**) — والتباس ⇒ رفض | سجلان لنفس gitlink من مصدرين يبقيان منفصلين، حتى لو تطابق العنوان بعد التنقيح |
| ثقة السجل | المخطط والبصمة قبل أي استخدام، وكل مسار مرآة يُحصر داخل الحزمة | سجل معدّل أو مسار خارج الحزمة يُرفض قبل تشغيل git |
| سلامة النسخة قبل الاعتماد | مشتقة من محتوى Git: المراجع، مؤشرات LFS، gitlinks و`.gitmodules`، ثم مقارنة ثنائية الاتجاه بالسجل | لا تُحذف نسخة قديمة قبل أن تثبت سلامة الباقية |
| الانقطاع أثناء الاستبدال | `recover` يعيد نسخة سليمة، ويرفض غير السليمة | `.<name>.old-*` لا يُعتمد إلا بعد فحص |
| تحديث مرايا submodules | كل مرآة قائمة تُحدَّث من مصدرها، ثم تُفحص كالأصل | commit جديد غير موجود ⇒ لا يُسجّل مرآة قديمة كأنها محدثة |

`lfs.verified` لا يعني «الأداة قالت نعم»: يعني أن كل oid له ملف بحجمه المعلن **وأن `sha256` للملف يساوي الـoid** —
والـoid هو تجزئة المحتوى، فقلب بايت واحد يكسر الدليل حتى لو بقي الحجم مطابقًا. و`lfs.hashed` يعلن كم ملفًا جرى
تجزئته فعلًا.

`.gitmodules` يُقرأ لكل مرجع على حدة: submodule قد يُعاد توجيهه أو يُسمّى باسم آخر بين فرع وآخر، ومطابقة gitlink
من فرع ببيانات HEAD تربطه بمستودع خاطئ. ومرآة كل submodule تُفحص مثل الأصل — لا يكفي وجود الـcommit المثبّت.

## ما يتحقق منه `restore`

يُستنسخ من الحزمة وحدها، مع `GIT_ALLOW_PROTOCOL=file` فقط (الشبكة ممنوعة على مستوى git نفسه).

حدّ الثقة في الـsubmodules: `.gitmodules` في الشجرة المستعادة هو محتوى upstream، أي مدخل غير موثوق. لذلك:

1. يُقرأ من الشجرة ويُطابق اسمًا وعنوانًا مع سجل الحزمة.
2. أي submodule في الشجرة **لا مرآة له في الحزمة** يرفض الاستعادة كلها بدل أن يترك git يعود إلى عنوان
   `.gitmodules` (حالة `max_submodule_depth=0` أو مخطط مرفوض هي الحالة الخطرة بالضبط).
3. عنوان مختلف عن المسجّل ⇒ رفض.
4. الإعداد يُكتب بمفتاح **الاسم** (`submodule.<name>.url`) لا بالمسار: git يفتح الإعداد بالاسم، والمسار قد يختلف عنه.
5. `submodule update --init` بلا `--recursive`، فلا يُتبع `.gitmodules` متداخل لم تُرآه الحزمة.
6. بعد التهيئة يُفحص `remote.origin.url` لكل submodule ويجب أن يكون **داخل الحزمة**؛ أي مصدر آخر يُفشل الاستعادة.
7. السجل المستخدم للاستعادة يُختار بأربعة أجزاء معًا: (المسار، gitlink commit، الاسم، **بصمة العنوان الخام** —
   sha256 للنص كما هو، لا للعنوان المنقّح): التنقيح يحذف query، وعنوانان يختلفان في query فقط كانا يتطابقان بعده.
   لذلك تُرفض عناوين submodule التي تحمل `?` أو `#` أصلًا (`submodule_url_query_refused`)، لأن الأداة لا تملك
   هوية أمينة لها. الاسم نفسه قد
   يشير إلى مستودعين مختلفين على فرعين، والـgitlink قد يتطابق أيضًا — فاختيار جزء ناقص يختار مرآة الخصم.
   لا يوجد اختيار «الأقرب»: إن لم يوجد سجل واحد مطابق تمامًا تُرفض الاستعادة، والتباس سجلين متطابقين يُرفض قبل
   أي clone (`_assert_evidence_consistent`).

ثم يُعاد التحقق من:

- رأس الشجرة يطابق الـSHA المسجّل.
- كل مرجع مسجّل موجود بنفس الـSHA في نسخة الاستعادة.
- كل ملف LFS في شجرة العمل موجود بحجمه المعلن، لا pointer.
- كل submodule مُهيّأ عند الـcommit المثبّت.
- `network_allowed: false`.

## Idempotency

البصمة `digest` تُحسب على المحتوى فقط: SHA الرأس، المراجع مرتّبة، oids وحجوم LFS، مسارات وcommits
submodules، و`gaps`. **تُستثنى** أزمنة التشغيل والمسارات المحلية. فإعادة التشغيل على مصدر لم يتغير تعطي نفس
البصمة حرفيًا، وتغيّر المصدر يعطي بصمة مختلفة مع `commit.head` الجديد — لا يُخفى التغيير ولا يُدّعى أنه لا شيء.

## الحدود المعروفة (مسجّلة كـgaps، لا مخفية)

- **submodules متداخلة**: يُكتشف وجودها ويُسجّل `nested_submodules_not_mirrored`. لا تُدّعى الاستعادة الكاملة لها.
- **مسح الكائنات**: قاعدة كائنات أكبر من `MAX_OBJECT_SCAN` تُسجّل `object_scan_limited` بدل مسح صامت.
- **موضع ملفات LFS**: تبقى في الحزمة (هي الأرشيف). شجرة الاستعادة كاملة، لكن الحزمة تبقى مصدر الوسائط؛
  `verify` يثبت أنها ما زالت فيها.
- **لا تشغيل لكود المشروع**: لا checkout وقت المرآة، لا hooks، لا build.
- **السجل ليس دليل أصالة**: بصمة السجل تكشف تعديلًا لم يُعَد ختمه فقط. سجل يمكن إعادة ختمه بعد حذف سطر، فيصير
  متماسكًا وخاطئًا. لذلك يشتق فحص السلامة الحقيقة من محتوى Git نفسه: كل المراجع، وكل مؤشر LFS في قاعدة الكائنات،
  وكل gitlink و`.gitmodules` في كل مرجع — ثم يقارن بالسجل **في الاتجاهين**، ويرفض المفقود والزائد وغير المسجّل،
  ويفحص كل ملف LFS بالـsha256 **وبالحجم المُعلن في الـpointer وبلا رابط رمزي يخرج من الحزمة**، وكل مرآة submodule
  (حصر، وجود، shallow، fsck، الـcommit المثبّت، وبصمة المراجع، وانحراف التاريخ).
  إن تعذّر مسح قاعدة الكائنات سجل `lfs_scan_limited` ورُفضت الحزمة: «لم أستطع الإثبات» ليس «سليم».
- **السجل مدخل غير موثوق**: قبل أي استخدام يُفحص المخطط والبصمة، وكل مسار مرآة يُحصر داخل الحزمة بعد
  `resolve()`؛ المسار المطلق و`..` والرابط الرمزي الذي يخرج كلها تُرفض **قبل** تشغيل أي أمر git، لا بعده.
  وبصمة السجل تشمل مسار المرآة وبصمة العنوان، فسجل عُدّل ليشير إلى مجلد آخر لا يمرّ بفحص البصمة.
- **ذرّية التحديث — قابلة للاستعادة، لا ذرّية**: الحزمة الجديدة تُبنى وتُفحص في مجلد شقيق ثم تُستبدل برنيمتين.
  بين الرنيمتين **المسار غير موجود**، وانقطاع هناك يترك الحزمة السابقة في `.<name>.old-*`. عند التشغيل التالي
  (أو بأمر `recover`) يُعاد النسخ **بعد** فحص كامل: السجل يطابق بصمته، ورأس المستودع يطابق المسجّل، و`fsck`
  سليم، والمستودع غير shallow، **وكل ملف LFS يُجزَّأ ويطابق oid، وكل مرآة submodule محصورة وموجودة وغير shallow
  و`san` وسليمة فحصًا والـcommit المثبّت فيها**. نسخة غير سليمة لا تُعتمد، ولا تُحذف نسخة قديمة قبل أن تثبت
  سلامة الباقية — إن كانت الحزمة الحالية غير سليمة ولا بديل سليم، يُرفض الأمر ويبقى كل شيء كما هو. هذا ما يستطيعه الكود، والتوثيق لا يسمّي الاستبدال atomic.
  فشل أثناء البناء نفسه لا يمسّ الحزمة الحالية إطلاقًا.
- **`verify` يعيد فحص تاريخ submodules**: لا يكتفي بوجود الـcommit المثبّت، بل يعيد `shallow` و`fsck` وعدد
  المراجع والـcommits ويقارنها بما سُجّل (`submodule_history_drift`). والعدد ليس هوية: مرآة أخرى قد تحمل العدد نفسه
  والـcommit المثبّت وتجتاز `fsck`، فالسجل يضم أيضًا `mirror_refs_fp` — بصمة sha256 لمجموعة (الاسم، SHA) لكل مرجع —
  تُشتق من المرآة نفسها عند `verify` و`recover` وتُقارن. البصمة **مشروطة لكل سجل يسمّي مرآة**، لا استنتاجًا من
  حقول العدّ: سجل حُذفت منه `mirror_refs` و`mirror_refs_fp` معًا ثم أُعيد ختمه يُرفض
  (`submodule_refs_fingerprint_missing`)، لأن غياب الإثبات ليس إثباتًا، والعدّ وحده لا يثبت أن المجموعة هي نفسها.
- **الوجهة الشبكية والأداة ليست جاهزة للاستيراد الحقيقي**: سجل الإثبات يسجّل `egress_guard: "dns-check-only"`.
  أي عنوان (`https` أو عنوان من `.gitmodules`) يُحلَّل ويُرفض إن كان loopback أو خاصًا أو
  link-local أو محجوزًا (`169.254.169.254` مثلًا) قبل أي اتصال. هذا حدّ يفرضه البرنامج على نفسه؛ إعادة توجيه
  بعد الفحص أو تغيّر DNS بين التحليل والاتصال لا يمنعه فحص داخل العملية، والطبقة التالية له وكيل egress أو
  netns — مسجّلة هنا كحدّ لا كضمان.
- **التنقيح**: `redact()` يحذف userinfo **وquery وfragment** معًا، لأن رمزًا في query ليس أقل خطورة من رمز في
  userinfo، والأداة لا تحتاج أيًّا منهما لتعرّف المصدر (scheme وhost وport وpath تكفي).

## مثال إثبات فعلي (بيئة محلية، مصدران مفصولان)

```
$ python -m app.oss_mirror mirror /tmp/demoworld/upstream /tmp/demoworld/bundle --allow-file
{"digest": "c8ab0944…54f39", "head": "58e221a5…cfef", "refs": 2, "lfs": 1, "submodules": 1, "gaps": []}

$ mv upstream upstream_gone; mv subrepo subrepo_gone      # المصدر وsubmodule لم يبقَ لهما أثر
$ python -m app.oss_mirror restore bundle restored
{
  "ok": true,
  "head": "58e221a5…cfef",
  "head_matches": true,
  "refs_missing": [],
  "lfs": {"files": 1, "missing": [], "sizes_match": true},
  "submodules": [{"path": "vendor/sub", "commit": "c6fbb741…427e", "initialized": true, "matches": true}],
  "submodule_update_exit": 0,
  "network_allowed": false
}
```

## الربط بالمانيفست (الخطوة التالية، غير منفَّذة هنا)

بعد استعادة ناجحة يُقصد أن يُسجَّل في `manifests/<id>.yaml`:

- `source.git_history: complete` من `history.shallow == false` وعدد المراجع.
- `source.lfs: fetched_and_verified` من `lfs.verified` والعدد.
- `source.submodules: fetched_and_verified` من `submodules[*].present`.
- `verification.restore_test:` مسار ملف إخراج `restore` نفسه — لا كلمة «نجح».

المدقّق `app/oss_manifest.py` يقبل بعدها المستوى L2 فقط إذا كانت هذه الحقول مملوءة؛ وهو لا يتحقق من صدقها،
ولهذا يجب أن يكون الملف المُشار إليه هو إخراج الأداة، لا ملاحظة مكتوبة بيد.

## خريطة القبول

| شرط القبول | الاختبار |
| --- | --- |
| SHA | `test_expected_sha_is_checked_and_a_mismatch_is_refused` |
| Git history | `test_mirror_records_every_ref_the_full_history_and_no_shallow_file`، `test_a_shallow_source_is_refused` |
| LFS | `test_every_lfs_pointer_has_its_object_at_the_declared_size`، `test_restore_materialises_the_lfs_content_from_the_bundle` |
| Submodules | `test_the_submodule_commit_is_mirrored_and_pinned`، `test_restore_brings_back_the_submodule_at_its_pinned_commit` |
| Offline restore | `test_restore_rebuilds_the_project_with_the_upstream_gone` |
| Idempotency | `test_a_second_run_changes_nothing_and_says_so`، `test_a_changed_upstream_changes_the_digest_instead_of_hiding` |
| الأمن | `test_credentials_never_reach_the_evidence_or_an_error`، `test_no_secret_survives_redaction`، `test_a_destination_outside_the_work_root_is_refused`، `test_the_tool_refuses_to_take_over_a_directory_it_did_not_make` |
| submodule باسم ≠ مساره | `test_a_submodule_named_differently_from_its_path_is_restored_from_the_bundle` |
| `.gitmodules` غير موثوق | `test_restore_refuses_a_submodule_the_bundle_never_mirrored_instead_of_fetching_it` |
| تلف LFS بنفس الحجم | `test_verify_hashes_lfs_content_so_a_flipped_byte_is_caught` |
| `.gitmodules` لكل مرجع | `test_each_ref_is_matched_against_its_own_gitmodules` |
| سلامة مرآة submodule | `test_a_shallow_submodule_repository_is_recorded_as_a_gap`، `test_a_submodule_mirror_records_its_own_refs_commits_and_fsck` |
| فشل التحديث | `test_a_failed_refresh_aborts_instead_of_reporting_the_old_bundle_as_fresh` |
| وجهة داخلية | `test_a_destination_that_is_not_public_is_refused_before_any_connection`، `test_a_submodule_pointing_at_an_internal_address_is_refused` |
| استعادة فرع بعنوان مختلف | `test_each_branch_is_restored_with_its_own_submodule_record`، `test_restoring_a_ref_the_mirror_does_not_have_is_refused` |
| تحديث submodule بين تشغيلين | `test_a_second_mirror_run_picks_up_a_new_submodule_commit` |
| تلف تاريخ submodule | `test_verify_catches_a_submodule_mirror_that_lost_history`، `test_verify_catches_a_submodule_mirror_marked_shallow` |
| كائن LFS رابط خارجي | `test_an_lfs_object_that_links_out_of_the_bundle_is_refused`، `test_recover_does_not_adopt_a_leftover_whose_lfs_object_links_outside` |
| حجم كائن LFS | `test_a_truncated_lfs_object_is_a_size_finding_not_only_a_hash_finding`، `test_the_size_check_uses_the_pointer_not_the_record` |
| هوية مراجع مرآة submodule | `test_a_submodule_mirror_with_the_same_counts_and_another_ref_set_is_refused`، `test_recover_refuses_a_leftover_with_the_same_counts_and_another_ref_set`، `test_a_record_without_a_ref_fingerprint_is_unsound_even_when_resealed`، `test_a_record_that_drops_the_ref_fingerprint_with_its_counts_is_unsound`، `test_recover_refuses_a_leftover_that_dropped_the_ref_fingerprint_with_its_counts` |
| فشل متأخر في التحديث | `test_a_late_failure_leaves_the_previous_bundle_untouched` |
| gitlink واحد ومصدران | `test_one_gitlink_two_sources_keeps_two_records_and_restores_each_branch` |
| التباس السجلات | `test_an_ambiguous_record_set_refuses_the_restore_without_touching_any_source`، `test_a_record_with_a_changed_url_still_refuses` |
| الانقطاع بين الرنيمتين | `test_recovery_after_a_crash_between_the_two_renames`، `test_a_leftover_bundle_is_restored_by_the_next_mirror_run` |
| رفض النسخة غير السليمة | `test_recovery_refuses_an_unsound_leftover`، `test_recovery_refuses_a_leftover_whose_record_does_not_match_its_content` |
| فشل رنيمة staging | `test_a_failed_second_rename_puts_the_previous_bundle_back`، `test_a_successful_refresh_leaves_no_staging_or_trash_directories` |
| مسار مرآة خارج الحزمة | `test_a_mirror_path_outside_the_bundle_is_refused_before_git_runs`، `test_an_absolute_mirror_path_is_refused`، `test_a_dotdot_mirror_path_is_refused`، `test_a_symlinked_mirror_that_escapes_the_bundle_is_refused`، `test_a_record_edited_without_resealing_is_refused` |
| هوية العنوان بالبصمة | `test_two_urls_that_differ_only_in_query_keep_distinct_identities`، `test_a_submodule_url_with_a_query_is_refused_rather_than_half_identified` |
| سجل معاد ختمه وكاذب | `test_a_record_with_a_deleted_lfs_entry_is_unsound_even_when_resealed`، `test_a_record_with_a_deleted_submodule_entry_is_unsound_even_when_resealed`، `test_a_record_with_an_extra_submodule_entry_is_unsound`، `test_a_record_with_a_changed_submodule_url_is_unsound` |
| كائنات LFS زائدة أو بحجم مختلف | `test_an_unrecorded_lfs_object_on_disk_is_detected`، `test_a_record_with_a_changed_lfs_oid_or_size_is_unsound` |
| مرجع لا يعرفه السجل | `test_a_ref_the_record_does_not_know_is_detected` |
| سلامة النسخة قبل الاعتماد | `test_recover_refuses_a_self_consistent_but_incomplete_copy_and_keeps_the_backup`، `test_recovery_replaces_an_unsound_bundle_with_a_sound_leftover`، `test_a_leftover_that_lost_an_lfs_object_is_not_adopted`، `test_a_leftover_with_a_broken_submodule_mirror_is_not_adopted`، `test_a_sound_current_bundle_still_cleans_leftovers` |
| Evidence | `test_verify_rederives_the_record_from_the_bundle_alone`، `test_a_deleted_lfs_object_is_reported_by_verify` |
