# AGOS off-server backup sidecar (deploy/offsite-backup.sh). Small, no app code, no secrets baked in.
# rclone: R2 / B2 / S3 / Google Drive / sftp; age: client-side encryption; postgresql17-client: restore checks.
FROM alpine:3.25@sha256:69447917796609cfd4bc55d0e4989e311549510ca3c5ee4eb768e25dce5f78bc
# The test sandbox cannot reach https package mirrors through its proxy; apk verifies package signatures either way.
ARG APK_REPO_SCHEME=https
RUN if [ "$APK_REPO_SCHEME" = http ]; then sed -i 's#^https://#http://#' /etc/apk/repositories; fi \
 && apk add --no-cache rclone age postgresql17-client ca-certificates tzdata \
 && if [ "$APK_REPO_SCHEME" = http ]; then sed -i 's#^http://#https://#' /etc/apk/repositories; fi \
 && rclone version | head -n 1 && age --version && pg_restore --version
COPY offsite-backup.sh offsite-restore.sh restore-verify.sh backup-manifest.sql /script/
ENTRYPOINT ["sh", "/script/offsite-backup.sh"]
