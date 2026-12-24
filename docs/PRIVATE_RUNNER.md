# The private runner

[`vxxxvy/All-hand-private`](https://github.com/vxxxvy/All-hand-private) (directory `runner/`) is an isolated
execution service for agos. It runs code that must never run inside the agos app process: one-file local tools
(when there is no sandbox), the tools of imported open-source projects (`oss:*`, always) and the pip tools
(`pip:*`, always: packages with the `agos.tools` entry point group, installed in the runner image).

## Architecture

```
 agos app ── HMAC-signed POST /v1/jobs ──► runner (agos-runner)
   │      ◄── signed response (nonce) ────   │  python3 -I in a fresh temp dir, rlimits, process group killed on timeout
   │                                          │  /oss mounted read-only (same files agos discovered)
   │                                          │  /runner/pip in the read-only image (hash-pinned pip tools)
   └── network agos_runner_net (internal: true) — the runner has no route out
```

- Client: `app/private_runner.py`. `run_python(program)`, `run_oss(project, entry, args, tree_sha)`,
  `list_pip()`, `run_pip(dist, entry, args, record_sha)`, `ping()`, `status()`.
- Server: `runner/runner.py`, standard library only (`ThreadingHTTPServer`). Job kinds are `ping`, `python`,
  `oss_tool`, `pip_list` and `pip_tool`. There is no shell job.
- pip tools: `runner/pip_tools/` in the private repo. `requirements.txt` pins the third-party libraries by sha256
  (`--require-hashes --no-deps --no-compile`), and the plugin packages (`agos-tool-markdown`, `agos-tool-dates`) are
  built from source with `flit_core` (also hash-pinned) in a build stage. Only a job's child process imports them;
  neither the runner process nor agos does.
- Contract: `runner/contract.json` and `runner/CONTRACT.md`. The runner reports the contract's sha256 in every
  signed reply, and agos can pin it with `AGOS_RUNNER_CONTRACT`.

## Security contract (summary)

| Area | Rule |
|---|---|
| Authentication | `HMAC-SHA256(key, "agos-runner-v1\n<ts>\n<nonce>\n<sha256(body)>")`, 60 s skew, single-use nonce. The reply is signed over `"agos-runner-v1-response\n<nonce>\n<sha256(body)>"` and agos refuses an unsigned or forged reply. |
| Allowed work | `python` programs; `oss_tool` only for entries declared in `agos_tools.json`, and only if the tree still hashes to the `tree_sha` agos pinned at discovery; `pip_list`; `pip_tool` only for an `agos.tools` entry point, only if the distribution's RECORD still hashes to the `record_sha` agos pinned and every file matches RECORD |
| Limits | 60 s wall, 30 s CPU, 512 MiB memory, 16 MiB files, 64 fds, 64 KiB stdout, 2 concurrent jobs; container pids/memory/CPU caps |
| Network | none: an internal Docker network only. The runner probes egress at start and refuses to serve if it can reach out. |
| Secrets | none. Jobs get only PATH/HOME/LANG/TMPDIR/PYTHONDONTWRITEBYTECODE. agos never sends environment values or vault values. |
| Identity | uid 10001, `cap_drop: ALL`, `no-new-privileges`, read-only root, tmpfs `/tmp` |

## Configuration (agos)

| Variable | Meaning |
|---|---|
| `AGOS_RUNNER_URL` | `http://runner:8100` (an internal name or private IP may use http; a public host must use https) |
| `AGOS_RUNNER_KEY` / `AGOS_RUNNER_KEY_FILE` | shared key, at least 32 characters; the same value as the runner's |
| `AGOS_RUNNER_CONTRACT` | optional sha256 of the runner's contract. Any other contract is refused. Current contract: `fa3190e3e416e261c9a2b5bec5f7b56a40143e0a0c96825d749b4fec3cbaa20e` (kinds ping, python, oss_tool, pip_list, pip_tool). |

## Deployment (compose service `runner`)

```yaml
runner:
  build: ./runner-src/runner
  image: agos-runner
  read_only: true
  tmpfs: ["/tmp:size=256m"]
  cap_drop: [ALL]
  security_opt: ["no-new-privileges:true"]
  pids_limit: 128
  mem_limit: 1g
  cpus: 1.0
  user: "10001"
  env_file: ./runner.env        # AGOS_RUNNER_KEY=... (mode 600)
  volumes: ["./data/vault/oss:/oss:ro"]
  networks: [agos_runner_net]
networks:
  agos_runner_net: {internal: true}
```

The app joins `agos_runner_net` as well, in addition to its own network.

## Owner view

The owner page has a "Private runner" section that shows configured/URL/key/contract pin, with a Ping button.
`GET /api/admin/runner` and `POST /api/admin/runner/ping` require `X-Admin-Code`.

## Tests

- Runner: `runner/tests/test_runner.py` (CI workflow `runner` in the private repo) covers signatures, replay,
  staleness, kinds, secret isolation, timeout, memory, declared entries only, tree hash, traversal and the egress
  probe, pip listing and calls, RECORD tampering, and the job environment matching the contract. The CI image test
  (`runner/tests/smoke_image.py`) lists and calls both pip tools inside the built image with `--network none`.
- Client: `tests/test_tools_infra.py` covers signing, forged replies, the contract pin, URL rules, no secrets sent,
  and an oss tool run through the runner. `tests/test_pip_tools_runner.py` covers pip discovery and calls through
  the runner, a changed package refused, an unreachable runner keeping pip entries, no pip tool without a runner, and
  (with `AGOS_RUNNER_IT_URL`/`AGOS_RUNNER_IT_KEY`) a real runner end to end.
