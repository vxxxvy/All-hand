# OSS bundle backup and restore (Gate D)

Tool: `app/oss_bundle_backup.py`. Tests: `tests/test_oss_bundle_backup.py` (12 tests, run in CI because `age` is
installed there).

- Backup: a deterministic tar of the mirror bundle, encrypted with **age to public-key recipients only**. The host
  that makes the backup holds no identity, so it cannot read or forge backups. A plain manifest records the
  SHA-256 of each file, of the tar, and of the ciphertext.
- Restore: always into a **new** directory. If the target exists, the restore is refused, so sound data is never
  replaced (Gate E3). Each check must pass before anything appears at the target:
  1. ciphertext hash;
  2. decryption;
  3. tar hash;
  4. safe members (no absolute paths, `..`, links or devices);
  5. per-file hashes, with no extra or missing file;
  6. `oss_mirror.verify` for mirror bundles;
  7. atomic rename.
- Drill: `test_real_mirror_bundle_round_trip_is_verified_by_oss_mirror` mirrors a repository, backs it up,
  deletes the upstream, restores into a separate directory, and re-verifies the mirror.

## Owner decisions (Gate D stays open until made)

1. Destination for the encrypted archives. It must be outside the runner host and the production server, and
   append-only or object-locked, so the runner's credentials cannot delete backups (Gate D3). The existing
   `deploy/OFFSITE.md` mechanism (age + rclone) can carry them once a destination is chosen.
2. Custody of the age identity (offline, the owner only).
3. RPO and RTO targets.
