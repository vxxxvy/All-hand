# AGOS backups (P6)

The `backup` compose service runs `deploy/db-backup.sh`. It uses the same `pgvector/pgvector:pg17` image as the database, so `pg_dump` matches the server version.

| What | Where (on the server) | How often | Retention |
|---|---|---|---|
| Full DB dump (`pg_dump -Fc`, every schema), checked with `pg_restore --list` before it counts | `/opt/agos-project/backups/db/agos_<UTC>.dump` | at start, then every 24 h | newest 14 sets |
| Roles the grants refer to (`pg_dumpall --roles-only --no-role-passwords`) | `backups/db/roles_<UTC>.sql` | same | same |
| Manifest (rows + content hash per table, indexes, constraints, policies, functions, ACLs, extensions, roles, database settings), taken in the dump's snapshot | `backups/db/manifest_<UTC>.tsv` | same | same |
| sha256 of every file of the set (written last: complete set) | `backups/db/agos_<UTC>.sha256` | same | same |
| Vault and requests files (copied still encrypted) | `/opt/agos-project/backups/db/vault_<UTC>.tar` | same | newest 14 |
| Last result | `/opt/agos-project/backups/db/STATUS` | every run | — |

The vault copy can only be decrypted with `AGOS_BYOK_KEK` from `/opt/agos-project/.env`. Older `.env` copies live in `backups/env.*`.

## Compose service

```yaml
  backup:
    image: pgvector/pgvector:pg17
    restart: unless-stopped
    env_file: ./backup.env          # PGHOST=db PGUSER PGPASSWORD PGDATABASE (mode 600)
    entrypoint: ["sh", "/script/db-backup.sh"]
    volumes:
      - ./app-src/deploy/db-backup.sh:/script/db-backup.sh:ro
      - ./app-src/deploy/backup-manifest.sql:/script/backup-manifest.sql:ro   # without it: dump + roles only, STATUS manifest=no
      - ./backups:/backups
      - ./data/vault:/vault:ro
      - ./data/backup-status:/status   # STATUS copy only, read by the app monitor
    networks: [agos_net]
```

The app mounts `./data/backup-status:/backup-status:ro` and sets `BACKUP_STATUS_PATH=/backup-status/STATUS`, so the monitor alerts when a backup fails or is older than 30 hours.

## Why roles, manifest and `--create` (2026-12-01 findings)

- The dump alone cannot be restored into an empty server: every GRANT to `anon`, `authenticated` and `service_role`
  failed (26 errors in the first drill) because roles are cluster objects that `pg_dump` never writes.
- `ALTER DATABASE agos SET search_path = public, extensions` lives on the database, not in the schema dump; only
  `pg_restore --create` brings it back. Without it the copy looked complete but the manifest showed `dbsetting: 1 in
  backup, 0 restored`.
- The manifest is taken inside the dump's snapshot (`pg_export_snapshot` + `pg_dump --snapshot`), so writes during the
  backup cannot make an honest copy look different.
- Schema privileges are compared by meaning (grantee and privilege), because `public` is owned by `agos_admin` on the
  production cluster and by `pg_database_owner` on a database created since PG 15: identical access, different text.

## Restore drill (no approval needed: nothing in production is touched)

```bash
cd /opt/agos-project
sudo bash app-src/deploy/restore-check.sh                 # latest set in backups/db
sudo bash app-src/deploy/restore-check.sh backups/db 20261201T051348Z
```
It builds `agos-pgvector` from `deploy/pgvector/Dockerfile`: FROM the db image above, pinned
`pgvector/pgvector:pg17@sha256:5b07d56d…` (Debian 13, glibc/locales 2.41-12+deb13u5, PostgreSQL 17.12, pgvector
v1.0.0), with gosu rebuilt, perl removed and the shadow fix; glibc, the locale data and the compiled locale archive
are held at the production bytes, so text sorts exactly as in production (owner decision 2026-12-18, option 1: the
earlier Alpine/musl build sorted differently and the per-table row hashes did not match). `RESTORE_IMAGE=` overrides.
The parity is checked on every CI run by `tests/integration/pg_collation_parity.sh` and by the round trip in both
directions (production image -> agos-pgvector and back). It starts the image empty with **no network**, checks every sha256, applies the roles,
runs `pg_restore --create --exit-on-error`, recomputes the manifest on the copy and `diff`s it with the set's own.
Receipt: `receipts/restore_<set>_<UTC>.txt` (it names the image and its ID) and its `.sha256`; exit 0 only on `RESULT OK`. The container is removed.
Tested in CI by `tests/test_backup_restore_postgres.py` (good set, set without roles, flipped byte, existing target
database, old compose without manifest, writes during the backup, the `public` owner case, the full off-server round
trip). First production drill: set `20261201T122621Z`, 357 facts identical, receipt sha256
`f71f5c9408952730986937a41a63e1f075c1e0fbbcad4c8d4da94cb049ebcc03`.

## Disaster restore onto a new, empty server (owner's decision)

1. Start the stack's `db` service on the new host (empty volume) and stop `app` and `rest`.
2. `sudo bash app-src/deploy/restore-check.sh` there first: proves the set before anything else.
3. Into the real db: `psql -U agos_admin -d postgres -f roles_<ts>.sql` (only "already exists" errors are expected),
   then `pg_restore --create --no-owner --exit-on-error -U agos_admin -d postgres agos_<ts>.dump`. If `db/init` already
   created the `agos` database, drop it first (empty volume only) or the restore refuses.
4. Roles come without passwords: `alter role authenticator password '<value from infra.env>'`.
5. Run `deploy/backup-manifest.sql` on the restored db and `diff` with `manifest_<ts>.tsv`; must be identical.
6. Start `rest`, then `app`; check `/health` and `deploy/p1_1_verify.sh grants`.
Rollback of a failed attempt: it was an empty server; recreate the volume and start again from step 1.

## Restore (needs the owner's approval: it replaces production data)

```bash
cd /opt/agos-project
sudo docker compose stop app rest
sudo docker compose exec -T db pg_restore --clean --if-exists --no-owner -U agos_admin -d agos < backups/db/agos_<UTC>.dump
sudo docker compose start rest app
```

To test a restore without touching production, restore into a throwaway database (`createdb agos_restore_test`, then `pg_restore -d agos_restore_test`), compare row counts, and drop it.

## Off-server copy (built, off until the owner picks a destination)

The backups sit on the same disk as the database. That protects against mistakes and corruption but not against losing the server. The optional `offsite` service (`deploy/OFFSITE.md`) encrypts each new dump and vault tar with the owner's age public key and uploads it to a free destination (Cloudflare R2, Backblaze B2, a second machine over sftp, ...), verifies it, keeps 30 sets remotely, and reports to the monitor. It stays disabled until the owner creates the account; the free-tier comparison and recommendation are in `docs/research/OFFSITE_BACKUP.md`.

## صف فحص الجاهزية (`_agos_ready_probe`)

يكتب `GET /ready` صفًا واحدًا لكل نسخة تشغيل (المعرّف `_agos_ready_probe_<INSTANCE_ID>`، عشوائي لكل عملية) في `public.runs` ثم يقرؤه ويحذفه (`app/store.py` `probe_write`)، فلا تحتوي النسخة الاحتياطية عادةً على أي صف فحص. قد يبقى صف لكل نسخة: حذف مرفوض، أو لقطة نسخ وقعت بين الكتابة والحذف، أو نسخة تعطلت أو استُبدلت قبل الحذف. كل صف منها بلا محتوى حساس (`id`، `status=probe`، `nonce` عشوائي، `at`) وبلا مالك. يُنسخ ويُستعاد كأي صف، ويبقى البيان متطابقًا. صف النسخة نفسها يُكتب فوقه ثم يُحذف عند فحصها التالي. أما صفوف النسخ الأخرى فيحذفها أي فحص ناجح متى صار `at` فيها أقدم من `PROBE_STALE_AFTER` (ساعة)، بشرط أن يجمع الصف بين بادئة المعرّف و`status=probe`، ولا يُحذف صف النسخة الحاضرة ولا أي صف تشغيل (مراجعة 580-L2). الاختباران: `tests/test_backup_restore_postgres.py::test_a_leftover_readiness_probe_row_is_harmless_in_backup_and_restore` و`tests/test_f4_probe_postgres.py::test_probe_rows_left_by_gone_instances_are_removed_and_nothing_else`.
