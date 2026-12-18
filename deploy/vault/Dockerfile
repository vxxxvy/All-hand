# agos-vault-v2: HashiCorp Vault 2.2.2 (Community Edition) built here from the official source tag, with ONLY these Go
# modules bumped to their fixed releases: apache/thrift 0.24.0 -> 0.25.0, consul-template -> 0.43.0, golang.org/x/net
# 0.62.0 -> 0.64.0 (GO-2026-7051/7052) and the golang.org/x modules x/net 0.64.0 requires (`go get`). Evidence, the
# capability differences from the official image and the licence note: docs/security/VAULT_V2.md.
#
# Every input is pinned:
#   - base images by digest (both are scan targets in security/scan-targets.json);
#   - the source archive by sha256, and the archive's embedded commit id must be the v2.2.2 tag's commit;
#   - go.mod/go.sum before and after the dependency patch by sha256, the patch itself by sha256;
#   - every module by go.sum (GOFLAGS=-mod=readonly: nothing may be added), checked against sum.golang.org (GOSUMDB on),
#     fetched only from proxy.golang.org (GOPROXY, no direct fallback), the local toolchain only (GOTOOLCHAIN=local).
# Reproducibility: CGO_ENABLED=0, -trimpath, -buildvcs=false, -buildid=, fixed version ldflags (the official binary's
# own values). The binary is built twice, the second time from a copy of the source at another path with an empty build
# cache; the build fails unless both sha256 are equal.
FROM golang:1.27.5-alpine3.25@sha256:8a75a689dd0c842764e6df05ff6d8a06fd2c2824f3668352f747bef28e6b39fa AS build
ARG VAULT_TAG=v2.2.2
ARG VAULT_COMMIT=c56e7e670bd8c79104c27b6c10138226538a6db2
ARG VAULT_SRC_SHA256=ba50caa0697675ae2e68eb62eef162c782a72e8de6c756ac339d3def1579eee1
ARG GOMOD_SHA256_BEFORE=5e8d11edaba5dcc1853e12c2ef046cc0613dfd764df108fa9814a62aaad9b262
ARG GOSUM_SHA256_BEFORE=02f97d2186dcf0b7033ede28996e7e3a611f19c60fc4797733c6c7e495c99276
ARG PATCH_SHA256=bc4c144d1fb22b62ae67b09bbd3249a128e084d26d01716c6f9d6a7a23a6e33d
ARG GOMOD_SHA256_AFTER=1459c25d371c789ddeb629de3c4aefe1d89a51c89f1f15dce1e8e2bd17a9220d
ARG GOSUM_SHA256_AFTER=4ba9ad00cad3726cc402621ac28ec372e01fcfc2f7f83faf4fb66166f8c08c07
ENV CGO_ENABLED=0 GOOS=linux GOARCH=amd64 GOAMD64=v1 GOTOOLCHAIN=local GOFLAGS=-mod=readonly \
    GOPROXY=https://proxy.golang.org GOSUMDB=sum.golang.org GONOSUMDB= GONOSUMCHECK= GOPRIVATE= GOINSECURE= GONOPROXY=
# git is used only to apply the zero-context dependency patch (git apply --unidiff-zero) in this throwaway stage.
RUN apk add --no-cache git
COPY vault-2.2.2-deps.patch /in/deps.patch
WORKDIR /src
RUN set -eu \
 && wget -q -O /in/vault-src.tar.gz "https://github.com/hashicorp/vault/archive/refs/tags/${VAULT_TAG}.tar.gz" \
 && echo "${VAULT_SRC_SHA256}  /in/vault-src.tar.gz" | sha256sum -c - \
 && gzip -dc /in/vault-src.tar.gz | head -c 1024 | grep -q "comment=${VAULT_COMMIT}" \
 && tar -xzf /in/vault-src.tar.gz -C /src --strip-components=1 \
 && echo "${GOMOD_SHA256_BEFORE}  go.mod" | sha256sum -c - \
 && echo "${GOSUM_SHA256_BEFORE}  go.sum" | sha256sum -c - \
 && echo "${PATCH_SHA256}  /in/deps.patch" | sha256sum -c - \
 && git apply --unidiff-zero /in/deps.patch \
 && echo "${GOMOD_SHA256_AFTER}  go.mod" | sha256sum -c - \
 && echo "${GOSUM_SHA256_AFTER}  go.sum" | sha256sum -c - \
 && go version | grep -F "go1.27.5 linux/amd64"
# All modules, verified against go.sum and the checksum database; afterwards the build needs no network.
RUN go mod download && go mod verify \
 && echo "${GOMOD_SHA256_AFTER}  go.mod" | sha256sum -c - && echo "${GOSUM_SHA256_AFTER}  go.sum" | sha256sum -c -
# Same ldflags as the official 2.2.2 binary (its `go version -m`), with -buildid= added. No `ui` tag: see VAULT_V2.md.
RUN set -eu \
 && LDF="-buildid= -X github.com/hashicorp/vault/version.GitCommit=${VAULT_COMMIT} -X github.com/hashicorp/vault/version.BuildDate=2026-11-11T13:53:02Z -X github.com/hashicorp/vault/version.Version=2.2.2 -X github.com/hashicorp/vault/version.VersionMetadata=" \
 && export GOPROXY=off \
 && go build -trimpath -buildvcs=false -ldflags "$LDF" -o /out/vault-1 . \
 && cp -a /src /rebuild-at-another-path && go clean -cache \
 && (cd /rebuild-at-another-path && go build -trimpath -buildvcs=false -ldflags "$LDF" -o /out/vault-2 .) \
 && a=$(sha256sum /out/vault-1 | cut -d' ' -f1) && b=$(sha256sum /out/vault-2 | cut -d' ' -f1) \
 && echo "reproducible-build: build1 sha256=$a build2 sha256=$b" \
 && test "$a" = "$b" \
 && go version -m /out/vault-1 | grep -E "^\s+(build|dep\s+(github.com/(apache/thrift|hashicorp/consul-template)|golang.org/x/net))\s" \
 && go version -m /out/vault-1 | grep -qE "dep\s+github.com/apache/thrift\s+v0.25.0\s" \
 && go version -m /out/vault-1 | grep -qE "dep\s+github.com/hashicorp/consul-template\s+v0.43.0\s" \
 && go version -m /out/vault-1 | grep -qE "dep\s+golang.org/x/net\s+v0.64.0\s" \
 && echo "${GOMOD_SHA256_AFTER}  go.mod" | sha256sum -c - && echo "${GOSUM_SHA256_AFTER}  go.sum" | sha256sum -c - \
 && mv /out/vault-1 /out/vault && rm -f /out/vault-2 && rm -rf /rebuild-at-another-path && go clean -cache \
 && /out/vault version | grep -F "Vault v2.2.2 (${VAULT_COMMIT})"

# Runtime: alpine:3.25 as pulled (no package added: Vault is a static binary; the base already has the CA bundle),
# one non-root user, the binary and its licence. No setuid helper, no shell entrypoint script.
FROM alpine:3.25@sha256:deacde40308b959536d03736c06b3d40e090189155a25fe244ec5c606cf9dc2e
# Alpine 3.25's base digest still ships busybox 1.38.0-r9 (CVE-2026-38753 and later busybox CVEs, fixed by
# 1.38.0-r13 in v3.25/main). A versioned apk add upgrades in place and fails the build if the fix is unavailable.
RUN apk add --no-cache 'busybox>=1.38.0-r13' 'busybox-binsh>=1.38.0-r13' 'ssl_client>=1.38.0-r13' \
 && apk version -t "$(apk info -v busybox 2>/dev/null | sed -n 's/^busybox-//p' | head -n1)" 1.38.0-r13 | grep -qE '^[>=]$'
RUN addgroup -S -g 10001 vault && adduser -S -D -H -u 10001 -G vault -h /vault -s /sbin/nologin vault \
 && mkdir -p /vault/config /vault/data /vault/logs && chown -R vault:vault /vault
COPY --from=build /out/vault /bin/vault
COPY --from=build /src/LICENSE /usr/share/doc/vault/LICENSE
LABEL org.opencontainers.image.title="agos-vault-v2" \
      org.opencontainers.image.version="2.2.2" \
      org.opencontainers.image.revision="c56e7e670bd8c79104c27b6c10138226538a6db2" \
      org.opencontainers.image.source="https://github.com/hashicorp/vault/tree/v2.2.2" \
      org.opencontainers.image.licenses="BUSL-1.1"
USER 10001:10001
EXPOSE 8200
ENTRYPOINT ["/bin/vault"]
CMD ["version"]
