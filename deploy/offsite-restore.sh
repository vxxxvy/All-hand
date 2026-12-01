#!/bin/sh
# Restore an AGOS backup from the off-server copy (see deploy/OFFSITE.md). Read-only on the remote.
#
#   offsite-restore.sh list                      # complete sets on the remote, newest last
#   offsite-restore.sh fetch <ts|latest> <dir>   # download, check SHA256SUMS, decrypt, check the dump is readable
#
# fetch needs the owner's age PRIVATE key: OFFSITE_AGE_IDENTITY=/path/to/agos-offsite.key (mount it only for the
# restore; it never lives on the server). Output: <dir>/agos_<ts>.dump and <dir>/vault_<ts>.tar (the vault tar is
# still encrypted with AGOS_BYOK_KEK, which the owner keeps with the age key).
#
# Optional: RESTORE_VERIFY=yes runs deploy/restore-verify.sh on the fetched set against PGHOST/PGPORT/PGUSER (an
# EMPTY throwaway server): restore under the original name + fact-by-fact comparison with the manifest. This is the
# proof that the off-server copy restores; it never overwrites an existing database.
# Optional: RESTORE_INTO_DB=<name> also runs pg_restore into that database using PGHOST/PGUSER/PGPASSWORD, then
# prints row counts per table. It refuses the production database name (RESTORE_PROD_DB, default agos) unless
# RESTORE_OWNER_APPROVED=yes, because that replaces production data.
set -u
umask 077
REMOTE="${OFFSITE_REMOTE:?set OFFSITE_REMOTE, e.g. offsite:agos-backups/agos}"
RCLONE_FLAGS="--retries ${OFFSITE_RETRIES:-3} --low-level-retries 5 --contimeout 15s --timeout 120s --log-level ERROR"
rcl() { rclone $RCLONE_FLAGS "$@"; }
die() { echo "restore: $*" >&2; exit 1; }

sets() { rcl lsf -R --files-only --include '*/SHA256SUMS' "$REMOTE" | sed -n 's#^\([0-9]\{8\}T[0-9]\{6\}Z\)/SHA256SUMS$#\1#p' | sort; }

case "${1:-}" in
  list)
    sets || die "cannot list $REMOTE"
    ;;
  fetch)
    want="${2:-latest}"; dir="${3:?usage: fetch <ts|latest> <dir>}"
    ident="${OFFSITE_AGE_IDENTITY:?set OFFSITE_AGE_IDENTITY to the owner private key file}"
    [ -r "$ident" ] || die "identity file not readable"
    if [ -n "${RESTORE_INTO_DB:-}" ] && [ "$RESTORE_INTO_DB" = "${RESTORE_PROD_DB:-agos}" ] \
       && [ "${RESTORE_OWNER_APPROVED:-}" != yes ]; then
      die "refusing to restore into production database '$RESTORE_INTO_DB' without RESTORE_OWNER_APPROVED=yes"
    fi
    if [ "$want" = latest ]; then want=$(sets | tail -n 1) || die "cannot list $REMOTE"; fi
    echo "$want" | grep -Eq '^[0-9]{8}T[0-9]{6}Z$' || die "no complete backup set found"
    enc="$dir/.enc_$want"; rm -rf "$enc"; mkdir -p "$enc"
    rcl copy "$REMOTE/$want" "$enc" || die "download failed"
    [ -f "$enc/SHA256SUMS" ] || die "set $want has no SHA256SUMS (incomplete upload)"
    (cd "$enc" && sha256sum -c SHA256SUMS >/dev/null) || die "checksum mismatch: object corrupt or truncated"
    for f in "$enc"/*.age; do
      out="$dir/$(basename "$f" .age)"
      age -d -i "$ident" -o "$out.part" "$f" || { rm -f "$out.part"; die "decrypt failed for $(basename "$f") (wrong key or damaged file)"; }
      mv "$out.part" "$out"
    done
    dump="$dir/agos_$want.dump"
    [ -f "$dump" ] || die "set $want has no database dump"
    tables=$(pg_restore --list "$dump" | grep -c ' TABLE DATA ') || die "dump not readable by pg_restore"
    if [ -f "$dir/vault_$want.tar" ]; then tar -tf "$dir/vault_$want.tar" >/dev/null || die "vault tar not readable"; fi
    rm -rf "$enc"
    if [ -f "$dir/agos_$want.sha256" ]; then
      (cd "$dir" && sha256sum -c "agos_$want.sha256" >/dev/null) || die "decrypted set does not match its own sha256 list"
    fi
    echo "OK $want dump=$dump tables=$tables"
    if [ "${RESTORE_VERIFY:-}" = yes ]; then
      sh "$(dirname "$0")/restore-verify.sh" "$dir" "$want" || die "restore verification failed (see receipt)"
    fi
    if [ -n "${RESTORE_INTO_DB:-}" ]; then
      pg_restore --clean --if-exists --no-owner --exit-on-error -d "$RESTORE_INTO_DB" "$dump" || die "pg_restore failed"
      psql -X -At -d "$RESTORE_INTO_DB" -c "select format('%I.%I', schemaname, relname) from pg_stat_user_tables order by 1" |
        while read -r t; do
          echo "rows $t $(psql -X -At -d "$RESTORE_INTO_DB" -c "select count(*) from $t")"
        done
    fi
    ;;
  *)
    sed -n '2,15p' "$0"; exit 2
    ;;
esac
