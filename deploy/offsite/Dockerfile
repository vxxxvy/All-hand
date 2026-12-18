# AGOS off-server backup sidecar (deploy/offsite-backup.sh). Small, no app code, no secrets baked in.
# rclone: R2 / B2 / S3 / Google Drive / sftp; age: client-side encryption; postgresql17-client: restore checks.
FROM alpine:3.25@sha256:deacde40308b959536d03736c06b3d40e090189155a25fe244ec5c606cf9dc2e
# The test sandbox cannot reach https package mirrors through its proxy; apk verifies package signatures either way.
ARG APK_REPO_SCHEME=https
RUN if [ "$APK_REPO_SCHEME" = http ]; then sed -i 's#^https://#http://#' /etc/apk/repositories; fi \
 && apk add --no-cache rclone age postgresql17-client ca-certificates tzdata \
 && if [ "$APK_REPO_SCHEME" = http ]; then sed -i 's#^http://#https://#' /etc/apk/repositories; fi \
 && rclone version | head -n 1 && age --version && pg_restore --version
# Alpine 3.25's base digest still ships busybox 1.38.0-r9 (CVE-2026-38753 and later busybox CVEs, fixed by
# 1.38.0-r13 in v3.25/main). A versioned apk add upgrades in place and fails the build if the fix is unavailable.
RUN if [ "$APK_REPO_SCHEME" = http ]; then sed -i 's#^https://#http://#' /etc/apk/repositories; fi \
 && apk add --no-cache 'busybox>=1.38.0-r13' 'busybox-binsh>=1.38.0-r13' 'ssl_client>=1.38.0-r13' \
 && for p in busybox busybox-binsh ssl_client; do apk info -e "$p>=1.38.0-r13" > /dev/null || exit 1; done \
 && if [ "$APK_REPO_SCHEME" = http ]; then sed -i 's#^http://#https://#' /etc/apk/repositories; fi
COPY offsite-backup.sh offsite-restore.sh restore-verify.sh backup-manifest.sql /script/
ENTRYPOINT ["sh", "/script/offsite-backup.sh"]
