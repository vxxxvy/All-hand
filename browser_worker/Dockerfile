# AGOS Browser Worker: Chromium only + Playwright, read-only rendering behind a signed contract.
#
# Chromium-only on purpose: the worker launches channel "chromium" (worker.py) and records no video, so it needs no
# WebKit, Firefox, FFmpeg or headless shell. Those are not shipped at all (not deleted on top of a layer that still
# carries them): the Chromium build is copied from the Playwright image pinned by digest, onto a digest-pinned Ubuntu.
FROM mcr.microsoft.com/playwright/python:v1.66.0-noble@sha256:3bf4f79ee1a783259b966e0b6f5ec2275c50090afdcb08b12bb4cc03d53396d0 AS playwright

FROM ubuntu:noble@sha256:168a88cc61bdd95c8f871e3903d4e0a525e340c2b28a70dadd6d1503ecc7c391
ENV DEBIAN_FRONTEND=noninteractive \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1
# Security updates of the base first (glibc CVE-2026-136270 is fixed in the archive, not yet in the image).
# libatomic1: needed by the Node.js driver bundled in the playwright wheel.
RUN apt-get update \
 && apt-get upgrade -y \
 && apt-get install -y --no-install-recommends python3 python3-venv ca-certificates libatomic1 \
 && python3 -m venv /opt/venv \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /srv
COPY requirements.txt ./
# Chromium's system libraries and fonts only (Playwright's own list for "chromium"), no browser download.
RUN pip install --no-cache-dir -r requirements.txt \
 && playwright install-deps chromium \
 && rm -rf /var/lib/apt/lists/*
COPY --from=playwright /ms-playwright/chromium-1259 /ms-playwright/chromium-1259
# Fail the build if anything but that one Chromium build ends up under the browsers path.
RUN test "$(ls -A /ms-playwright)" = "chromium-1259" \
 && useradd --create-home --uid 1001 --user-group pwuser
COPY worker.py safety.py domains.py sessions.py ./
USER pwuser
EXPOSE 8000
CMD ["uvicorn", "worker:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
