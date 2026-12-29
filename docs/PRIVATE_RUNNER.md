# The private runner

[`vxxxvy/All-hand-private`](https://github.com/vxxxvy/All-hand-private) (directory `runner/`) is an isolated
execution service for agos. It runs code that must never run inside the agos app process: one-file local tools
(when there is no sandbox), the tools of imported open-source projects (`oss:*`, always) and the pip tools
(`pip:*`, always: packages with the `agos.tools` entry point group, installed in the runner image).

## Architecture

```
 agos app ── HMAC-signed POST /v1/jobs ──► runner (agos-runner)
   │      ◄── signed response (nonce+status)   │  python3 -I -B in a fresh temp dir, rlimits, seccomp (no IP sockets),
   │                                          │  subreaper: every process of a job killed when it ends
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
| Authentication | `HMAC-SHA256(key, "agos-runner-v1\n<ts>\n<nonce>\n<sha256(body)>")`, 60 s skew, single-use nonce. The reply carries two signatures, both required: `X-Runner-Signature` over `"agos-runner-v1-response\n<nonce>\n<sha256(body)>"` and `X-Runner-Signature-2` over `"agos-runner-v1-response-2\n<nonce>\n<status>\n<sha256(body)>"` (binds the HTTP status). Unsigned, forged or status-swapped replies are refused. At most 32 connections, 10 s socket timeout, 20 s to send a body. |
| Allowed work | `python` programs; `oss_tool` only for entries declared in `agos_tools.json`, and only if the tree still hashes to the `tree_sha` agos pinned at discovery (a symlink, `__pycache__`, `.pyc` or non-regular file refuses the tree, on both sides); `pip_list`; `pip_tool` only for an `agos.tools` entry point, only if the distribution's RECORD still hashes to the `record_sha` agos pinned and every file matches RECORD |
| Limits | 60 s wall, 30 s CPU, 512 MiB memory, 16 MiB files, 64 fds, 64 KiB stdout, 2 concurrent jobs; container pids/memory/CPU caps |
| Network | jobs: none at all. seccomp denies `socket`, `bind`, `listen`, `connect` and `accept` for every address family, `AF_UNIX` included; only `socketpair` (an anonymous connected pair inside one job) is left, and no io_uring. So a job reaches neither the internet, nor the agos app on the shared internal network, nor another job through a socket (adversarial audit 2026-12-29, M-6: this line had stated the opposite since report 7). The runner itself is on an internal Docker network only, probes egress at start and every 5 minutes, and refuses to serve (503) if it can reach out. |
| Secrets | none. Jobs get only PATH/HOME/LANG/TMPDIR/PYTHONDONTWRITEBYTECODE. agos never sends environment values or vault values. |
| Identity | the container starts as root (`user: "0"`) with only `SETUID`/`SETGID`/`KILL`, reads the root-only key file, then becomes uid 10001 keeping only those three capabilities; each job runs as its own uid from a pool (20000-20015, never two live jobs on one uid) in its own home (0700, its `HOME` and `TMPDIR`) inside a guard directory that belongs to the runner with the job's gid (0710, renamed after every job), while `/tmp` and `/dev/shm` are runner-owned tmpfs (0711) in which a job creates nothing (adversarial audit 2026-12-29, H-3: both were 1777 and a job could open its home 0777, so two cooperating jobs exchanged files). So a job can neither signal the runner (including `rt_sigqueueinfo`/`pidfd_send_signal`, which seccomp also refuses) nor another job, nor read or write another job's files even if that job opens them to everyone. Residual channels, stated rather than closed: `/proc/<pid>/cmdline` and `comm` are readable by every uid (no `hidepid` without CAP_SYS_ADMIN), and timing; they carry bytes only between two jobs that both want to talk; the runner is non-dumpable, `no-new-privileges`, read-only root. Without `KILL` the runner refuses to start (it could not reap a job's uid). |

## Configuration (agos)

| Variable | Meaning |
|---|---|
| `AGOS_RUNNER_URL` | `http://runner:8100` (an internal name or private IP may use http; a public host must use https) |
| `AGOS_RUNNER_KEY` / `AGOS_RUNNER_KEY_FILE` | shared key, at least 32 characters; the same value as the runner's |
| `AGOS_RUNNER_CONTRACT` | sha256 of the runner's contract. Any other contract is refused. Required in production (no job is sent to an unpinned runner); optional in development. Current contract: `1d8ed502c535776ca24afb7614e6d1ea43609b10422605f8583deea6c32c41c9` (kinds ping, python, oss_tool, pip_list, pip_tool; report 7: memory and disk per job, no socket for jobs; report 9: files with no name counted, memfd/SysV shm and namespaces refused, container memory budget; report 10: sendmsg refused, mapped files with no name counted, container guard on its own cgroup; report 11: unreadable directories, pipe buffers, a kernel-counted tmpfs guard; report 12: no extended attributes; independent review 2026-12-29: SysV message queues and semaphores refused, and any left by a job removed). A runner redeployed from this contract needs the new pin (`scripts/deploy_runner.sh --pin`), or every job is refused as `contract_mismatch`. |
| `AGOS_RUNNER_CODE` | sha256 the runner reports for its own code (`runner.py` as loaded, then the seccomp program of its architecture), in every signed reply as `runner.code_sha` and in its start log (`agos-runner code <sha>`). Any other value is refused (`code_mismatch`); required in production (`code_not_pinned`). The contract sha names a document, this one names the code that enforces it (review 2026-12-29, M-5). It depends on the server's architecture, so `scripts/deploy_runner.sh --pin` reads it from the deployed runner's log and writes it to `.env` with the contract pin. The runner no longer reads its contract from a path in `RUNNER_CONTRACT`. What this pin does NOT prove (follow-up review 2026-12-29, R-4): the sha is reported by the runner itself, so it catches accidental drift (a stale image, a wrong build, a hand edit) and nothing more; a runner modified on purpose can report the expected sha. Proving the code that runs needs the image built and signed in CI and pinned by digest in compose, which is not done yet. |

## Deployment (compose service `runner`)

The service is defined in the private repository, `runner/compose.runner.yml` (audit 2026-12-27 M-6), and merged
over the server's `docker-compose.yml` (`/opt/agos-project/docker-compose.yml`, not in this repository):
`docker compose -p agos -f docker-compose.yml -f runner-src/runner/compose.runner.yml ...`. In short:

```yaml
runner:
  read_only: true
  user: "0"                            # root only to read the key file, then uid 10001
  cap_drop: [ALL]
  cap_add: [SETUID, SETGID, KILL]      # kept to run each job as its own uid (20000-20015) and to reap it
  security_opt: ["no-new-privileges:true"]
  environment: {AGOS_RUNNER_KEY_FILE: /run/secrets/runner_key, RUNNER_JOB_UID_BASE: "20000", RUNNER_JOB_UIDS: "16"}
  networks: [agos_runner_net]          # internal: true
```

`scripts/deploy_runner.sh` refuses to deploy when the effective service (`docker compose config`) differs in user,
capabilities, read-only root, network or `no-new-privileges`.

The app joins `agos_runner_net` as well, in addition to its own network. The start log line must read
`agos-runner key: file, then uid 10001; uid 10001; seccomp on; reaper on; job uids 20000-20015`, and the image smoke
test must print both `hardening smoke ok` and `isolation smoke ok`; `scripts/deploy_runner.sh` refuses anything else.

### Migrating from `env_file` (once, on the server)

1. `sudo install -o root -g root -m 0400 /dev/null runner_key`, then write the value of `AGOS_RUNNER_KEY` from
   `runner.env` into it (`sudo tee runner_key < <(sed -n 's/^AGOS_RUNNER_KEY=//p' runner.env) >/dev/null`), and
   delete `runner.env`.
2. Remove `env_file: ./runner.env` from the `runner` service in `docker-compose.yml` (the overlay cannot remove a key; the deploy refuses while it is there; keep the rest, `compose.runner.yml` overrides it) and run every
   compose command with both files.
3. Deploy the runner first (`scripts/deploy_runner.sh ... --pin`), then the app (`scripts/deploy.sh`): the new app
   requires the status signature that only the new runner sends.

## Owner view

The owner page has a "Private runner" section that shows configured/URL/key/contract pin, with a Ping button.
`GET /api/admin/runner` and `POST /api/admin/runner/ping` require `X-Admin-Code`.

## Tests

- Runner: `runner/tests/test_runner.py` and `runner/tests/test_runner_hardening.py` (one test per audit finding:
  key not readable by jobs, setsid escape, `.pyc`/symlink trees, IP sockets, signals to the runner, slow bodies,
  connection cap, status signature) (CI workflow `runner` in the private repo) cover signatures, replay,
  staleness, kinds, secret isolation, timeout, memory, declared entries only, tree hash, traversal and the egress
  probe, pip listing and calls, RECORD tampering, and the job environment matching the contract. The CI image test
  (`runner/tests/smoke_image.py`) lists and calls both pip tools inside the built image with `--network none`.
- Client: `tests/test_tools_infra.py` covers signing, forged replies, the contract pin, URL rules, no secrets sent,
  and an oss tool run through the runner. `tests/test_pip_tools_runner.py` covers pip discovery and calls through
  the runner, a changed package refused, an unreachable runner keeping pip entries, no pip tool without a runner, and
  (with `AGOS_RUNNER_IT_URL`/`AGOS_RUNNER_IT_KEY`) a real runner end to end.
