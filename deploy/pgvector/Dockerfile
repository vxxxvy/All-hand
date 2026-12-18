# AGOS PostgreSQL 17 + pgvector image: the restore drill's database (deploy/restore-check.sh builds it from here) and
# the off-server backup round trip (tests/integration/offsite_roundtrip.sh).
# pgvector v1.0.0 is the version in pgvector/pgvector:pg17@sha256:5b07d56d (vector.control default_version), the
# documented db image (deploy/BACKUPS.md): the restore manifest compares extversion, so the drill must match it.
#
# Why built: pgvector/pgvector:pg17@sha256:5b07d56d (2026-12-08, latest) has 57 blocking findings (grype DB
# 2026-12-18): gosu v1.20.0 built with go1.24.6 (38 stdlib), perl/libperl CVE-2026-151128/151129 (unfixed in
# Debian), glibc 2.41-12+deb13u5, and a libxml2 Critical Debian marks wont-fix. postgres:17-alpine3.25 has no perl,
# glibc or libxml2 finding, only the same go1.24.6 gosu and busybox 1.38.0-r9.
# Here: gosu 1.20 is rebuilt from its checksummed source with the pinned Go 1.27.5 toolchain, pgvector v1.0.0 is
# built from its checksummed source against the image's own PostgreSQL, busybox is raised to >=1.38.0-r13, and the
# build proves the result works: gosu drops to postgres, initdb, CREATE EXTENSION vector and a distance query.
FROM golang:1.27.5-alpine3.25@sha256:8a75a689dd0c842764e6df05ff6d8a06fd2c2824f3668352f747bef28e6b39fa AS gosu
ARG GOSU_TAG=1.20
ARG GOSU_SRC_SHA256=207a2045e890d3ca3326027c5f585733085960b401a49dbc00e3bb628c054cf8
ENV CGO_ENABLED=0 GOTOOLCHAIN=local GOFLAGS=-mod=readonly GOSUMDB=sum.golang.org GOPROXY=https://proxy.golang.org
RUN set -eu \
 && wget -q -O /tmp/gosu.tar.gz "https://github.com/tianon/gosu/archive/refs/tags/${GOSU_TAG}.tar.gz" \
 && echo "${GOSU_SRC_SHA256}  /tmp/gosu.tar.gz" | sha256sum -c - \
 && mkdir /src && tar -xzf /tmp/gosu.tar.gz -C /src --strip-components=1 && cd /src \
 && go mod download && go mod verify \
 && go build -trimpath -buildvcs=false -ldflags "-s -w" -o /out/gosu . \
 && go version /out/gosu | grep -F ": go1.27.5" \
 && /out/gosu --version | grep -F "${GOSU_TAG} (go1.27.5 on linux/"

FROM postgres:17-alpine3.25@sha256:84962f84a57fd2e6333de040999ad81cb6497e10bbf428579955fec06c5db325 AS pgvector
ARG PGVECTOR_TAG=v1.0.0
ARG PGVECTOR_SRC_SHA256=4c51677b5620bce4544f06b34e354805ce05662be58927ae6119ce54c4d15952
# The test sandbox cannot reach https package mirrors through its proxy; apk verifies package signatures either way.
ARG APK_REPO_SCHEME=https
RUN set -eu \
 && if [ "$APK_REPO_SCHEME" = http ]; then sed -i 's#^https://#http://#' /etc/apk/repositories; fi \
 && apk add --no-cache build-base \
 && wget -q -O /tmp/pgvector.tar.gz "https://github.com/pgvector/pgvector/archive/refs/tags/${PGVECTOR_TAG}.tar.gz" \
 && echo "${PGVECTOR_SRC_SHA256}  /tmp/pgvector.tar.gz" | sha256sum -c - \
 && mkdir /src && tar -xzf /tmp/pgvector.tar.gz -C /src --strip-components=1 && cd /src \
 && make OPTFLAGS="" with_llvm=no \
 && make OPTFLAGS="" with_llvm=no install DESTDIR=/out \
 && test -f "/out$(pg_config --pkglibdir)/vector.so" \
 && test -f "/out$(pg_config --sharedir)/extension/vector.control"

FROM postgres:17-alpine3.25@sha256:84962f84a57fd2e6333de040999ad81cb6497e10bbf428579955fec06c5db325
ARG APK_REPO_SCHEME=https
# busybox 1.38.0-r9 in the base (CVE-2026-38753 and later busybox CVEs) -> >=1.38.0-r13 from v3.25/main, asserted.
RUN if [ "$APK_REPO_SCHEME" = http ]; then sed -i 's#^https://#http://#' /etc/apk/repositories; fi \
 && apk add --no-cache 'busybox>=1.38.0-r13' 'busybox-binsh>=1.38.0-r13' 'ssl_client>=1.38.0-r13' \
 && for p in busybox busybox-binsh ssl_client; do apk info -e "$p>=1.38.0-r13" > /dev/null || exit 1; done \
 && if [ "$APK_REPO_SCHEME" = http ]; then sed -i 's#^http://#https://#' /etc/apk/repositories; fi
COPY --from=gosu /out/gosu /usr/local/bin/gosu
COPY --from=pgvector /out/usr/local/ /usr/local/
RUN set -eu \
 && gosu --version | grep -F "1.20 (go1.27.5 on linux/" \
 && d=$(mktemp -d) && chown postgres:postgres "$d" \
 && gosu postgres initdb -D "$d/db" -A trust -U postgres > /dev/null \
 && gosu postgres pg_ctl -D "$d/db" -o "-c listen_addresses='' -k $d" -w -l "$d/log" start > /dev/null \
 && gosu postgres psql -X -q -h "$d" -U postgres -v ON_ERROR_STOP=1 -c "CREATE EXTENSION vector;" \
 && test "$(gosu postgres psql -X -At -h "$d" -U postgres -c "SELECT '[1,2,3]'::vector <-> '[1,2,5]'::vector")" = 2 \
 && gosu postgres psql -X -At -h "$d" -U postgres -c "SELECT extversion FROM pg_extension WHERE extname='vector'" | grep -Fx "1.0.0" \
 && gosu postgres pg_ctl -D "$d/db" -m fast -w stop > /dev/null \
 && rm -rf "$d" \
 && postgres --version
