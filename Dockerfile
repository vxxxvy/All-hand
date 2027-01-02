FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76
# Debian packages come from snapshot.debian.org at one fixed instant (deb_pin.sh sources), so a rebuild of this
# commit installs the same versions. deb_pin.sh require fails the build unless every listed package is installed at
# exactly that version (glibc CVE-2026-136270/-84243, OpenSSL 3.5.9 CVEs, shadow CVE-2026-150246 are fixed at these
# versions). AUDIT_24 G-H3: there is no APT upgrade step. At this base digest and this snapshot it upgraded none of
# the 87 installed packages (computed against the snapshot's Packages indexes: docs/ops/IMAGE_BY_DIGEST.md,
# All-hand-evidence#4), so it was only a way for an unlisted version to change; the one package added is installed
# at an explicit version. The python:3.12-slim base target stays in the scan on its own (VULN_POLICY section 3).
# To move the snapshot: change the timestamp and the versions together.
COPY --chmod=0755 sandbox_worker/deb_pin.sh /usr/local/sbin/deb_pin
# fonts-hosny-amiri: an Arabic font for PDF reports (app/formats.py); Amiri is SIL OFL
RUN deb_pin sources trixie 20261215T210359Z \
    && apt-get update \
    && apt-get install -y --no-install-recommends fonts-hosny-amiri=1.001-1 \
    && deb_pin require fonts-hosny-amiri=1.001-1 libc6=2.41-12+deb13u6 libc-bin=2.41-12+deb13u6 libssl3t64=3.5.10-1~deb13u1 \
        openssl=3.5.10-1~deb13u1 openssl-provider-legacy=3.5.10-1~deb13u1 \
        passwd=1:4.17.5-0+deb13u1 login.defs=1:4.17.5-0+deb13u1 \
    && rm -rf /var/lib/apt/lists/*
# perl-base 5.40.1 carries CVE-2026-151128/151129 (Module::Load; Debian: unfixed in every release, no fix to pin).
# perl-base does not ship Module/Load.pm, nothing in this image runs perl, and no Debian package is installed after this
# point, so the Essential package is removed instead of excepted: the CVEs then have no component to match.
# The check fails the build if perl or perl-base's files survive.
RUN dpkg --purge --force-remove-essential --force-depends perl-base \
 && ! command -v perl \
 && ! dpkg-query -W -f '${db:Status-Abbrev}' perl-base 2>/dev/null | grep -q '^ii' \
 && ! ls /usr/lib/x86_64-linux-gnu/perl-base /usr/lib/aarch64-linux-gnu/perl-base >/dev/null 2>&1
WORKDIR /app
# report 7, M-9: every package, the transitive ones included, is installed at one version and one set of sha256
# hashes (requirements.lock, `uv pip compile requirements.txt --generate-hashes --universal --python-version 3.12`),
# so two builds of the same commit install the same files. tests/test_requirements_lock.py keeps the two files in step.
COPY requirements.txt requirements.lock ./
RUN pip install --no-cache-dir --require-hashes --no-deps -r requirements.lock && pip check
# The embedding model of the vector memory (app/memory_hybrid.py), downloaded once at build time and read-only at
# run time: no network is needed (HF_HUB_OFFLINE) and the build fails if the model cannot be loaded.
ENV AGOS_EMBED_CACHE=/opt/models
# load the baked model in the background at startup (app/main.py _warm_embedder), never on the event loop
ENV AGOS_EMBED_WARM=1
RUN mkdir -p /opt/models && python -c "from fastembed import TextEmbedding as T; m = T('sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2', cache_dir='/opt/models'); v = list(m.embed(['اختبار']))[0]; assert len(v) == 384" && chmod -R a+rX /opt/models
ENV HF_HUB_OFFLINE=1
COPY app ./app
COPY web ./web
RUN useradd --system --uid 10001 --home-dir /nonexistent --shell /usr/sbin/nologin agent
USER agent
# The deployed version, verifiable by content at /api/admin/health (owner only): pass the commit when building,
# e.g. docker compose build --build-arg AGOS_BUILD_COMMIT=$(git rev-parse HEAD) --build-arg AGOS_BUILD_TIME=$(date -u +%FT%TZ)
ARG AGOS_BUILD_COMMIT=unknown
ARG AGOS_BUILD_TIME=unknown
ENV AGOS_BUILD_COMMIT=${AGOS_BUILD_COMMIT} AGOS_BUILD_TIME=${AGOS_BUILD_TIME}
ENV PORT=8000
EXPOSE 8000
# exec: uvicorn must be PID 1 so it receives SIGTERM on deploy and can record interrupted runs.
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT} --timeout-graceful-shutdown 20"]
