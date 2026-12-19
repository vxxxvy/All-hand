# OSS Controller and Workers

| Role | Runs where | May | May not |
|---|---|---|---|
| Controller (`app/oss_controller.Controller`) | the AGOS side (Orchestrator → Tool Registry → Tool Contract) | issue tasks signed with Ed25519 | run OSS code, or hold any worker credential |
| Worker (`app/oss_controller.Worker`) | the separate runner host only (RUNNER_OPTIONS.md); never the production server | admit a task after the checks, then execute it inside the worker netns (NETNS_NFTABLES.md) | choose policy, widen its allowlist, or run a task that fails a check |

Admission checks (code order) and their tests are in `tests/test_oss_controller.py` (33 tests):
- signature;
- freshness (lifetime of 1 h or less) and replay (single-use nonce);
- schema: `https` source, image `@sha256` pinned, exact DNS allowlist containing the source host, limits within
  the ceilings (CPU 4, RAM 8 GiB, PIDs 512, disk 20 GiB, 1 h);
- egress: `netns-proxy`. `dns-check-only` allows only `dry-run`;
- `import` requires `env_readiness.is_ready()`, which is false today.

Each decision, admit or refuse, is a hash-chained receipt (`app/receipts.Ledger`) carrying the task SHA-256. The
receipt never holds the signature or a key.

## Open points (owner decisions or later PRs)

- Key custody: the controller private key must live in the external key authority (ADR-0001), not on disk. The
  worker pins only the public key.
- Nonces: `app/oss_nonces.SqliteNonceStore` on the runner host (a local file, WAL, synchronous=FULL). Claim is
  one atomic INSERT on a primary key, so neither racing admits (threads or processes) nor a worker restart can
  admit an envelope twice (`tests/test_oss_nonces.py`). `MemoryNonceStore` remains the default for tests only;
  the receipt records which one was used (`facts.nonce_store`).
- Execution is wired: `app/oss_runner.py` (OSS_RUNNER.md) runs the admitted task inside the worker netns as
  uid 65534 with kernel rlimits and a task-scoped egress proxy. Proven end to end on a real kernel by
  `tests/test_oss_runner_netns.py` in the CI job `egress-netns`. Running it on the real runner host still needs
  that host (Gate A).
