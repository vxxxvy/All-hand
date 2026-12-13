FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
WORKDIR /app
# An Arabic font for PDF reports (app/formats.py); Amiri is SIL OFL
RUN apt-get update && apt-get install -y --no-install-recommends fonts-hosny-amiri && rm -rf /var/lib/apt/lists/*
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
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
