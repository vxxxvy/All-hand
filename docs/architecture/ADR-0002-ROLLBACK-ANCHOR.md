# ADR-0002 — Rollback/replay protection with an external monotonic anchor

Status: Implemented + Unit Tested + Integration Tested (sandbox Vault KV v2). NOT deployed. The production anchor
is BLOCKED together with the production key authority (ADR-0001): it needs a Vault/OpenBao the owner operates.

## Problem
Signatures and MACs prove origin, not freshness. An older copy of a protected store, restored from a backup or
put back by someone with file access, still verifies:
- `vault.json` from before a `revoke()`: the revoked (possibly leaked) secret is readable again; a removed reader is
  back.
- `legacy_closure.json`: an older closure certificate passes `closure_status()` after a newer one superseded it.

A table in the same database, or a file on the same volume, is not an independent reference: the same restore
rewinds it.

## Decision
`app/anchor.py`: an anchor in **Vault/OpenBao KV v2**, outside the app's database, files and backups.
- Server-assigned version numbers, strictly increasing per path; no client can set or lower them.
- Atomic compare-and-swap (`options.cas`); the mount has `cas_required=true` (a write without CAS is refused).
- Its own identity, `AGOS_ANCHOR_TOKEN_FILE`. The policy is `create`/`update`/`read` on `<mount>/data/*` only. There is no
  delete, destroy, undelete, metadata or config access. Tested: each of those returns 403 with the real server.
- Each anchor record is MAC'd by the integrity authority:
  `{schema, env, stream, seq, head, prev, v = KV version, at, why, mac}`. A record copied forward from the history
  is refused because its `v` no longer equals its version.
- The protected store carries a seal `{seq, prev, digest, head, mac}`, where
  `head = H(stream, env, seq, prev, digest(content))`. For the closure certificate the seal is inside the signed body.

Commit order: write the store (atomic, sealed one step after the seal it was loaded with), then advance the anchor
by CAS from `(seq-1, prev)` to `(seq, head)`. Each load runs `check()`:

| outcome | meaning | result |
|---|---|---|
| fresh | same seq and head | OK |
| repaired | store exactly one step ahead and chained: a crash/outage between write and CAS | CAS forward, OK |
| rollback | store seq < anchor seq | refused |
| fork | same seq, other head; or ahead but not chained (clone, edited store) | refused |
| unsealed | no seal but the anchor exists (copy from before protection, or file deleted) | refused |
| anchor_missing | seal but no anchor | refused |
| tampered | seal MAC/digest/env wrong | refused |
| anchor_invalid | anchor record MAC/env/v wrong | refused |
| anchor_unavailable | anchor unreachable | refused (fail closed) |

A failed advance after the local write raises an error, so a `revoke()` whose anchor step failed is never reported as
done. The next read repairs the one-step gap. The protocol never moves more than one step.

Safe recovery is explicit, never automatic.
- Vault: `python -m app.anchor --accept-restore vault --actor owner --reason "..."` records an audit entry, then
  advances the anchor (CAS) to a new seq that chains the restored content, and returns a signed receipt. The
  superseded head stays in the KV history, and the superseded file is then refused as well.
- Closure: a replayed certificate is not "accepted". Run the inventory again (`--close-check --attest`) to issue a
  new certificate chained to the anchor.

Mode `AGOS_ANCHOR`: `off` (default, production today, unchanged behaviour) or `vault-kv`.

## Scope (this PR) and follow-ups
Protected now: `vault.json` (all reads and writes) and the closure certificate. Not yet anchored, documented as
follow-ups:
- the operations journal (`operations.sqlite3`);
- the effects ledger;
- `accounts.bin`;
- `keyring.json`;
- Postgres tables.

Each needs the same seal plus a `check()` at load. For SQL stores, the digest of a store-level head row updated in
the same transaction.

## Declared limits
- An attacker holding both live identities (anchor token and integrity token) can write a valid new anchor record.
  That is a compromise of the running app, not a rollback; its traces are in the authority's audit device.
- Freshness is never cached: every check is one anchor read. The first version cached `fresh` for 5 s per
  (stream, head). The owner's review showed that an old copy put back right after an advance was accepted inside
  that window, in the same process and across processes (`test_restore_right_after_an_advance_is_refused_in_the_same_process`,
  `test_another_process_advancing_is_seen_at_once`, both failing on `364adf05`). Cost: one KV read per vault load,
  measured locally against Vault dev: 6.9 ms per load (the double: 0.11 ms). A remote anchor adds its network
  round trip to every vault load; this is the price of a guarantee that holds across processes.
- With the anchor on, the vault depends on the anchor's availability (fail closed), the same as with the external
  key authority.
- Turning the anchor off and on again after changes makes the store `tampered`/`unsealed`. Changes made while it
  was unprotected must be accepted explicitly.

## Evidence
`tests/test_anchor.py` runs against the in-process double and a real Vault KV v2 (sandbox, `cas_required`, scoped
token). It covers:
- restore of a vault with a revoked secret;
- a copy from before protection;
- a deleted file;
- edited content and a forged seal;
- the environment binding;
- a crash between write and CAS, then repair;
- the pre-crash copy after a repair;
- an anchor outage;
- restart;
- repeated restores;
- an 8-thread CAS race (exactly one winner);
- a cloned instance (fork);
- an old record replayed into the KV;
- the KV CAS semantics;
- the policy denials;
- accepted restore and its receipt;
- off mode;
- no token or value in the status output;
- replay of an old closure certificate, with the runtime gate refusing it;
- a seal edited inside the certificate;
- a freshness check that bypasses the signature cache.
