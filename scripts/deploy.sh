#!/usr/bin/env bash
# Safe deploy of the AGOS app on the server (docs/DEPLOY.md). Run in /opt/agos-project as the deploy user:
#
#     bash app-src/scripts/deploy.sh            # deploy origin/main
#     bash app-src/scripts/deploy.sh --check    # pre-checks only, changes nothing
#
# Touches only the compose project `agos` and only its `app` service: `up -d --no-deps app` never recreates db,
# rest or any other dependency. Never prints or passes a secret: the admin check runs inside the app container.
set -euo pipefail

# bash reads a script while running it, and `git pull` below rewrites this very file: run from a private copy.
if [ -z "${AGOS_DEPLOY_COPY:-}" ]; then
  copy="$(mktemp -t agos-deploy-XXXXXX.sh)"
  cp "$0" "$copy"
  AGOS_DEPLOY_COPY="$copy" exec bash "$copy" "$@"
fi
trap 'rm -f "$AGOS_DEPLOY_COPY"' EXIT

DIR="${AGOS_DIR:-/opt/agos-project}"
cd "$DIR"
P=(sudo docker compose -p agos)
ts="$(date -u +%Y%m%dT%H%M%SZ)"
umask 077

say() { printf '%s %s\n' "$(date -u +%H:%M:%S)" "$*"; }
die() { say "STOP: $*"; exit 1; }
created() { sudo docker inspect -f '{{.Created}}' "$("${P[@]}" ps -q "$1")" 2>/dev/null || echo none; }
admin_health() {  # a field of /api/admin/health, read inside the app container with ITS OWN AGOS_ADMIN_CODE
  "${P[@]}" exec -T app python -c '
import json, os, sys, urllib.request
rq = urllib.request.Request("http://127.0.0.1:8000/api/admin/health", headers={"X-Admin-Code": os.environ["AGOS_ADMIN_CODE"]})
h = json.load(urllib.request.urlopen(rq, timeout=15))
v = h
for k in sys.argv[1].split("."):
    v = v[k]
print(v)' "$1"
}

# ---- 0. pre-check: what is running now (and the db container we must not recreate)
say "pre-check: docker compose -p agos ps"
"${P[@]}" ps --format 'table {{.Service}}\t{{.State}}\t{{.Status}}'
db_before="$(created db)"
[ "$db_before" != none ] || die "the db service is not running: this is not an app-only deploy (see DEPLOY.md, db procedure)"
say "db container created at $db_before"

# ---- 0b. the environment must be named explicitly (independent review 2026-12-29, high). An unset AGOS_ENV is now
# production in the code (app/bootstrap.py), but a deploy that relies on that is refused: the .env must say it.
envname="$( { grep -E '^AGOS_ENV=' .env 2>/dev/null || true; } | tail -1 | cut -d= -f2- | tr -d '"'"'"' \r' | tr 'A-Z' 'a-z')"
case "$envname" in
  production|prod) say "AGOS_ENV=$envname (explicit)" ;;
  "") die "AGOS_ENV is not set in $DIR/.env: add AGOS_ENV=production. If AGOS_KEY_AUTHORITY=vault-transit ran without it, add AGOS_KEY_AAD_ENV=dev too (old ciphertexts were bound to \"dev\")" ;;
  *) die "AGOS_ENV=$envname in $DIR/.env: this script deploys production only (AGOS_ENV=production)" ;;
esac

# ---- 1. no live run
live="$(admin_health runs_live)"
[ "$live" = 0 ] || die "runs_live=$live: wait until no run is live"
say "runs_live=0"
[ "${1:-}" = "--check" ] && { say "check only: nothing changed"; exit 0; }

# ---- 2. backups (mode 600)
mkdir -p backups
"${P[@]}" exec -T db pg_dump -U agos_admin -d agos -n public -n agos > "backups/agos_predeploy_$ts.sql"
[ -s "backups/agos_predeploy_$ts.sql" ] || die "pg_dump produced an empty file"
install -m 600 .env "backups/env_predeploy_$ts"
install -m 600 docker-compose.yml "backups/compose_predeploy_$ts.yml"
prev="$(git -C app-src rev-parse HEAD)"
echo "$prev" > "backups/prev_commit_$ts"
say "backups: agos_predeploy_$ts.sql ($(wc -c < "backups/agos_predeploy_$ts.sql") bytes), env, compose, prev_commit $prev"

# ---- 3. the new code
git -C app-src pull --ff-only origin main
new="$(git -C app-src rev-parse HEAD)"
say "app-src: $prev -> $new"

# ---- 4. build with the commit baked in, then replace ONLY the app container
"${P[@]}" build --build-arg "AGOS_BUILD_COMMIT=$new" --build-arg "AGOS_BUILD_TIME=$(date -u +%FT%TZ)" app
"${P[@]}" up -d --no-deps app

# ---- 5. verify
for i in $(seq 1 60); do
  curl -fsS http://127.0.0.1:8090/health >/dev/null 2>&1 && break
  sleep 2
done
curl -fsS http://127.0.0.1:8090/health | grep -q '"ok"' || die "/health is not ok (roll back: DEPLOY.md)"
db_after="$(created db)"
[ "$db_after" = "$db_before" ] || die "the db container was recreated ($db_before -> $db_after): investigate now"
got="$(admin_health build.commit)"
[ "$got" != unknown ] || die "build.commit is unknown: the image was built without AGOS_BUILD_COMMIT"
[ "$got" = "$new" ] || die "build.commit $got != deployed $new"
[ "$(admin_health environment.production)" = True ] || die "the app does not run in production mode"
[ "$(admin_health environment.explicit)" = True ] || die "AGOS_ENV did not reach the app container (env_file?)"
say "ok: /health ok, build.commit=$got, db not recreated ($db_after), backup backups/agos_predeploy_$ts.sql"
