#!/usr/bin/env bash
# Safe deploy of the AGOS app on the server (docs/DEPLOY.md). Run in /opt/agos-project as the deploy user:
#
#     bash app-src/scripts/deploy.sh --evidence-commit E --manifest-path P            # deploy the image P names
#     bash app-src/scripts/deploy.sh --evidence-commit E --manifest-path P --check    # checks only, changes nothing
#     bash app-src/scripts/deploy.sh --check                                          # pre-checks without a manifest
#
# AUDIT_24 G-H3 (REVIEW_13 §4-5 option a, REVIEW_14 §3-3): the server never builds the app image. It pulls the image
# ci.yml (job app-image) built from a main commit and pushed to GHCR, by the digest an archived evidence manifest names.
# The manifest is read by this script with git from the All-hand-evidence clone ($AGOS_EVIDENCE_DIR, default
# evidence/ next to .env): P = scans/<commit>/rescan-<UTC>/manifest.json at the commit E, and E must be on
# origin/evidence; an operator-supplied file is not accepted. Then, before any `docker pull`, the script verifies the
# digest's build provenance itself: `gh attestation verify oci://<image>@<digest>` signed by this repository's ci.yml
# for refs/heads/main and that very commit (--source-digest). The manifest's own `attestation`/`scanned` fields are
# claims and are not trusted for that (docs/ops/IMAGE_BY_DIGEST.md). The compose
# file must run `image: ${AGOS_APP_IMAGE:?...}` with no `build:` (template: All-hand-private,
# deploy/docker-compose.production.yml); the pinned reference is kept in app-image.env (docs/ops/IMAGE_BY_DIGEST.md).
#
# Touches only the compose project `agos` and only its `app` service: `up -d --no-deps app` never recreates db,
# rest or any other dependency. Never prints or passes a secret: the admin check runs inside the app container.
set -euo pipefail

# bash reads a script while running it, and `git checkout` below rewrites this very file: run from a private copy.
if [ -z "${AGOS_DEPLOY_COPY:-}" ]; then
  copy="$(mktemp -t agos-deploy-XXXXXX.sh)"
  cp "$0" "$copy"
  AGOS_DEPLOY_COPY="$copy" exec bash "$copy" "$@"
fi
img_env=""; mfile=""
trap 'rm -f "$AGOS_DEPLOY_COPY" ${img_env:+"$img_env"} ${mfile:+"$mfile"}' EXIT

DIR="${AGOS_DIR:-/opt/agos-project}"
cd "$DIR"
# The app's image reference comes from app-image.env, next to .env. With --env-file, compose reads only the files
# given (a later one wins), so every compose call names .env too; the new pin is added once the manifest is accepted.
P=(sudo docker compose -p agos --env-file .env)
[ ! -e app-image.env ] || P+=(--env-file app-image.env)
ts="$(date -u +%Y%m%dT%H%M%SZ)"
umask 077

say() { printf '%s %s\n' "$(date -u +%H:%M:%S)" "$*"; }
die() { say "STOP: $*"; exit 1; }

check_only=0; ev_commit=""; mpath=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    --check) check_only=1 ;;
    --evidence-commit) [ "$#" -ge 2 ] || die "--evidence-commit needs a sha"; ev_commit="$2"; shift ;;
    --manifest-path) [ "$#" -ge 2 ] || die "--manifest-path needs a path"; mpath="$2"; shift ;;
    *) die "unknown argument: $1" ;;
  esac
  shift
done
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

# ---- 0a. the image: the one CI built, named by an archived evidence manifest (AUDIT_24 G-H3). First, so every
# compose call below sees the pin. A deploy without a manifest is refused; --check without one skips this step only.
new=""; ref=""
if [ -n "$ev_commit$mpath" ] || [ "$check_only" = 0 ]; then
  [ -n "$ev_commit" ] && [ -n "$mpath" ] \
    || die "a deploy needs --evidence-commit <sha> --manifest-path scans/<commit>/rescan-<UTC>/manifest.json (docs/ops/IMAGE_BY_DIGEST.md): the server does not build the app image"
  [[ "$ev_commit" =~ ^[0-9a-f]{40}$ ]] || die "--evidence-commit must be a full 40-character sha"
  [[ "$mpath" =~ ^scans/[0-9a-f]{40}/rescan-[0-9]{8}T[0-9]{6}Z/manifest\.json$ ]] \
    || die "--manifest-path must be scans/<commit>/rescan-<YYYYMMDDTHHMMSSZ>/manifest.json"
  command -v python3 > /dev/null || die "python3 is needed to read the manifest"
  command -v gh > /dev/null || die "gh is needed to verify the image provenance (gh attestation verify)"
  EV="${AGOS_EVIDENCE_DIR:-$DIR/evidence}"
  [ -d "$EV/.git" ] || die "$EV is not a git clone of All-hand-evidence (docs/ops/IMAGE_BY_DIGEST.md)"
  url="$(git -C "$EV" remote get-url origin)" || die "$EV has no origin"
  case "$url" in
    *[:/]vxxxvy/All-hand-evidence|*[:/]vxxxvy/All-hand-evidence.git) ;;
    *) die "$EV is a clone of $url, not vxxxvy/All-hand-evidence" ;;
  esac
  git -C "$EV" fetch -q origin evidence || die "cannot fetch the branch evidence of All-hand-evidence"
  git -C "$EV" merge-base --is-ancestor "$ev_commit" origin/evidence \
    || die "evidence commit $ev_commit is not on the branch evidence of All-hand-evidence"
  mfile="$(mktemp -t agos-manifest-XXXXXX.json)"
  git -C "$EV" show "$ev_commit:$mpath" > "$mfile" || die "$mpath is not in All-hand-evidence at $ev_commit"
  pin="$(python3 "$DIR/app-src/scripts/app_image_manifest.py" "$mfile" "$mpath")" || die "the manifest is refused (reason above)"
  new="${pin%% *}"; ref="${pin#* }"
  say "manifest: All-hand-evidence@$ev_commit:$mpath: commit $new, image $ref"
  # REVIEW_14 §3-3 item 1: the provenance of this digest, verified here (not the manifest's claim), before any pull
  gh attestation verify "oci://$ref" --repo vxxxvy/All-hand \
    --signer-workflow vxxxvy/All-hand/.github/workflows/ci.yml --source-ref refs/heads/main \
    --source-digest "$new" --deny-self-hosted-runners > /dev/null \
    || die "gh attestation verify refused $ref: not built and signed by ci.yml on main for $new"
  say "provenance: $ref signed by vxxxvy/All-hand/.github/workflows/ci.yml, refs/heads/main, commit $new"
  img_env="$(mktemp -t agos-app-image-XXXXXX.env)"
  printf 'AGOS_APP_IMAGE=%s\n' "$ref" > "$img_env"
  P+=(--env-file "$img_env")
  cfg="$("${P[@]}" config --format json)" \
    || die "docker compose config failed with AGOS_APP_IMAGE=$ref"
  printf '%s' "$cfg" | python3 -c '
import json, sys
app = json.load(sys.stdin)["services"]["app"]
if "build" in app:
    sys.exit("docker-compose.yml builds the app on the server: use All-hand-private deploy/docker-compose.production.yml")
if app.get("image") != sys.argv[1]:
    sys.exit("the app service runs %r, not %s: it must be image: ${AGOS_APP_IMAGE:?...}" % (app.get("image"), sys.argv[1]))
if app.get("pull_policy") not in (None, "never", "missing"):
    sys.exit("pull_policy %r could replace the pinned image" % app.get("pull_policy"))
' "$ref" || die "the compose file does not run the pinned image (reason above)"
  say "compose: app runs $ref, no build"
fi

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
[ "$check_only" = 1 ] && { say "check only: nothing changed"; exit 0; }

# ---- 2. backups (mode 600)
mkdir -p backups
"${P[@]}" exec -T db pg_dump -U agos_admin -d agos -n public -n agos > "backups/agos_predeploy_$ts.sql"
[ -s "backups/agos_predeploy_$ts.sql" ] || die "pg_dump produced an empty file"
install -m 600 .env "backups/env_predeploy_$ts"
install -m 600 docker-compose.yml "backups/compose_predeploy_$ts.yml"
[ ! -e app-image.env ] || install -m 600 app-image.env "backups/app-image_predeploy_$ts.env"
prev="$(git -C app-src rev-parse HEAD)"
echo "$prev" > "backups/prev_commit_$ts"
say "backups: agos_predeploy_$ts.sql ($(wc -c < "backups/agos_predeploy_$ts.sql") bytes), env, compose, prev_commit $prev"

# ---- 3. the code of the manifest's commit, which must be on main
git -C app-src fetch -q origin main
git -C app-src merge-base --is-ancestor "$new" origin/main || die "commit $new is not on origin/main"
git -C app-src checkout -q --detach "$new"
say "app-src: $prev -> $new"

# ---- 4. pull the CI image by digest, check it is that commit, then replace ONLY the app container
sudo docker pull -q "$ref"
rev="$(sudo docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$ref")"
[ "$rev" = "$new" ] || die "image $ref is labelled revision $rev, not $new"
sudo docker image inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$ref" | grep -qx "AGOS_BUILD_COMMIT=$new" \
  || die "image $ref does not carry AGOS_BUILD_COMMIT=$new"
install -m 644 "$img_env" app-image.env
"${P[@]}" up -d --no-deps --pull never app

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
run="$(sudo docker inspect -f '{{.Image}}' "$("${P[@]}" ps -q app)")"
want="$(sudo docker image inspect -f '{{.Id}}' "$ref")"
[ "$run" = "$want" ] || die "the app container runs image $run, not $ref ($want)"
[ "$(admin_health environment.production)" = True ] || die "the app does not run in production mode"
[ "$(admin_health environment.explicit)" = True ] || die "AGOS_ENV did not reach the app container (env_file?)"
say "ok: /health ok, build.commit=$got, image $ref, db not recreated ($db_after), backup backups/agos_predeploy_$ts.sql"
