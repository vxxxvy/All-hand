#!/bin/sh
# Prove that an AGOS backup set restores into an EMPTY PostgreSQL server and equals the source, fact by fact.
#
#   restore-verify.sh <backup_dir> <ts|latest>
#
# Target server: PGHOST/PGPORT/PGUSER (a throwaway, isolated server; deploy/restore-check.sh starts one in docker
# with --network none). Steps, each one fatal on failure:
#   1. sha256sum -c agos_<ts>.sha256         every file of the set is intact (corrupt or truncated file = FAILED)
#   2. roles_<ts>.sql into the server         roles the grants refer to; only "already exists" errors are tolerated
#   3. pg_restore --create --exit-on-error   recreates the database under its original name (with its
#                                             ALTER DATABASE settings, e.g. search_path), which must NOT exist yet on
#                                             the target: this script never drops or overwrites a database
#   4. deploy/backup-manifest.sql on the copy and `diff` against manifest_<ts>.tsv (taken in the dump's snapshot):
#      extensions, schemas, roles, memberships, relations + RLS + ACLs, exact rows and content hash per table
#      (vectors included), indexes, constraints, policies, functions + ACLs, sequences. Any difference = FAILED.
# Writes a receipt (RESTORE_RECEIPT_DIR, default .) restore_<ts>_<UTC>.txt plus its .sha256; prints no secret
# (the manifest holds hashes and counts, never row content). Exit 0 only for "RESULT OK".
set -u
umask 077
DIR="${1:?usage: restore-verify.sh <backup_dir> <ts|latest>}"
WANT="${2:-latest}"
HERE="$(cd "$(dirname "$0")" && pwd)"
MANIFEST_SQL="${BACKUP_MANIFEST_SQL:-$HERE/backup-manifest.sql}"
RECEIPTS="${RESTORE_RECEIPT_DIR:-.}"
NOW=$(date -u +%Y%m%dT%H%M%SZ)

if [ "$WANT" = latest ]; then
  WANT=$(ls -1 "$DIR"/agos_*.sha256 2>/dev/null | sed -n 's#.*/agos_\([0-9]\{8\}T[0-9]\{6\}Z\)\.sha256$#\1#p' | sort | tail -n 1)
fi
echo "$WANT" | grep -Eq '^[0-9]{8}T[0-9]{6}Z$' || { echo "restore-verify: no complete backup set in $DIR" >&2; exit 2; }
mkdir -p "$RECEIPTS"
R="$RECEIPTS/restore_${WANT}_$NOW.txt"
W=$(mktemp -d)
trap 'rm -rf "$W"' EXIT

log() { printf '%s\n' "$*" >> "$R"; printf '%s\n' "$*"; }
finish() {  # finish OK|FAILED reason
  log "RESULT $1${2:+ $2}"
  (cd "$RECEIPTS" && sha256sum "$(basename "$R")" > "$(basename "$R").sha256")
  [ "$1" = OK ]; exit $?
}

: > "$R"
log "# AGOS restore verification set=$WANT at=$NOW target=${PGHOST:-local}:${PGPORT:-5432}"
log "## image: ${RESTORE_IMAGE_ID:-not recorded (run outside deploy/restore-check.sh)}"
log "## server: $(psql -X -At -d postgres -c 'show server_version' 2>&1 | head -n 1)"

# 1. integrity
[ -f "$DIR/agos_$WANT.sha256" ] || finish FAILED "no agos_$WANT.sha256 (incomplete set)"
if ! (cd "$DIR" && sha256sum -c "agos_$WANT.sha256") > "$W/sums" 2>&1; then
  sed 's/^/  /' "$W/sums" >> "$R"; finish FAILED "checksum mismatch"
fi
log "## checksums: $(grep -c ': OK$' "$W/sums") files OK"
for f in agos_$WANT.dump roles_$WANT.sql manifest_$WANT.tsv; do
  grep -q "  $f\$" "$DIR/agos_$WANT.sha256" || finish FAILED "$f is not part of the set (backup made without it)"
done

# 3a. never touch an existing database (the name comes from the dump itself)
DB=$(pg_restore --list "$DIR/agos_$WANT.dump" | sed -n 's/^;[[:space:]]*dbname: //p' | head -n 1)
[ -n "$DB" ] || finish FAILED "dump has no database name"
exists=$(psql -X -At -d postgres -c "select count(*) from pg_database where datname = '$DB'") || finish FAILED "cannot reach target"
[ "$exists" = 0 ] || finish FAILED "database $DB already exists on the target; refusing (this script never overwrites)"

# 2. roles
psql -X -q -d postgres -f "$DIR/roles_$WANT.sql" > /dev/null 2> "$W/roles.err"
bad=$(grep 'ERROR' "$W/roles.err" | grep -v 'already exists' || true)
[ -z "$bad" ] || { printf '%s\n' "$bad" | head -n 5 | sed 's/^/  /' >> "$R"; finish FAILED "roles"; }
log "## roles: applied ($(grep -c '^CREATE ROLE' "$DIR/roles_$WANT.sql") in file, $(grep -c 'already exists' "$W/roles.err") already present)"

# 3b. restore
if ! pg_restore --create --no-owner --exit-on-error -d postgres "$DIR/agos_$WANT.dump" 2> "$W/err"; then
  head -n 5 "$W/err" | sed 's/^/  /' >> "$R"; finish FAILED "pg_restore"
fi
log "## pg_restore: exit 0, $(pg_restore --list "$DIR/agos_$WANT.dump" | grep -c ' TABLE DATA ') tables of data"

# 4. compare with the manifest taken in the dump's snapshot
psql -X -At -q -v ON_ERROR_STOP=1 -d "$DB" -f "$MANIFEST_SQL" > "$W/after.tsv" 2> "$W/err" || { head -c 300 "$W/err" >> "$R"; finish FAILED "manifest on copy"; }
for k in database dbsetting extension schema role member relation index constraint policy function sequence rows; do
  log "## $k: $(grep -c "^$k	" "$DIR/manifest_$WANT.tsv") in backup, $(grep -c "^$k	" "$W/after.tsv") restored"
done
log "## rows total: $(awk -F'\t' '$1=="rows"{s+=$3} END{print s+0}' "$DIR/manifest_$WANT.tsv") in backup, $(awk -F'\t' '$1=="rows"{s+=$3} END{print s+0}' "$W/after.tsv") restored"
# unified format on purpose: GNU diff and BusyBox diff (agos-offsite, Alpine) print the same thing for -u, while
# BusyBox has no "normal" format (its default is unified, so counting "<"/">" lines reported 0). Differing facts =
# the -/+ lines after the two file headers.
if ! diff -u "$DIR/manifest_$WANT.tsv" "$W/after.tsv" > "$W/diff"; then
  head -n 20 "$W/diff" | sed 's/^/  /' >> "$R"; finish FAILED "manifest differs ($(sed 1,2d "$W/diff" | grep -c '^[-+]') lines)"
fi
log "## manifest: identical ($(wc -l < "$W/after.tsv") facts)"
finish OK
