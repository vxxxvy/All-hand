# AGOS off-server backups (optional, off until the owner picks a destination)

Decision study (free tiers compared, with vendor links): `docs/research/OFFSITE_BACKUP.md`.

## What it does

The `offsite` compose service (`deploy/offsite/Dockerfile`, `deploy/offsite-backup.sh`) runs next to `backup`.
Every `OFFSITE_CHECK_S` (default 900 s) it reads `backups/db/STATUS`. When a new successful dump appears it:

1. encrypts the whole set (`agos_<ts>.dump`, `roles_<ts>.sql`, `manifest_<ts>.tsv`, `vault_<ts>.tar`, `agos_<ts>.sha256`; older sets: dump + vault) with **age** to the owner's **public** key(s)
   (X25519 + ChaCha20-Poly1305, authenticated, 64 KiB chunks with a final-chunk flag, so truncation is detected).
   The private key is **never on the server**; neither the provider nor the server can read the remote copies.
   The vault tar is also still encrypted with `AGOS_BYOK_KEK` inside, so it is protected twice.
2. writes `SHA256SUMS` of the encrypted files, uploads the files, then `SHA256SUMS` last (its presence = complete set);
   rclone checks the provider checksum on upload (MD5 for S3/R2, SHA1 for B2).
3. verifies by downloading the set again and comparing every byte (`OFFSITE_VERIFY=download`; `hash` for hash only).
4. keeps the newest `OFFSITE_KEEP` (30) complete sets, deletes interrupted leftovers, and fails if the remote holds
   more than `OFFSITE_MAX_MB` (8000 MB), so a bug can't silently push you past a 10 GB free tier.
5. writes `backups/offsite/STATUS` and `data/backup-status/OFFSITE_STATUS`:
   `OK <UTC> uploaded=<ts> sets=N bytes=B pruned=K verify=download`, `FAILED <UTC> <stage>: <error>` or `DISABLED`.
   The app monitor (`/api/admin/health` → `monitor.components.offsite`, owner only) fails if the last result failed or is older than 30 h.

Remote layout: `<remote>/<ts>/{agos_<ts>.dump.age, roles_<ts>.sql.age, manifest_<ts>.tsv.age, vault_<ts>.tar.age, agos_<ts>.sha256.age, SHA256SUMS}`.

Proof that the off-server copy restores: `RESTORE_VERIFY=yes offsite-restore.sh fetch latest <dir>` with PGHOST pointing at an empty throwaway server runs `restore-verify.sh` on the downloaded set (restore + manifest comparison). Covered end to end in `tests/test_backup_restore_postgres.py::test_offsite_round_trip_encrypted_upload_download_decrypt_restore_verify`.
Without `OFFSITE_REMOTE` the service writes `DISABLED` and sleeps; nothing is uploaded.
Credentials come only from `offsite.env` (mode 600) as `RCLONE_CONFIG_OFFSITE_*`; every status/error line passes
through a redactor that masks any credential value, and rclone runs at `--log-level ERROR`.

## Keys (owner, on his own computer, once)

```bash
age-keygen -o agos-offsite.key          # PRIVATE key: keep offline (password manager + printed copy). Never on the server.
age-keygen -y agos-offsite.key          # prints the public key  age1...  -> goes to the server
```

Escrow together, offline: `agos-offsite.key`, `AGOS_BYOK_KEK` and a copy of `/opt/agos-project/.env` (the vault in the
backup is useless without the KEK, and the KEK is not in the backup on purpose). Optional: a second key for a trusted
person; put both public keys (one per line) in the recipients file — either private key can restore.

## Compose (root agent adds; inert until offsite.env exists)

```yaml
  offsite:
    build: { context: ./app-src/deploy, dockerfile: offsite/Dockerfile }
    image: agos-offsite
    restart: unless-stopped
    profiles: ["offsite"]                 # not started by plain `docker compose up`
    env_file: ./offsite.env               # mode 600, see below
    volumes:
      - ./app-src/deploy/offsite-backup.sh:/script/offsite-backup.sh:ro
      - ./app-src/deploy/offsite-restore.sh:/script/offsite-restore.sh:ro
      - ./backups/db:/backups/db:ro
      - ./backups/offsite:/state
      - ./data/backup-status:/status
      - ./offsite-age-recipients.txt:/config/age-recipients.txt:ro
    networks: [agos_net]
```

App service: add `OFFSITE_STATUS_PATH=/backup-status/OFFSITE_STATUS` (the `./data/backup-status` mount already exists)
only when enabling, so the monitor starts checking it.

## offsite.env per destination (examples; values come from the owner)

Cloudflare R2 (S3 API token limited to the one bucket, "Object Read & Write"):
```
OFFSITE_REMOTE=offsite:agos-backups/agos
RCLONE_CONFIG_OFFSITE_TYPE=s3
RCLONE_CONFIG_OFFSITE_PROVIDER=Cloudflare
RCLONE_CONFIG_OFFSITE_ENDPOINT=https://<ACCOUNT_ID>.r2.cloudflarestorage.com
RCLONE_CONFIG_OFFSITE_REGION=auto
RCLONE_CONFIG_OFFSITE_NO_CHECK_BUCKET=true
RCLONE_CONFIG_OFFSITE_ACCESS_KEY_ID=<from owner>
RCLONE_CONFIG_OFFSITE_SECRET_ACCESS_KEY=<from owner>
```
Backblaze B2 (application key restricted to the one bucket):
```
OFFSITE_REMOTE=offsite:agos-backups/agos
RCLONE_CONFIG_OFFSITE_TYPE=b2
RCLONE_CONFIG_OFFSITE_ACCOUNT=<keyID>
RCLONE_CONFIG_OFFSITE_KEY=<applicationKey>
RCLONE_CONFIG_OFFSITE_HARD_DELETE=true     # pruning really deletes instead of hiding (hidden versions still count)
```
Second machine over sftp (key only, chroot sftp user, pinned host key):
```
OFFSITE_REMOTE=offsite:upload/agos
RCLONE_CONFIG_OFFSITE_TYPE=sftp
RCLONE_CONFIG_OFFSITE_HOST=<host>
RCLONE_CONFIG_OFFSITE_PORT=22
RCLONE_CONFIG_OFFSITE_USER=agos
RCLONE_CONFIG_OFFSITE_KEY_FILE=/config/ssh_key            # add a read-only mount for it
RCLONE_CONFIG_OFFSITE_KNOWN_HOSTS_FILE=/config/known_hosts # add a read-only mount for it
RCLONE_CONFIG_OFFSITE_SHELL_TYPE=none                      # sftp-only account; verification downloads anyway
```
Google Drive (drive.file): needs an rclone OAuth token for the owner's own client ID; see the study. Not wired by default.

## Enable (root agent, after the owner created the account and sent the values)

```bash
cd /opt/agos-project
install -m 600 /dev/null offsite.env && $EDITOR offsite.env          # values above
echo 'age1...owner-public-key...' > offsite-age-recipients.txt       # public key only
mkdir -p backups/offsite && chmod 700 backups/offsite
sudo docker compose --profile offsite build offsite
# one manual pass first (uses the latest local dump):
sudo docker compose --profile offsite run --rm offsite once && cat backups/offsite/STATUS
sudo docker compose -p agos --profile offsite up -d --no-deps offsite
# app: add OFFSITE_STATUS_PATH=/backup-status/OFFSITE_STATUS to its environment, then
sudo docker compose -p agos up -d --no-deps app
# /health is public liveness only ({"status": "ok"}); the monitor's components are owner diagnostics:
sudo docker compose exec -T app python -c 'import json, os, urllib.request; rq = urllib.request.Request("http://127.0.0.1:8000/api/admin/health", headers={"X-Admin-Code": os.environ["AGOS_ADMIN_CODE"]}); print(json.load(urllib.request.urlopen(rq, timeout=10))["monitor"]["components"].get("offsite"))'
```

## Restore from the remote (needs the owner's private key; restoring into production needs owner approval)

```bash
cd /opt/agos-project
# list sets:
sudo docker compose --profile offsite run --rm --entrypoint sh offsite /script/offsite-restore.sh list
# fetch + check + decrypt into ./restore (owner provides agos-offsite.key for this only, then delete it):
mkdir -p restore && chmod 700 restore
sudo docker compose --profile offsite run --rm -v "$PWD/agos-offsite.key:/key:ro" -v "$PWD/restore:/out" \
  -e OFFSITE_AGE_IDENTITY=/key --entrypoint sh offsite /script/offsite-restore.sh fetch latest /out
# test restore into a throwaway database, with row counts:
sudo docker compose exec -T db createdb -U agos_admin agos_restore_test
sudo docker compose --profile offsite run --rm -v "$PWD/agos-offsite.key:/key:ro" -v "$PWD/restore:/out" \
  -e OFFSITE_AGE_IDENTITY=/key -e RESTORE_INTO_DB=agos_restore_test -e PGHOST=db -e PGUSER=agos_admin -e PGPASSWORD=... \
  --entrypoint sh offsite /script/offsite-restore.sh fetch latest /out
sudo docker compose exec -T db dropdb -U agos_admin agos_restore_test
shred -u agos-offsite.key
```
On a new server: same commands with a fresh compose; then `pg_restore` the dump as in `deploy/BACKUPS.md`, untar the
vault into `data/vault/` and put the escrowed `.env` (with `AGOS_BYOK_KEK`) back.
The script refuses `RESTORE_INTO_DB=agos` unless `RESTORE_OWNER_APPROVED=yes`.

## Tests

- `tests/test_offsite_backup.py` (pytest, real rclone + age, local-disk remote): encryption at rest, verify, restore,
  no re-upload, missing key config, wrong key, truncated object (checksum and age), network failure without leaking
  fake credentials + retry, retention + incomplete sets, quota guard, production-DB refusal, monitor parsing.
- `tests/integration/offsite_roundtrip.sh` (docker): real `db-backup.sh` on pgvector → MinIO (S3) and sftp → list →
  download → decrypt → `pg_restore` into a throwaway pgvector → row counts match; wrong key, truncation, network
  failure and recovery, retention, disabled mode. CI runs both in `.github/workflows/offsite-backup.yml`.
