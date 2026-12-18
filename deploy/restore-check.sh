#!/usr/bin/env bash
# Restore drill on the server, without touching production: start an EMPTY PostgreSQL in a throwaway container
# with NO network, restore a backup set into it with deploy/restore-verify.sh,
# compare it fact by fact with the set's manifest, write the receipt, remove the container.
#
#   sudo bash app-src/deploy/restore-check.sh [backup_dir] [ts|latest]      (from /opt/agos-project)
#
# Defaults: backups/db, latest complete set. Receipt: receipts/restore_<ts>_<UTC>.txt (+ .sha256).
# Touches only: one container named agos-restore-check-<pid> (removed on exit) and the receipts directory.
# The backup directory is mounted read-only. No secret is printed (the manifest holds counts and hashes).
#
# Database image: agos-pgvector, built here from deploy/pgvector/Dockerfile FROM the documented db image itself
# (pinned digest; Debian/glibc, so collation equals production; gosu rebuilt from checksummed source; docker caches it
# after the first build, which needs network).
# pgvector v1.0.0 = the version in the documented db image pgvector/pgvector:pg17 (deploy/BACKUPS.md), so the
# manifest's extversion matches. Setting RESTORE_IMAGE to another ref overrides it (the operator's explicit choice, e.g. the db image
# itself if production runs another pgvector version: a version mismatch fails the drill, by design).
# The image ID used is written into the receipt.
set -euo pipefail
cd "${AGOS_DIR:-/opt/agos-project}"
DIR="$(realpath "${1:-backups/db}")"
WANT="${2:-latest}"
NAME="agos-restore-check-$$"
SCRIPTS="$(realpath "$(dirname "$0")")"
if [ -n "${RESTORE_IMAGE:-}" ]; then
  IMAGE="$RESTORE_IMAGE"
else
  IMAGE=agos-pgvector:restore-check
  docker build -q -t "$IMAGE" -f "$SCRIPTS/pgvector/Dockerfile" "$SCRIPTS/pgvector" >/dev/null
fi
IMAGE_ID="$(docker image inspect --format '{{.Id}}' "$IMAGE")"
mkdir -p receipts
cleanup() { docker rm -f "$NAME" >/dev/null 2>&1 || true; }
trap cleanup EXIT

docker run -d --rm --name "$NAME" --network none --memory 1g --cpus 1 \
  -e POSTGRES_USER=agos_admin -e POSTGRES_DB=postgres -e POSTGRES_HOST_AUTH_METHOD=trust \
  -v "$DIR:/in:ro" -v "$SCRIPTS:/script:ro" -v "$(realpath receipts):/receipts" "$IMAGE" >/dev/null
for _ in $(seq 1 90); do
  if docker logs "$NAME" 2>&1 | grep -q 'init process complete' && docker exec "$NAME" pg_isready -q -U agos_admin; then
    break
  fi
  sleep 1
done
docker exec -e PGUSER=agos_admin -e RESTORE_RECEIPT_DIR=/receipts -e RESTORE_IMAGE_ID="$IMAGE ($IMAGE_ID)" "$NAME" sh /script/restore-verify.sh /in "$WANT"
