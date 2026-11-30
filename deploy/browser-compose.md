# Deploying the browser worker next to the app (Docker Compose)

```yaml
  browser:
    build: ./app-src/browser_worker
    image: agos-browser:latest
    restart: unless-stopped
    env_file: ./browser.env          # BROWSER_WORKER_SECRET=<64 hex>, mode 600, never in git
    shm_size: 1g
    mem_limit: 2g
    cpus: 2
    networks: [agos_browser_net]     # its own network: it cannot resolve db/rest/gateway
  app:
    networks: [agos_net, agos_browser_net]
    # .env: BROWSER_WORKER_URL=http://browser:8000 and the same BROWSER_WORKER_SECRET
networks:
  agos_browser_net:
    name: agos_browser_net
```

No `ports:` for `browser`: only the app can reach it. Check it with
`docker compose exec app python -c "from app.research import browser; print(browser.status())"`.

## Authorized browser sessions

No new env vars are required. Optional worker limits: `BROWSER_MAX_LOGINS` (default 2),
`BROWSER_LOGIN_IDLE_S` (600), `BROWSER_LOGIN_MAX_S` (1800). Encrypted sessions live next to the
vault (`/data/vault/browser_sessions/`, override `AGOS_BROWSER_SESSIONS_DIR`) on the existing volume.

Never set `BROWSER_TEST_ALLOW_HOSTS` in production (test-only, `*.test` names). Verify with
`docker compose exec browser curl -s localhost:8000/health` → `"test_allow_hosts": []`.
See `docs/research/BROWSER_SESSIONS.md`.
