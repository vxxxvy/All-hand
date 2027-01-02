# ---- gawk 5.4.2 from the GNU release (docs/security/SANDBOX_GAWK.md) --------------------------------------------
# Debian trixie ships gawk 5.2.1 (CVE-2026-40468/-40469, Critical, wont-fix in Debian). The sandbox keeps gawk (no
# switch to mawk) and builds the fixed upstream release instead: the tarball is checked against the SHA-256 of the
# release signed by Arnold Robbins (D1967C63788713177D861ED7DF597815937EC0D2), gawk's own test suite must report
# ALL TESTS PASSED, and the installed binary must reproduce gawk_compat/expected.json in the final image. Same base
# digest and same Debian snapshot as the final stage, so the libraries it links are the ones shipped.
FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76 AS gawk
ARG GAWK_VERSION=5.4.2
ARG GAWK_SHA256=b95e4909533b5f988c6b5e5539b3b3ddf76e7d7df02ca2e5b5b7d6f62db78e6a
# One local patch, pinned by SHA-256 (docs/security/SANDBOX_GAWK.md, "PMA fails closed"): when ASLR cannot be
# disabled, gawk refuses GAWK_PERSIST_FILE with a clear error instead of exec'ing anyway and crashing later.
ARG GAWK_PMA_PATCH_SHA256=e131305015d2d4c9624ecdc45b2200d20d0a3ac427c76e43039e0e6867194cae
# A second local patch, test suite only (docs/security/SANDBOX_GAWK.md, "strftime test race", R17-2): the strftime
# test's race guard also compares date's own line. The original test stays in /build for the negative control below.
ARG GAWK_STRFTIME_PATCH_SHA256=13686a1a097e6ee1f20770e6758a6edb6d90e4d593305074add3966bdd4274e0
COPY --chmod=0755 deb_pin.sh /usr/local/sbin/deb_pin
RUN deb_pin sources trixie 20261215T210359Z \
    && apt-get update \
    && apt-get install -y --no-install-recommends gcc libc6-dev make xz-utils libgmp-dev libmpfr-dev \
        libreadline-dev locales patch \
    && deb_pin require libgmp-dev=2:6.3.0+dfsg-3 libmpfr-dev=4.2.2-1 libreadline-dev=8.2-6 patch=2.8-2+deb13u1 \
    && rm -rf /var/lib/apt/lists/* \
    && localedef -i en_US -f UTF-8 en_US.UTF-8 && localedef -i el_GR -f UTF-8 el_GR.UTF-8 \
    && localedef -i el_GR -f ISO-8859-7 el_GR.iso88597 && localedef -i fr_FR -f UTF-8 fr_FR.UTF-8 \
    && localedef -i ja_JP -f UTF-8 ja_JP.UTF-8 && localedef -i ru_RU -f UTF-8 ru_RU.UTF-8
WORKDIR /build
# Two fixed sources of the same release (directive 10, E3, F-12: the build once failed on ftp.gnu.org alone), then
# GNU's mirror redirector. Only bytes whose SHA-256 is GAWK_SHA256 are kept (fetch_pinned.py): a mirror changes
# whether the build can fetch, never what it builds.
COPY --chmod=0755 fetch_pinned.py /usr/local/sbin/fetch_pinned
RUN fetch_pinned "$GAWK_SHA256" gawk.tar.xz \
        "https://ftp.gnu.org/gnu/gawk/gawk-${GAWK_VERSION}.tar.xz" \
        "https://mirrors.ocf.berkeley.edu/gnu/gawk/gawk-${GAWK_VERSION}.tar.xz" \
        "https://ftpmirror.gnu.org/gawk/gawk-${GAWK_VERSION}.tar.xz" \
    && tar -xJf gawk.tar.xz && rm gawk.tar.xz
WORKDIR /build/gawk-${GAWK_VERSION}
COPY gawk_patches/0001-pma-fail-closed.patch /build/
RUN echo "${GAWK_PMA_PATCH_SHA256}  /build/0001-pma-fail-closed.patch" | sha256sum -c - \
    && patch -p1 --forward --no-backup-if-mismatch < /build/0001-pma-fail-closed.patch \
    && grep -q 'is not available here' posix/gawkmisc.c
COPY gawk_patches/0002-strftime-race-guard.patch gawk_compat/strftime_guard_check.sh /build/
RUN cp test/strftime.awk /build/strftime.orig.awk \
    && echo "${GAWK_STRFTIME_PATCH_SHA256}  /build/0002-strftime-race-guard.patch" | sha256sum -c - \
    && patch -p1 --forward --no-backup-if-mismatch < /build/0002-strftime-race-guard.patch \
    && grep -q 'before == after && sd == after' test/strftime.awk
# SOURCE_DATE_EPOCH: the mtime of the release's own configure script, so nothing depends on when the build ran
RUN export SOURCE_DATE_EPOCH="$(stat -c %Y configure)" \
    && { ./configure --prefix=/usr/local --with-mpfr --with-readline > /build/configure.log 2>&1 \
         || { tail -50 /build/configure.log; exit 1; }; } \
    && { make -j"$(nproc)" > /build/make.log 2>&1 || { tail -80 /build/make.log; exit 1; }; }
# gawk's suite runs unprivileged (as root gawk refuses persistent memory by design). The persistent-memory test
# "pma" cannot run here: gawk calls personality(ADDR_NO_RANDOMIZE), which Docker's default seccomp profile denies
# ("personality: Operation not permitted", then SIGSEGV). NEED_PMA= leaves it out of this run only; CI runs the same
# test on the shipped binary (gawk_compat/pma_check.sh, "agos-sandbox: gawk persistent memory" step). Every other
# test must pass. First the strftime guard: original test fails on the replayed race, patched passes, patched still
# fails when strftime is really wrong (gawk_compat/strftime_guard_check.sh). On a suite failure the names of the
# failing tests and every diff are printed, not only the log tail (R17-2).
RUN sh /build/strftime_guard_check.sh ./gawk /build/strftime.orig.awk test/strftime.awk
RUN chown -R nobody:nogroup . \
    && (setpriv --reuid=nobody --regid=nogroup --clear-groups make check NEED_PMA= > /build/check.log 2>&1 || true) \
    && grep -qx 'ALL TESTS PASSED' /build/check.log \
    || { tail -80 /build/check.log; \
         echo "gawk failing tests:" $(cd test && ls -d _* 2>/dev/null | sed 's/^_//'); \
         for f in test/_*; do [ -e "$f" ] || continue; b=test/$(basename "$f" | sed 's/^_//'); \
             echo "====== $f"; if [ -r "$b.ok" ]; then diff -u "$b.ok" "$f"; else cat "$f"; fi; done; \
         echo "gawk test suite failed" >&2; exit 1; }
# installed stripped, without the duplicate gawk-X.Y.Z hard link, man and info pages (Debian slim drops those too)
RUN make install-strip DESTDIR=/out > /build/install.log 2>&1 \
    && rm -f "/out/usr/local/bin/gawk-${GAWK_VERSION}" && rm -rf /out/usr/local/share/man /out/usr/local/share/info \
    && /out/usr/local/bin/gawk --version | head -1 \
    && sha256sum /out/usr/local/bin/gawk

# ---- agos-sandbox ---------------------------------------------------------------------------------------------
FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76
# Debian packages come from snapshot.debian.org at one fixed instant (deb_pin.sh sources), so a rebuild of this
# commit installs the same versions. That snapshot carries the trixie-security fixes the python:3.12-slim digest
# lacks (glibc CVE-2026-136270/-84243, OpenSSL 3.5.9 CVEs, shadow CVE-2026-150246). deb_pin.sh require fails the
# build unless every listed package is installed at exactly that version. The python:3.12-slim base target stays in
# the scan on its own (VULN_POLICY section 3). To move the snapshot: change the timestamp and the versions
# together (both stages).
COPY --chmod=0755 deb_pin.sh /usr/local/sbin/deb_pin
RUN deb_pin sources trixie 20261215T210359Z \
    && apt-get update && apt-get -y --no-install-recommends upgrade \
    && apt-get install -y --no-install-recommends bash coreutils findutils grep sed jq sqlite3 \
        libgmp10 libmpfr6 libreadline8t64 \
    && deb_pin require libc6=2.41-12+deb13u6 libc-bin=2.41-12+deb13u6 libssl3t64=3.5.10-1~deb13u1 \
        openssl=3.5.10-1~deb13u1 openssl-provider-legacy=3.5.10-1~deb13u1 \
        passwd=1:4.17.5-0+deb13u1 login.defs=1:4.17.5-0+deb13u1 \
        libgmp10=2:6.3.0+dfsg-3 libmpfr6=4.2.2-1 libreadline8t64=8.2-6 \
    && rm -rf /var/lib/apt/lists/*
# perl-base 5.40.1 carries CVE-2026-151128/151129 (Module::Load; Debian: unfixed in every release, no fix to pin).
# perl-base does not ship Module/Load.pm, nothing in this image runs perl, and no Debian package is installed after this
# point, so the Essential package is removed instead of excepted: the CVEs then have no component to match.
# The check fails the build if perl or perl-base's files survive.
RUN dpkg --purge --force-remove-essential --force-depends perl-base \
 && ! command -v perl \
 && ! dpkg-query -W -f '${db:Status-Abbrev}' perl-base 2>/dev/null | grep -q '^ii' \
 && ! ls /usr/lib/x86_64-linux-gnu/perl-base /usr/lib/aarch64-linux-gnu/perl-base >/dev/null 2>&1
# gawk, awk -> gawk, the extensions (/usr/local/lib/gawk), the awk library (/usr/local/share/awk), its helpers
# (/usr/local/libexec/awk) and its translations. The scanner sees it through the gate's gawk component (both CPEs).
COPY --from=gawk /out/usr/local/ /usr/local/
# /usr/bin/awk is gawk (Debian alternatives, gawk's own priority 10 over mawk's 5) and /usr/bin/gawk exists, so
# #!/usr/bin/awk and #!/usr/bin/gawk scripts keep running gawk. No Debian gawk package is installed.
RUN update-alternatives --install /usr/bin/awk awk /usr/local/bin/gawk 10 \
    && ln -s /usr/local/bin/gawk /usr/bin/gawk \
    && ! dpkg-query -W gawk > /dev/null 2>&1 \
    && [ "$(readlink -f /usr/bin/awk)" = /usr/local/bin/gawk ] \
    && [ "$(readlink -f "$(command -v awk)")" = /usr/local/bin/gawk ] \
    && gawk --version | head -1 \
        | grep -qx 'GNU Awk 5.4.2, API 4.1, PMA Avon 8-g1, (GNU MPFR 4.2.2, GNU MP 6.3.0)'
# the shipped binary, with the shipped libraries, against the recorded behaviour (60 cases; differences from 5.2.1
# are only the reviewed ones in gawk_compat/run.py). Bind mount: nothing of the corpus stays in the image.
RUN --mount=type=bind,source=gawk_compat,target=/tmp/gawk_compat \
    python3 /tmp/gawk_compat/run.py check /usr/local/bin/gawk 5.4.2 \
    && python3 /tmp/gawk_compat/run.py check /usr/local/bin/gawk 5.4.2-gnu \
    && python3 /tmp/gawk_compat/run.py check /usr/bin/awk 5.4.2
WORKDIR /srv
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY server.py jail.py mcp_stdio.py ./
# Runs as root only to switch each workspace to its own uid; compose drops every capability except SETUID/SETGID/
# CHOWN/KILL/DAC_OVERRIDE/FOWNER, sets no-new-privileges and network_mode: none.
ENV SANDBOX_WORK_ROOT=/work
RUN mkdir -p /work /run/agos-sandbox && chmod 711 /work
CMD ["sh", "-c", "rm -f /run/agos-sandbox/sandbox.sock; exec uvicorn server:app --uds /run/agos-sandbox/sandbox.sock --timeout-graceful-shutdown 10"]
