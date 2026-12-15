# AGOS Browser Worker: Chromium + Playwright, read-only rendering behind a signed contract.
FROM mcr.microsoft.com/playwright/python:v1.66.0-noble@sha256:3bf4f79ee1a783259b966e0b6f5ec2275c50090afdcb08b12bb4cc03d53396d0
WORKDIR /srv
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY worker.py safety.py domains.py sessions.py ./
# pwuser ships with the Playwright image (non-root)
USER pwuser
ENV PYTHONUNBUFFERED=1
EXPOSE 8000
CMD ["uvicorn", "worker:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
