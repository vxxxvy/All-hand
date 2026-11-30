FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends bash coreutils findutils grep sed gawk jq sqlite3 \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /srv
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY server.py jail.py mcp_stdio.py ./
# Runs as root only to switch each workspace to its own uid; compose drops every capability except SETUID/SETGID/
# CHOWN/KILL/DAC_OVERRIDE/FOWNER, sets no-new-privileges and network_mode: none.
ENV SANDBOX_WORK_ROOT=/work
RUN mkdir -p /work /run/agos-sandbox && chmod 711 /work
CMD ["sh", "-c", "rm -f /run/agos-sandbox/sandbox.sock; exec uvicorn server:app --uds /run/agos-sandbox/sandbox.sock --timeout-graceful-shutdown 10"]
