# AGOS off-server backup sidecar (deploy/offsite-backup.sh). Small, no app code, no secrets baked in.
# rclone: R2 / B2 / S3 / Google Drive / sftp; age: client-side encryption; postgresql17-client: restore checks.
#
# age is built from source because the distribution's age 1.4.0 binary is linked with golang.org/x/crypto v0.55.0
# (GO-2026-6354, GO-2026-6355, fixed in v0.56.0) and no age release carries the fix yet. Same age v1.4.0 source,
# only x/crypto (and x/sys, x/term it requires) raised; every module is verified against go.sum and the Go checksum
# database (GONOSUMDB/GOFLAGS=-insecure are never set). Raise AGE_XCRYPTO only to a released version.
FROM golang:1.27.5-alpine3.25@sha256:116c17d8c68fa18fe4d06e6701246279c4640780f2b45d91282fa33b3bc8e3b1 AS age
ARG AGE_VERSION=v1.4.0
ARG AGE_XCRYPTO=v0.61.0
ENV CGO_ENABLED=0 GOTOOLCHAIN=local GOFLAGS=-trimpath GOSUMDB=sum.golang.org
WORKDIR /src
RUN dir=$(go mod download -json "filippo.io/age@${AGE_VERSION}" | sed -n 's/^\t"Dir": "\(.*\)",$/\1/p') \
 && test -n "$dir" && cp -r "$dir" /src/age && chmod -R u+w /src/age \
 && cd /src/age \
 && go get "golang.org/x/crypto@${AGE_XCRYPTO}" \
 && go build -ldflags "-s -w -X main.Version=${AGE_VERSION}" -o /out/ ./cmd/age ./cmd/age-keygen \
 && go version -m /out/age | grep -E "golang.org/x/crypto[[:space:]]+${AGE_XCRYPTO}[[:space:]]" \
 && /out/age --version

FROM alpine:3.25@sha256:69447917796609cfd4bc55d0e4989e311549510ca3c5ee4eb768e25dce5f78bc
# The test sandbox cannot reach https package mirrors through its proxy; apk verifies package signatures either way.
ARG APK_REPO_SCHEME=https
RUN if [ "$APK_REPO_SCHEME" = http ]; then sed -i 's#^https://#http://#' /etc/apk/repositories; fi \
 && apk add --no-cache rclone postgresql17-client ca-certificates tzdata \
 && if [ "$APK_REPO_SCHEME" = http ]; then sed -i 's#^http://#https://#' /etc/apk/repositories; fi
COPY --from=age /out/age /out/age-keygen /usr/local/bin/
RUN rclone version | head -n 1 && age --version && age-keygen --version && pg_restore --version
COPY offsite-backup.sh offsite-restore.sh restore-verify.sh backup-manifest.sql /script/
ENTRYPOINT ["sh", "/script/offsite-backup.sh"]
