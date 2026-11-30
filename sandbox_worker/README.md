# AGOS Execution Sandbox

Runs Python and bash for agents, in a container with **no network** (`network_mode: none`) and **no app secrets**. The
app reaches it only through a Unix socket on a volume shared by the two containers. Every request is HMAC-signed with
`SANDBOX_SECRET` (±120 s).

- Each run has its own workspace `/work/run-<id>`, mode 0700, owned by its own uid (20000-29999), so one run cannot
  read another's files or signal its processes.
- Limits per command: CPU (= timeout, max 120 s), 1 GB address space, 100 MB files, 64 processes, and wall clock.
  Every process the job leaves behind is killed when it ends. Workspaces older than 48 h are removed.
- Per-request limits (sent by the app's exec guard, `app/exec_guard.py`; absent fields keep the values above):
  `mem_mb` (64-1024), `nproc` (8-64), `disk_mb` (workspace quota: a watchdog polls the workspace every 0.25 s and kills
  the job when it goes over, then the workspace is emptied; each file or directory counts at least 16 KB so empty-file
  floods are caught; files are also capped at min(100 MB, disk_mb)) and `min_free_mb` (refuse with `disk_low` when the
  work volume has less free space). `SANDBOX_WORKSPACE_MAX_MB` sets a default quota; 0 (default) = none.
- Jobs of one workspace run one at a time (the post-job cleanup kills every process of the workspace uid, which used to
  kill a parallel job of the same run).
- Installed: Python 3.12 with numpy, pandas, matplotlib, openpyxl and python-docx; bash, coreutils, jq and sqlite3.
  Nothing can be installed at run time because there is no network.
- The server's environment (which holds the secret) is not readable by jobs. The root filesystem is read-only.

## Verified on the production server (2026-11-30)

| Attempt | Result |
|---|---|
| `socket.create_connection(("1.1.1.1", 80))` | `Network is unreachable` |
| DNS `github.com` | no answer |
| run B reads run A's file | `Permission denied` |
| `cat /proc/1/environ` (server secret) | `Permission denied` |
| `kill -9 1` | `Operation not permitted` |
| fork bomb | stopped after 63 processes; the next command works |
| 3 GB allocation | `MemoryError` |
| `while True: pass` (timeout 8) | killed at 8 s, `timed_out=true` |
| write to `/srv`, `/etc` | `Read-only file system` |
| `read_file("../run-b/...")`, `read_file("/etc/passwd")` | `not_found` |

## Compose

```yaml
  sandbox:
    build: ./app-src/sandbox_worker
    image: agos-sandbox:latest
    restart: unless-stopped
    init: true                      # reaps orphans, or zombies would count against the process limit
    network_mode: none
    read_only: true
    tmpfs: [/tmp]
    cap_drop: [ALL]
    cap_add: [SETUID, SETGID, CHOWN, KILL, DAC_OVERRIDE, FOWNER]
    security_opt: ["no-new-privileges:true"]
    pids_limit: 256
    mem_limit: 1536m
    cpus: 1
    env_file: ./sandbox.env         # SANDBOX_SECRET=<64 hex>, mode 600
    volumes:
      - sandbox_sock:/run/agos-sandbox
      - sandbox_work:/work
  app:
    volumes: [sandbox_sock:/run/agos-sandbox]
    # .env: SANDBOX_SOCKET=/run/agos-sandbox/sandbox.sock and the same SANDBOX_SECRET
volumes:
  sandbox_sock:
  sandbox_work:
```

The app never gets the Docker socket: that would give control of every service on the server.
