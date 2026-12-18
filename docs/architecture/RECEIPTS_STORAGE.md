# Receipts storage: durability, segments, retention, volume requirements

This document covers how receipts are stored, not what they prove. For what a receipt proves, see
[VERIFICATION_CHAIN.md](VERIFICATION_CHAIN.md). The code is in `app/receipts.py`.

## Files on the data directory

The data directory is `AGOS_TOOLS_DIR`, or by default the directory of `AGOS_VAULT_PATH` (`/data/vault`).

| file | what |
|---|---|
| `receipts_runs/<run>.jsonl` | The durable journal of one run's receipts (`RunJournal`). |
| `receipts_system.jsonl` | The active segment of the system ledger: tool calls outside a run, and retention receipts. |
| `receipts_system.<NNNNNN>.jsonl` | A sealed segment of the system ledger. |
| `receipts_system.<NNNNNN>.seal.json` | The seal of segment N (keyed). |
| `<journal>.head.json` | The keyed head record of a journal: how many receipts it holds and the last hash. |
| `<journal>.torn.<ns>.json` | A quarantined torn tail (incomplete last line after a crash), keyed, kept as evidence. |

Each line is one receipt. All receipts use the same hash chain: `hash = sha256(prev + canonical body)`, and every
durable receipt also carries `mac` (see Integrity below).

## Durability rules

- Every append goes through `_durable_append`:
  1. Take a process lock and an exclusive `flock`.
  2. Re-check that the locked inode is still the one at the path, in case a rotation renamed it meanwhile.
  3. Resolve the signing key first: no key, no file is opened (`ReceiptUnavailable`).
  4. If the last line is incomplete (a crash mid-write), quarantine it to a keyed `.torn.<ns>.json` incident file,
     cut the journal back to its last complete line, and write an `incident` receipt to the system ledger.
  5. Verify the stored chain, every record's mac, and the head record (below).
  6. Write the line and fsync it. When the file was just created, also fsync the directory.
  7. Write the new head record (atomically). Once it has replaced the old one the receipt is committed.
  8. When the anchor is on, advance it.
  9. Failures, by step (review 581-H4):
     - A short write, or a head record that could not be written (before its rename): the journal is cut back to
       its previous length and `ReceiptNotPersisted` is raised; nothing counts.
     - After the head's rename the line is **never** cut back, since the head already names it:
       - a failed directory fsync is counted (`head_dir_fsync_failed`); a crash then leaves the old head, one
         receipt behind the fsync'd line, which is the designed roll-forward state;
       - an unreachable anchor (`anchor_unavailable`, `anchor_bad_response`) is counted (`anchor_advance_failed`):
         the anchor stays one step behind and the next check repairs exactly that step; while it is still
         unreachable, the next append fails closed at its check;
       - any other anchor refusal (conflict, rollback, denied) raises `ReceiptUnanchored` (a `ReceiptNotPersisted`:
         still no success), with the journal and its head still consistent; the anchor's next check decides. The
         receipt is on disk, so the messages to the agent and the owner say "stored, not anchored", not "not saved".
     - Known window (581, non-blocking note): after a transient anchor failure the anchor names the previous head
       until the next successful advance. During that window a rollback of exactly the last receipt (file and head
       restored together to the previous state) matches the anchor and is not detected. It is at most one receipt
       per stream, and `anchor_advance_failed` shows that the window is open.
- A run's ledger (`receipts.run_ledger`) writes every receipt to its journal before it is added to the ledger in
  memory. This gives three guarantees:
  - A non-idempotent tool runs only once its start receipt is on disk.
  - Success is reported only once its end receipt is on disk.
  - Both receipts survive a kill -9.
- Outside the test suite, a ledger kept only in process memory cannot take a tool call's receipts (fail closed).
- If a receipt cannot be persisted during a run (agent evidence, deliverable, or a tool call), the run ends `failed`.
  The reason is shown in the verdict and saved with the run (`Orchestrator.execute`).

## Chain verification before every append

### Run journals

The full chain is verified on every append. A journal is bounded by its run (agents, steps, budget), so this cost
does not grow with the system's history.

### System ledger

The system ledger grows without bound, so it is split into segments:

- **Rotation.** The active segment is sealed when it holds `AGOS_RECEIPTS_SEGMENT_RECORDS` receipts (default 5000):
  1. Its keyed seal is written atomically first (tmp file, fsync, rename, directory fsync).
  2. Then the segment is renamed to `receipts_system.<N>.jsonl`, and the directory is fsync'd. A crash between the
     two leaves a seal whose segment is still the active file: the next append (under the lock) completes the rename.
  3. A sealed segment without its seal is therefore never a crash state. It is refused (`LedgerBroken`), and the
     seal is never re-created from the segment, which would launder an edit.
  4. The chain continues across segments unchanged: the first receipt of segment N+1 links to the head of segment N,
     and the seq numbers continue.
- **Seal contents.** `{segment, first_seq, last_seq, count, prev_head, head, size, sha256, seal_hash, mac}`.
- **Before each append:**
  - Every seal is read and checked: its own hash, contiguous seq numbers, and `prev_head` equal to the previous
    seal's head.
  - Every sealed segment is verified in full against its seal (bytes, sha256, every link). This happens once per
    process ("at open"), and again whenever the segment's file signature changes.
  - The active segment is always verified in full, anchored to the last seal's head.
- **Cost.** One append costs the active segment plus one small read per seal. That does not depend on the total
  history (tested in `tests/test_receipts_rotation_retention.py`).
- **Checkpoint signature.** A process remembers that it verified a sealed segment only together with the file's
  `(dev, inode, size, mtime_ns, ctime_ns)`.
  - Any write, truncate, rename-over or `utime()` changes the ctime, so the segment is verified again.
  - Timestamps are coarse. On ext4 the ctime ticks every ~4 ms; on NFS it may tick only once per second.
  - So, as with git's "racily clean" index entries, a signature is trusted only when its ctime is at least
    `RACY_NS` (2 s) older than the moment it was recorded.
  - An edit that restores the size and mtime is still detected (tested).
- **Crash recovery.** A crash between the rename and the seal leaves a sealed segment without a seal. On the next
  open, that segment is verified in full and its seal is written. A missing segment, a segment out of order, an extra
  active chain, or an edited seal stops every append.

## Integrity (review 581-H2)

What is protected, and by what, stated exactly:

| threat | detected by | limit |
|---|---|---|
| edited record, re-chained journal, forged record | `mac` = HMAC-SHA256(key, run_id \| hash) on every record | an attacker holding the key |
| record copied from another run's journal | the mac binds the record's own `run_id` | |
| forged or recomputed seal | the seal's `mac` | |
| truncation of the journal's tail | the keyed head record names more receipts than are on disk | |
| journal and head record deleted, or rolled back together to an older valid pair | the external anchor (`app/anchor.py`) | only when `AGOS_ANCHOR=vault-kv`; **off by default: then NOT detected** |
| crash mid-write | torn-tail quarantine; a head that is one record ahead or behind is rolled forward once | |

- **Key.** `key_authority.integrity("agos-receipts-hmac-v1")`: derived from `AGOS_BYOK_KEK` in legacy mode,
  Vault/OpenBao Transit in external mode. It is never stored with the receipts. Without a key there is no durable
  journal: a tool that needs a receipt is refused (fail closed).
- **Not a signature.** This is a MAC: anyone holding the key can produce valid records. AGOS makes no claim of
  cryptographic authenticity to third parties (no asymmetric signatures, no key transparency).
- **Legacy records.** Unkeyed records already stored in `runs.data.receipts` are verified by their chain, then
  signed once, and a `migration` receipt in the system ledger records that. A stored copy that is ahead of an
  existing journal is refused.
- **Retention and the anchor.** Pruning a journal also deletes its head record. With the anchor on, the anchor's
  stream for that run is not removed by pruning; its records are the audit trail of the deletion.
- **Test key.** The suite signs with a fixed test key only when `AGOS_RECEIPTS_TEST_KEY` is set and the ephemeral
  test mode is allowed (`tests/conftest.py`); a real process never gets it. Child processes in tests use a real KEK.
- Tests: `tests/test_receipts_integrity.py`.

## Retention of run journals

`prune_run_journals` runs at startup and then every 6 hours (`app/main.py`, only when the run store is enabled). A
journal is deleted only when all of these hold:

1. Retention is on: `AGOS_RECEIPTS_RUN_RETENTION_DAYS` is greater than 0. The default is 365 days; 0 disables
   deletion.
2. The journal is older than the retention period (its mtime).
3. The run is not live in this process.
4. The stored status of the run is terminal, which means only `done`. Every other status can be resumed
   (`app/main.py RESUMABLE`), and a resume reads the journal.
5. The stored copy of the run (`runs.data.receipts`) holds the same chain, receipt for receipt.
6. The journal still verifies, and a `retention` receipt is persisted in the system ledger first. That receipt
   records the run, count, head and sha256 of the journal. No receipt, no deletion.

Runs that are unknown or unreachable are kept. Without the run store, the journal is the only copy, so nothing is
deleted. Sealed system segments are never deleted automatically. Archiving or deleting them is a manual decision by
the owner, and the remaining segments then no longer verify from genesis.

## Volume requirements and limitations

Receipts are only as durable as the volume they are on. Run `scripts/receipts_volume_check.py` on the production
host against the real data directory. If several containers mount the volume, run it from each one:

```
python3 scripts/receipts_volume_check.py /data/vault --app
```

It checks:

- the filesystem type;
- file and directory fsync;
- atomic rename-over;
- `flock` exclusivity across processes;
- concurrent appenders forming one chain;
- ctime granularity;
- with `--app`, the real `SystemLedger` rotating under 4 concurrent processes.

It exits non-zero on FAIL, or on any WARN with `--strict`. It writes only into a temporary sub-directory, which it
removes at the end.

Filesystem notes:

- **Local disk (ext4, xfs) on a bind mount or named volume.** Supported. Several processes or containers on the same
  host share `flock` correctly.
- **tmpfs or ramfs.** Not durable: receipts are lost on restart. The probe reports FAIL.
- **overlay** (the container's own layer, with no volume). Lost when the container is recreated. The probe reports
  WARN. Mount a volume.
- **NFS.**
  - `flock` is emulated with POSIX byte-range locks (Linux ≥ 2.6.12, through NLM or NFSv4 state). Locks are lost or
    stale if the client or server restarts, and `local_lock=` mount options can make them local to one client.
  - `fsync` durability depends on the server's export options: `sync` versus `async`.
  - The ctime can be rounded to the server's granularity.
  - Use one writer host, or verify with the probe from every client.
  - The racy window (2 s) assumes a granularity below 1 s.
- **SMB/CIFS.** Byte-range locks are mandatory on Windows servers, and `flock` behaviour depends on `nobrl` and the
  protocol version. Not recommended for receipts.
- **FUSE, 9p, virtiofs and object-storage mounts.** Locks or fsync may be no-ops. Not supported without a passing
  probe.
- **Several containers on different hosts.** Only safe on a filesystem whose locks are coherent across hosts, and
  this is not verified. The supported layout is one host and one data volume.

Production status: **UNVERIFIED**. The probe was run in development only. Its output is recorded in the PR.
