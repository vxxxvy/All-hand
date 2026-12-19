# OSS runner: running untrusted open-source code

AGOS has to use open-source projects, tools and agents, public or private, some of which may be hostile. The
runner (`app/oss_runner.py`) is how it does that without trusting any of them. The rule is simple: **foreign code
never runs with our privileges and never has a way out that we did not open for that one task.**

```
Controller (AGOS)  ──signed task (Ed25519)──▶  Worker.admit  ──▶  Runner  ──▶  worker netns (uid 65534)
   policy only                                  signature        receipts      no route, nft drop,
   never runs OSS                               fresh + nonce    per step      only proxy:3128 reachable
                                                schema/limits                          │
                                                egress/readiness                       ▼
                                                                         egress proxy, task allowlist only,
                                                                         alive only during the network step
```

## Layers (each one is enough to stop a different attack)

| Layer | What it does | Proven by |
|---|---|---|
| Admission | signature under a pinned key, freshness, single-use nonce (durable, atomic), schema and ceilings, `netns-proxy` egress, `import` only when ENVIRONMENT_READY | `tests/test_oss_controller.py`, `tests/test_oss_nonces.py` |
| Identity | `setpriv` uid/gid 65534, groups cleared, no inheritable or bounding capabilities, `no_new_privs`, `env -i` | `tests/test_oss_runner.py`, `tests/test_netns_egress.py` |
| Resources | `prlimit` per process: address space = `memory_mb`, processes = `pids`, file size = `disk_mb`, CPU seconds and a wall-clock deadline that kills the process group = `wall_seconds`, no core dumps | `tests/test_oss_runner.py` |
| Task disk | the work directory is its own ext4 filesystem of `disk_mb` (sparse image, loop mount `nosuid,nodev,noexec`, root owned by the sandbox uid): writing past it is ENOSPC, nothing written by the task can be executed. `python -m app.oss_runner release --state S --task-id T` frees it after the result is collected; `--no-disk-quota` turns it off | `tests/test_oss_runner.py`, `tests/test_oss_runner_netns.py` (64 MiB into 32 MiB fails, exec denied, release) |
| Task cgroup | each step in its own systemd transient scope: `CPUQuota` = `cpus` × 100 %, `MemoryMax` = `memory_mb` with no swap, `TasksMax` = `pids`, for the whole process tree whatever it forks; the scope is SIGKILLed after the step, so `setsid()` or a daemon does not survive it. The CLI refuses to run without it unless `--allow-no-cgroup` | `tests/test_oss_runner.py`, `tests/test_oss_runner_netns.py` (real limits, setsid escape reaped, 4×80 MiB killed under 192 MiB) |
| Network | the namespace has no default route and no DNS; nftables drops everything except the proxy port; IPv6 off | `tests/test_netns_egress.py` |
| Egress | `app/egress_proxy` with exactly the signed `allow_hosts`, started for the network step only: verify and restore run with nothing listening, so there is no way out at all | `tests/test_oss_runner.py`, `tests/test_oss_runner_netns.py` |
| Integrity | the sandbox runs a root-owned read-only copy of the tool, so it cannot change the code that judges its own result; the bundle is verified inside the sandbox without network | `tests/test_oss_runner*.py` |
| Evidence | hash-chained receipts: admit, start, each step (rc, result digest, stderr digest), end (bundle digest, head, proxy decision log digest). A failure is a receipt with `ok=false` | all of the above |

Every receipt says what was enforced (`facts.enforced`, `facts.not_enforced`, `facts.cgroup`): without a cgroup
`cpus` is listed as not enforced. Disk is bounded per task when the runner runs as root (`facts.disk` = `per-task loop-ext4`), per file otherwise.

## Modes

| Mode | What runs | Open today |
|---|---|---|
| `dry-run` | nothing; the receipt holds the exact plan (argv, limits, allowlist) | yes |
| `mirror` | `oss_mirror mirror` through the proxy (full history, LFS, submodules), then `verify` offline | yes, on a host with the namespace |
| `import` | mirror + verify + `restore` of a working tree with the network forbidden | no: requires ENVIRONMENT_READY (owner approval of Gates A–H) |

In the namespace there is no resolver, so the mirror's own DNS check is replaced by the proxy's (which resolves
once, refuses non-global addresses and pins the address). The evidence then records
`egress_guard: "proxy-enforced"` instead of `"dns-check-only"` (ENVIRONMENT_DESIGN.md §3.4).

## On the runner host

```
sudo deploy/netns/agos-netns.sh up
sudo python -m app.oss_runner task.json --controller-pub controller.pub --state /var/lib/agos-oss
```

Exit codes: 0 done, 1 failed (receipted), 3 namespace or cgroup v2 missing, 4 refused at admission (receipted). State:
`ledger.jsonl` (fsynced per receipt, chain checked on start), `nonces.db`, `logs/<task>.proxy.jsonl`,
`tasks/<task>/bundle`. A task directory is never reused.

## What stays with the owner

- The runner host itself (Gate A, RUNNER_OPTIONS.md): nothing here runs on the production server.
- The controller private key in the external key authority (ADR-0001); the worker pins only the public key.
- Opening `import`: owner-approval.json over the gates (READINESS.md).
