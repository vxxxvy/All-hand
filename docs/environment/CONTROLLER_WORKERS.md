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
- The nonce store is in memory, so a worker restart forgets seen nonces. Expiry of 1 h or less bounds this, but a
  durable store (Postgres, like the ledgers) is required before Gate G can pass.
- Execution is not wired yet. The admitted task is handed to the sandbox runner in the netns. That step is done on
  the runner host after owner approval.
