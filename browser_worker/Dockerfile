# AGOS Browser Worker: Chromium + Playwright, read-only rendering behind a signed contract.
FROM mcr.microsoft.com/playwright/python:v1.49.1-noble
WORKDIR /srv
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY worker.py safety.py domains.py sessions.py ./
# pwuser ships with the Playwright image (non-root)
USER pwuser
ENV PYTHONUNBUFFERED=1
EXPOSE 8000
CMD ["uvicorn", "worker:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
