FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
# Debian packages come from snapshot.debian.org at one fixed instant (deb_pin.sh sources), so a rebuild of this
# commit installs the same versions. That snapshot carries the trixie-security fixes the python:3.12-slim digest
# lacks (glibc CVE-2026-136270/-84243, OpenSSL 3.5.9 CVEs). deb_pin.sh require fails the build unless every listed
# package is installed at exactly that version. The python:3.12-slim base target stays in the scan on its own
# (VULN_POLICY section 3). To move the snapshot: change the timestamp and the versions together.
COPY --chmod=0755 deb_pin.sh /usr/local/sbin/deb_pin
RUN deb_pin sources trixie 20261215T000000Z \
    && apt-get update && apt-get -y --no-install-recommends upgrade \
    && apt-get install -y --no-install-recommends bash coreutils findutils grep sed gawk jq sqlite3 \
    && deb_pin require libc6=2.41-12+deb13u6 libc-bin=2.41-12+deb13u6 libssl3t64=3.5.10-1~deb13u1 \
        openssl=3.5.10-1~deb13u1 openssl-provider-legacy=3.5.10-1~deb13u1 \
    && rm -rf /var/lib/apt/lists/*
# perl-base 5.40.1 carries CVE-2026-151128/151129 (Module::Load; Debian: unfixed in every release, no fix to pin).
# perl-base does not ship Module/Load.pm, nothing in this image runs perl, and no Debian package is installed after this
# point, so the Essential package is removed instead of excepted: the CVEs then have no component to match.
# The check fails the build if perl or perl-base's files survive.
RUN dpkg --purge --force-remove-essential --force-depends perl-base \
 && ! command -v perl \
 && ! dpkg-query -W -f '${db:Status-Abbrev}' perl-base 2>/dev/null | grep -q '^ii' \
 && ! ls /usr/lib/x86_64-linux-gnu/perl-base /usr/lib/aarch64-linux-gnu/perl-base >/dev/null 2>&1
WORKDIR /srv
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY server.py jail.py mcp_stdio.py ./
# Runs as root only to switch each workspace to its own uid; compose drops every capability except SETUID/SETGID/
# CHOWN/KILL/DAC_OVERRIDE/FOWNER, sets no-new-privileges and network_mode: none.
ENV SANDBOX_WORK_ROOT=/work
RUN mkdir -p /work /run/agos-sandbox && chmod 711 /work
CMD ["sh", "-c", "rm -f /run/agos-sandbox/sandbox.sock; exec uvicorn server:app --uds /run/agos-sandbox/sandbox.sock --timeout-graceful-shutdown 10"]
