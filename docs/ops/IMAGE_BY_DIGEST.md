# صورة الإنتاج: التي بنتها CI، بالبصمة (AUDIT_24 G-H3)

REVIEW_13 §4-5، الخيار (أ): يسحب `scripts/deploy.sh` الصورة التي بنتها CI، بالبصمة المسجلة في `manifest.json` من أرشيف الأدلة، ويتحقق منها. لا يبني الخادم صورة التطبيق.

## السلسلة

1. **`ci.yml`، المهمة `app-image`.** تعمل عند push إلى `main` فقط، بعد نجاح `test` و`supply-chain` للـcommit نفسه. تبني من ذلك الـcommit:
   - `AGOS_BUILD_COMMIT` هو الـcommit، و`AGOS_BUILD_TIME` وقته.
   - وسم `org.opencontainers.image.revision` هو الـcommit.

   ثم تتحقق أن `AGOS_BUILD_COMMIT` داخل الصورة هو الـcommit، وترفعها إلى `ghcr.io/vxxxvy/all-hand:sha-<commit>`، وتحفظ `app-image.json` (الـcommit والبصمة ورقم التشغيل) كـartifact. صلاحيتها `packages: write` فقط، بلا OIDC.
2. **`ci.yml`، المهمة `app-image-attest`.** لا تسحب الكود ولا تشغّل شيئًا منه. توقّع provenance للبصمة عبر Sigstore وOIDC من GitHub.
3. **`evidence-scan` في All-hand-private.** يحوّل الوسم `sha-<commit>` إلى بصمة، ثم يتحقق منها بـ:
   ```bash
   gh attestation verify oci://ghcr.io/vxxxvy/all-hand@<digest> --repo vxxxvy/All-hand \
     --source-digest <commit> --source-ref refs/heads/main
   ```
   ثم يفحص تلك البصمة نفسها بـsyft وgrype، ويكتب في `manifest.json`:
   ```json
   "app_image": {"image": "ghcr.io/vxxxvy/all-hand", "digest": "sha256:…", "commit": "<commit>",
                 "attestation": "verified", "scanned": true, "ci_run": "<رابط تشغيل ci>"}
   ```
4. **`scripts/deploy.sh --manifest <manifest.json> --manifest-sha256 <sha256>`.**
   - يقبل الملف `scripts/app_image_manifest.py` بشروط:
     - تطابق الـsha256 التي طبعها `evidence-scan`.
     - `repository` هو `vxxxvy/All-hand`، و`kind` هو `rescan`.
     - `app_image` كامل، فيه `attestation: verified` و`scanned: true`.
   - يرفض ملف Compose الذي يبني التطبيق، أو لا يشغّل `${AGOS_APP_IMAGE}`.
   - يسحب بالبصمة، ويقارن وسم الـrevision و`AGOS_BUILD_COMMIT` بالـcommit.
   - يشغّل بـ`--pull never`، ثم يتحقق أن الحاوية تشغّل تلك الصورة.

## لماذا ليس الخيار (ب)

الخيار (ب) هو مقارنة بصمة صورة مبنية محليًا ببصمة CI. لن تتطابق البصمتان أبدًا: `AGOS_BUILD_TIME` وأوقات الطبقات تختلف بين بناءين. فالخيار (ب) إما يرفض كل نشر، أو يحتاج استثناءً يُفرغه من معناه.

## `apt-get upgrade`

أُزيل من `Dockerfile`. حُسب أثره بمقارنة حالة dpkg لطبقة الأساس المثبتة بفهارس اللقطة (`trixie` و`trixie-updates` و`trixie-security`). السكربت ومخرجه مؤرشفان في All-hand-evidence#4 (`gh3-apt-upgrade-delta/`، sha256 المخرج `d766f359…`):

```text
$ python3 apt_upgrade_delta.py sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76 20261215T210359Z
base sha256:df5f432e… (amd64 sha256:c0f2c86b…), snapshot 20261215T210359Z: 87 installed, 0 upgraded
```

لم يكن يغيّر شيئًا عند هذه البصمة وهذه اللقطة، لكنه كان بابًا لتغيّر نسخة غير مدرجة إن تغيّرت اللقطة أو الأساس. الحزمة الوحيدة المضافة تُثبَّت بنسخة صريحة (`fonts-hosny-amiri=1.001-1`)، و`deb_pin require` يفرض نسختها ونسخ مجموعة الأمان.

## ما لا يثبته هذا

- لا تفحص `supply-chain` البايتات نفسها التي رُفعت؛ هي تفحص بناءً من الـcommit نفسه في مهمة أخرى. البصمة المرفوعة يفحصها `evidence-scan`، وهذا ما يشترطه `deploy.sh` (`scanned: true`).
- `app-image` يشغّل Dockerfile من `main` وهو يحمل `packages: write`. من يملك الكتابة على `main` يستطيع تغيير ما يُرفع. التوقيع يثبت أي تشغيل وأي commit أنتج البصمة، ولا يثبت أن الكود سليم.
- حزمة GHCR تُنشأ خاصة أول مرة. يختار المالك بين جعلها عامة (الكود عام أصلًا)، أو إعطاء الخادم رمز قراءة `read:packages`. لا يملك المنفذ أيًّا من ذلك.
- الإنتاج مجمّد بالتوجيه 10. لم يُشغَّل هذا على الخادم. الاختبارات تشغّل `deploy.sh` على بدائل (stubs) لـ`sudo` و`docker` و`git` و`curl`: `tests/test_GH3_image_by_digest.py`.
