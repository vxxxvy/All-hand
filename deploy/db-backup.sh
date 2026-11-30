#!/bin/sh
# AGOS scheduled backups (P6). Runs as the `backup` compose service. See deploy/BACKUPS.md.
# Every BACKUP_INTERVAL_S (default 24h) and once at start:
#   - pg_dump -Fc of the whole database into /backups/db/agos_<UTC>.dump
#   - a copy of the vault and requests files (still encrypted / owner-only) into /backups/db/vault_<UTC>.tar
#   - verifies the dump is readable (pg_restore --list) before counting it, then keeps the newest BACKUP_KEEP (14)
#   - writes /backups/db/STATUS (last success/failure) so /health-style checks and the owner can see it
# Needs: PGHOST, PGUSER, PGPASSWORD, PGDATABASE from the environment. Prints no secrets.
set -u
OUT=/backups/db
KEEP="${BACKUP_KEEP:-14}"
INTERVAL="${BACKUP_INTERVAL_S:-86400}"
mkdir -p "$OUT" && chmod 700 "$OUT"
umask 077

one() {
  ts=$(date -u +%Y%m%dT%H%M%SZ)
  tmp="$OUT/.agos_$ts.dump.part"
  if ! pg_dump -Fc --no-owner -f "$tmp" 2>"$OUT/.err"; then
    echo "FAILED $ts pg_dump: $(head -c 300 "$OUT/.err")" > "$OUT/STATUS"; rm -f "$tmp"; return 1
  fi
  if ! pg_restore --list "$tmp" >/dev/null 2>"$OUT/.err"; then
    echo "FAILED $ts verify: $(head -c 300 "$OUT/.err")" > "$OUT/STATUS"; rm -f "$tmp"; return 1
  fi
  mv "$tmp" "$OUT/agos_$ts.dump"
  if [ -d /vault ]; then tar -C /vault -cf "$OUT/vault_$ts.tar" . 2>/dev/null || true; fi
  # retention: newest $KEEP of each kind
  ls -1t "$OUT"/agos_*.dump 2>/dev/null | tail -n +"$((KEEP + 1))" | xargs -r rm -f
  ls -1t "$OUT"/vault_*.tar 2>/dev/null | tail -n +"$((KEEP + 1))" | xargs -r rm -f
  size=$(wc -c < "$OUT/agos_$ts.dump")
  echo "OK $ts agos_$ts.dump ${size}B tables=$(pg_restore --list "$OUT/agos_$ts.dump" | grep -c ' TABLE DATA ')" > "$OUT/STATUS"
  rm -f "$OUT/.err"
  cat "$OUT/STATUS"
}

until pg_isready -q; do sleep 5; done
publish() {  # a world-readable copy of STATUS only (no dumps) for the app's monitor
  if [ -d /status ]; then cp "$OUT/STATUS" /status/STATUS.tmp && chmod 644 /status/STATUS.tmp && mv /status/STATUS.tmp /status/STATUS; fi
}

while :; do
  one || cat "$OUT/STATUS"
  publish
  sleep "$INTERVAL"
done
