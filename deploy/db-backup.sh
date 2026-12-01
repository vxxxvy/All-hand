#!/bin/sh
# AGOS scheduled backups (P6). Runs as the `backup` compose service. See deploy/BACKUPS.md.
# Every BACKUP_INTERVAL_S (default 24h) and once at start, one backup SET <ts> in $BACKUP_DIR (/backups/db):
#   agos_<ts>.dump      pg_dump -Fc of the whole database (every schema: public, agos, auth, extensions; extensions,
#                       data, indexes, constraints, policies, grants)
#   roles_<ts>.sql      pg_dumpall --roles-only --no-role-passwords: the roles the grants refer to (anon, authenticated,
#                       service_role, authenticator ...). Without it a restore into an empty server loses every GRANT.
#                       No password hash is written; after a restore the owner sets authenticator's password again.
#   manifest_<ts>.tsv   deploy/backup-manifest.sql: exact rows + content hash per table, indexes, constraints,
#                       policies, functions, ACLs, extensions, roles. Taken in the SAME snapshot as the dump
#                       (pg_export_snapshot + pg_dump --snapshot), so deploy/restore-verify.sh can demand equality.
#   vault_<ts>.tar      the vault and requests files (still encrypted / owner-only)
#   agos_<ts>.sha256    sha256 of every file of the set (written last: its presence = complete set)
# The dump is checked with pg_restore --list before the set counts; then the newest BACKUP_KEEP (14) sets are kept.
# STATUS (last success/failure) is written for /health-style checks and the owner.
# Needs: PGHOST, PGUSER, PGPASSWORD, PGDATABASE from the environment. Prints no secrets.
# Usage: db-backup.sh           # service loop
#        db-backup.sh once      # one set, then exit (tests, manual run)
set -u
OUT="${BACKUP_DIR:-/backups/db}"
VAULT="${BACKUP_VAULT_DIR:-/vault}"
PUBLISH="${BACKUP_PUBLISH_DIR:-/status}"
KEEP="${BACKUP_KEEP:-14}"
INTERVAL="${BACKUP_INTERVAL_S:-86400}"
MANIFEST_SQL="${BACKUP_MANIFEST_SQL:-$(dirname "$0")/backup-manifest.sql}"
mkdir -p "$OUT" && chmod 700 "$OUT"
umask 077

snap_open() {  # holds a REPEATABLE READ transaction open on fd 3 and prints its exported snapshot id
  rm -f "$OUT/.snap.fifo" "$OUT/.snap.id"
  mkfifo "$OUT/.snap.fifo" || return 1
  psql -X -At -q -v ON_ERROR_STOP=1 < "$OUT/.snap.fifo" > "$OUT/.snap.id" 2>>"$OUT/.err" &
  SNAP_PID=$!
  exec 3>"$OUT/.snap.fifo"
  printf 'begin isolation level repeatable read read only;\nselect pg_export_snapshot();\n' >&3
  i=0
  while [ ! -s "$OUT/.snap.id" ] && [ $i -lt 300 ]; do sleep 0.1; i=$((i + 1)); done
  SNAP=$(head -n 1 "$OUT/.snap.id")
  [ -n "$SNAP" ]
}

snap_close() {
  if [ -n "${SNAP_PID:-}" ]; then printf 'commit;\n' >&3 2>/dev/null; exec 3>&-; wait "$SNAP_PID" 2>/dev/null; fi
  SNAP_PID=""
  rm -f "$OUT/.snap.fifo" "$OUT/.snap.id"
}

failed() {  # failed TS STAGE
  echo "FAILED $1 $2: $(tr '\n' ' ' < "$OUT/.err" 2>/dev/null | head -c 300)" > "$OUT/STATUS"
  rm -f "$OUT/.agos_$1".*.part
  snap_close
  return 1
}

one() {
  ts=$(date -u +%Y%m%dT%H%M%SZ)
  : > "$OUT/.err"
  manifest=no
  if [ -r "$MANIFEST_SQL" ]; then
    snap_open || { failed "$ts" snapshot; return 1; }
    { printf 'begin isolation level repeatable read read only;\nset transaction snapshot %s;\n' "'$SNAP'"
      cat "$MANIFEST_SQL"; printf 'commit;\n'; } |
      psql -X -At -q -v ON_ERROR_STOP=1 > "$OUT/.agos_$ts.manifest.part" 2>>"$OUT/.err" || { failed "$ts" manifest; return 1; }
    pg_dump -Fc --no-owner --snapshot="$SNAP" -f "$OUT/.agos_$ts.dump.part" 2>>"$OUT/.err" || { failed "$ts" pg_dump; return 1; }
    snap_close
    manifest=yes
  else  # older compose that mounts only this file: the dump as before, flagged in STATUS
    pg_dump -Fc --no-owner -f "$OUT/.agos_$ts.dump.part" 2>>"$OUT/.err" || { failed "$ts" pg_dump; return 1; }
  fi
  pg_dumpall --roles-only --no-role-passwords -l "${PGDATABASE:-postgres}" > "$OUT/.agos_$ts.roles.part" 2>>"$OUT/.err" \
    || { failed "$ts" roles; return 1; }
  pg_restore --list "$OUT/.agos_$ts.dump.part" >/dev/null 2>>"$OUT/.err" || { failed "$ts" verify; return 1; }

  mv "$OUT/.agos_$ts.dump.part" "$OUT/agos_$ts.dump"
  mv "$OUT/.agos_$ts.roles.part" "$OUT/roles_$ts.sql"
  files="agos_$ts.dump roles_$ts.sql"
  if [ "$manifest" = yes ]; then mv "$OUT/.agos_$ts.manifest.part" "$OUT/manifest_$ts.tsv"; files="$files manifest_$ts.tsv"; fi
  if [ -d "$VAULT" ]; then tar -C "$VAULT" -cf "$OUT/vault_$ts.tar" . 2>/dev/null && files="$files vault_$ts.tar"; fi
  # shellcheck disable=SC2086  # $files is a list of plain names
  (cd "$OUT" && sha256sum $files > ".agos_$ts.sha256.part" && mv ".agos_$ts.sha256.part" "agos_$ts.sha256") \
    2>>"$OUT/.err" || { failed "$ts" checksum; return 1; }

  # retention: newest $KEEP sets (a set is named by its dump), every file of an older set goes with it
  ls -1t "$OUT"/agos_*.dump 2>/dev/null | tail -n +"$((KEEP + 1))" | while read -r old; do
    o=$(basename "$old" .dump); o=${o#agos_}
    rm -f "$OUT/agos_$o.dump" "$OUT/roles_$o.sql" "$OUT/manifest_$o.tsv" "$OUT/vault_$o.tar" "$OUT/agos_$o.sha256"
  done
  ls -1t "$OUT"/vault_*.tar 2>/dev/null | tail -n +"$((KEEP + 1))" | xargs -r rm -f
  size=$(wc -c < "$OUT/agos_$ts.dump")
  rows=0; if [ "$manifest" = yes ]; then rows=$(grep -c '^rows' "$OUT/manifest_$ts.tsv"); fi
  echo "OK $ts agos_$ts.dump ${size}B tables=$(pg_restore --list "$OUT/agos_$ts.dump" | grep -c ' TABLE DATA ') manifest=$manifest checked_tables=$rows sha256=agos_$ts.sha256" > "$OUT/STATUS"
  rm -f "$OUT/.err"
  cat "$OUT/STATUS"
}

publish() {  # a world-readable copy of STATUS only (no dumps) for the app's monitor
  if [ -d "$PUBLISH" ]; then cp "$OUT/STATUS" "$PUBLISH/STATUS.tmp" && chmod 644 "$PUBLISH/STATUS.tmp" && mv "$PUBLISH/STATUS.tmp" "$PUBLISH/STATUS"; fi
}

until pg_isready -q; do sleep 5; done
if [ "${1:-}" = once ]; then one; rc=$?; publish; exit $rc; fi
while :; do
  one || cat "$OUT/STATUS"
  publish
  sleep "$INTERVAL"
done
