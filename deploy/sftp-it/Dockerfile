# sftp endpoint of the offsite-backup integration test only (tests/integration/offsite_roundtrip.sh). Never deployed.
# Replaces atmoz/sftp:alpine, whose newest digest still ships shadow 4.20.4-r1 (High CVE-2026-150246, fixed in
# 4.20.5-r0 in Alpine 3.25). Built from the same pinned alpine:3.25 as agos-offsite and agos-vault-v2, so it adds
# no new registry image to scan, and the busybox floor is the one agos-offsite already enforces.
FROM alpine:3.25@sha256:deacde40308b959536d03736c06b3d40e090189155a25fe244ec5c606cf9dc2e
ARG APK_REPO_SCHEME=https
RUN if [ "$APK_REPO_SCHEME" = http ]; then sed -i 's#^https://#http://#' /etc/apk/repositories; fi \
 && apk add --no-cache openssh-server 'busybox>=1.38.0-r13' 'busybox-binsh>=1.38.0-r13' 'ssl_client>=1.38.0-r13' \
 && for p in busybox busybox-binsh ssl_client; do apk info -e "$p>=1.38.0-r13" > /dev/null || exit 1; done \
 && if apk info -e shadow > /dev/null; then apk info -e 'shadow>=4.20.5-r0' > /dev/null || exit 1; fi \
 && if [ "$APK_REPO_SCHEME" = http ]; then sed -i 's#^http://#https://#' /etc/apk/repositories; fi
COPY entrypoint.sh /entrypoint.sh
ENTRYPOINT ["sh", "/entrypoint.sh"]
