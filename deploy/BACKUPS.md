# AGOS backups (P6)

The `backup` compose service runs `deploy/db-backup.sh`. It uses the same `pgvector/pgvector:pg17` image as the database, so `pg_dump` matches the server version.

| What | Where (on the server) | How often | Retention |
|---|---|---|---|
| Full DB dump (`pg_dump -Fc`), checked with `pg_restore --list` before it counts | `/opt/agos-project/backups/db/agos_<UTC>.dump` | at start, then every 24 h | newest 14 |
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
      - ./backups:/backups
      - ./data/vault:/vault:ro
      - ./data/backup-status:/status   # STATUS copy only, read by the app monitor
    networks: [agos_net]
```

The app mounts `./data/backup-status:/backup-status:ro` and sets `BACKUP_STATUS_PATH=/backup-status/STATUS`, so the monitor alerts when a backup fails or is older than 30 hours.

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
