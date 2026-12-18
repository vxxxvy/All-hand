# AGOS off-server backup sidecar (deploy/offsite-backup.sh). Small, no app code, no secrets baked in.
# rclone: R2 / B2 / S3 / Google Drive / sftp; age: client-side encryption; postgresql17-client: restore checks.
#
# age is built from source because the distribution's age 1.4.0 binary is linked with golang.org/x/crypto v0.55.0
# (GO-2026-6354, GO-2026-6355, fixed in v0.56.0) and no age release carries the fix yet. Same age v1.4.0 source,
# only x/crypto (and x/sys, x/term it requires) raised; every module is verified against go.sum and the Go checksum
# database (GONOSUMDB/GOFLAGS=-insecure are never set). Raise AGE_XCRYPTO only to a released version.
#
# rclone is built from source for the same reason: Alpine 3.25's rclone 1.76.0-r0 is built with go1.27.4 and
# golang.org/x/net v0.62.0 (GO-2026-7037/7038/7051/7052, fixed in Go 1.27.5 and x/net v0.64.0), and no rclone release
# carries x/net v0.64.0 yet (v1.76.1 still requires v0.62.0). Same rclone v1.76.0 source as the apk, built with the
# pinned Go 1.27.5 toolchain; only x/net (and the x/ modules it requires) raised, verified exactly like age. Built
# in the module's own tree, so `go version -m` reports the main module as (devel); the release identity is checked
# via `rclone version` (fs.VersionTag of the downloaded v1.76.0 module, empty VersionSuffix as in release builds).
FROM golang:1.27.5-alpine3.25@sha256:8a75a689dd0c842764e6df05ff6d8a06fd2c2824f3668352f747bef28e6b39fa AS age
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

FROM golang:1.27.5-alpine3.25@sha256:8a75a689dd0c842764e6df05ff6d8a06fd2c2824f3668352f747bef28e6b39fa AS rclone
# Not RCLONE_*-prefixed names rclone would read: rclone maps every RCLONE_<FLAG> environment variable to a flag, and
# build ARGs are in the RUN environment (RCLONE_VERSION=v1.76.0 broke `rclone version` in run 49801214614).
ARG SRC_RCLONE_TAG=v1.76.0
ARG SRC_RCLONE_XNET=v0.64.0
ENV CGO_ENABLED=0 GOTOOLCHAIN=local GOFLAGS=-trimpath GOSUMDB=sum.golang.org
WORKDIR /src
RUN dir=$(go mod download -json "github.com/rclone/rclone@${SRC_RCLONE_TAG}" | sed -n 's/^\t"Dir": "\(.*\)",$/\1/p') \
 && test -n "$dir" && cp -r "$dir" /src/rclone && chmod -R u+w /src/rclone \
 && cd /src/rclone \
 && go get "golang.org/x/net@${SRC_RCLONE_XNET}" \
 && go build -ldflags "-s -w -X github.com/rclone/rclone/fs.VersionSuffix=" -o /out/rclone . \
 && go version /out/rclone | grep -F ": go1.27.5" \
 && go version -m /out/rclone | grep -E "golang.org/x/net[[:space:]]+${SRC_RCLONE_XNET}[[:space:]]" \
 && go version -m /out/rclone | grep -E "^[[:space:]]+path[[:space:]]+github.com/rclone/rclone$" \
 && /out/rclone version | head -n 1 | grep -Fx "rclone ${SRC_RCLONE_TAG}"

FROM alpine:3.25@sha256:deacde40308b959536d03736c06b3d40e090189155a25fe244ec5c606cf9dc2e
# The test sandbox cannot reach https package mirrors through its proxy; apk verifies package signatures either way.
ARG APK_REPO_SCHEME=https
RUN if [ "$APK_REPO_SCHEME" = http ]; then sed -i 's#^https://#http://#' /etc/apk/repositories; fi \
 && apk add --no-cache postgresql17-client ca-certificates tzdata \
 && if [ "$APK_REPO_SCHEME" = http ]; then sed -i 's#^http://#https://#' /etc/apk/repositories; fi
# Alpine 3.25's base digest still ships busybox 1.38.0-r9 (CVE-2026-38753 and later busybox CVEs, fixed by
# 1.38.0-r13 in v3.25/main). A versioned apk add upgrades in place and fails the build if the fix is unavailable.
RUN if [ "$APK_REPO_SCHEME" = http ]; then sed -i 's#^https://#http://#' /etc/apk/repositories; fi \
 && apk add --no-cache 'busybox>=1.38.0-r13' 'busybox-binsh>=1.38.0-r13' 'ssl_client>=1.38.0-r13' \
 && apk version -t "$(apk info -v busybox 2>/dev/null | sed -n 's/^busybox-//p' | head -n1)" 1.38.0-r13 | grep -qE '^[>=]$' \
 && if [ "$APK_REPO_SCHEME" = http ]; then sed -i 's#^http://#https://#' /etc/apk/repositories; fi
COPY --from=age /out/age /out/age-keygen /usr/local/bin/
COPY --from=rclone /out/rclone /usr/local/bin/
RUN rclone version | head -n 1 && age --version && age-keygen --version && pg_restore --version
COPY offsite-backup.sh offsite-restore.sh restore-verify.sh backup-manifest.sql /script/
ENTRYPOINT ["sh", "/script/offsite-backup.sh"]
