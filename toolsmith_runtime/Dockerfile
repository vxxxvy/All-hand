# agos-toolsmith: the one-shot isolation image of generated tools (app/toolsmith.py, docker isolation).
#
# Why: app/toolsmith.py DEFAULT_IMAGE runs python:3.12-slim as is, so its Debian packages (31 blocking findings on
# run 49734423088) are in a runtime path. This image is the same interpreter on the same base digest, with the Debian
# packages taken from snapshot.debian.org at the same instant as all-hand and agos-sandbox (deb_pin.sh), and nothing
# a generated tool does not need (pip is removed: tools are pure stdlib, run as `python -I -`).
#
# NOT the production default yet: switching DEFAULT_IMAGE needs this image published by digest and the owner's
# approval (docs/security/TOOLSMITH_RUNTIME.md). Built from the repository root (context "."), scanned as a built
# image (security/scan-targets.json), and tested by tests/test_toolsmith_runtime.py with the toolsmith's own flags.
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
COPY --chmod=0755 sandbox_worker/deb_pin.sh /usr/local/sbin/deb_pin
RUN deb_pin sources trixie 20261215T210359Z \
    && apt-get update && apt-get -y --no-install-recommends upgrade \
    && deb_pin require libc6=2.41-12+deb13u6 libc-bin=2.41-12+deb13u6 libssl3t64=3.5.10-1~deb13u1 \
        openssl=3.5.10-1~deb13u1 openssl-provider-legacy=3.5.10-1~deb13u1 \
        passwd=1:4.17.5-0+deb13u1 login.defs=1:4.17.5-0+deb13u1 \
    && rm -rf /var/lib/apt/lists/* /usr/local/sbin/deb_pin
# perl-base 5.40.1 carries CVE-2026-151128/151129 (Module::Load; Debian: unfixed in every release, no fix to pin).
# perl-base does not ship Module/Load.pm, nothing in this image runs perl, and no Debian package is installed after this
# point, so the Essential package is removed instead of excepted: the CVEs then have no component to match.
# The check fails the build if perl or perl-base's files survive.
RUN dpkg --purge --force-remove-essential --force-depends perl-base \
 && ! command -v perl \
 && ! dpkg-query -W -f '${db:Status-Abbrev}' perl-base 2>/dev/null | grep -q '^ii' \
 && ! ls /usr/lib/x86_64-linux-gnu/perl-base /usr/lib/aarch64-linux-gnu/perl-base >/dev/null 2>&1
# pip is not used at run time (no package is ever installed into a tool's container); removing it removes its
# findings from the runtime image. The build fails if it is still importable.
RUN python -m pip uninstall -y -q pip \
    && ! python -I -c "import pip" 2>/dev/null \
    && python -I -c "import sys; assert sys.version_info[:2] == (3, 12), sys.version"
# defence in depth: the toolsmith passes --user 65534:65534 anyway
USER 65534:65534
WORKDIR /tmp
LABEL org.opencontainers.image.source="https://github.com/vxxxvy/All-hand" \
      org.opencontainers.image.description="AGOS toolsmith isolation runtime (snapshot-pinned Debian, Python 3.12)"
CMD ["python", "-I", "-"]
