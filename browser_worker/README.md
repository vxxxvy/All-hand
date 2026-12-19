# AGOS Browser Worker

A real headless Chromium (Playwright 1.66.0, Chromium 160) behind one signed endpoint. The image ships Chromium
only (`chromium-1259` from the digest-pinned Playwright image, on digest-pinned `ubuntu:noble`): no WebKit, Firefox,
FFmpeg or headless shell, so `BROWSER_CHANNEL` must stay `chromium` and video recording is not available. It runs as its own container next to the
app. The app (`app/research/browser.py`, `app/tools.py::fetch_raw`) calls it only when the plain HTTP reader could not
read a page (JavaScript shell, 202/403/429/503, timeout, network error).

- `POST /render` needs an HMAC-SHA256 signature (`x-agos-ts`, `x-agos-signature`, ±120 s) made with `BROWSER_WORKER_SECRET`.
- Actions are read-only: `render`, `screenshot_text`. It does not fill forms or click.
- Every request, sub-request and redirect target must be a public address. Internal, LAN, metadata and loopback
  targets are refused (`safety.py`).
- It uses a fresh incognito context per request: no cookies are kept, service workers are blocked, downloads are off.
- A CAPTCHA, login or MFA page comes back as `needs_human` and is never solved.
- `GET /health` reports the Chromium version and counters.

Environment variables: `BROWSER_WORKER_SECRET` (required), `BROWSER_MAX_CONCURRENCY` (default 2),
`BROWSER_NAV_TIMEOUT_MS`, `BROWSER_LOCALE` (default ar-SA).
Do not publish its port. The app reaches it at `http://browser:8000` on the private compose network.
