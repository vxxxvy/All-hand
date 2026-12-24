#!/usr/bin/env bash
# Deploy the private runner (github.com/vxxxvy/All-hand-private, runner/) to the AGOS server: docs/RUNNER_DEPLOY.md.
#
#     scripts/deploy_runner.sh <path to a clone of All-hand-private> [commit] [--pin]
#
# Runs on the operator's machine (it needs read access to the private repo and the `agos-server` ssh alias). The
# server never holds a GitHub credential: the code travels as a `git archive` of one pinned commit, checked by sha256
# on arrival. Only the compose service `runner` is rebuilt and replaced (`up -d --no-deps runner`). With --pin, the
# app's AGOS_RUNNER_CONTRACT in .env is set to the new contract's sha256 (the app must then be redeployed:
# scripts/deploy.sh, which recreates it with `--no-deps`). Prints no secret.
set -euo pipefail

REPO="${1:?usage: deploy_runner.sh <All-hand-private clone> [commit] [--pin]}"
REV="${2:-origin/main}"
PIN=0
for a in "$@"; do [ "$a" = --pin ] && PIN=1; done
[ "$REV" = --pin ] && REV=origin/main
HOST="${AGOS_SSH:-agos-server}"
DIR="${AGOS_DIR:-/opt/agos-project}"

git -C "$REPO" fetch -q origin
commit="$(git -C "$REPO" rev-parse --verify "$REV^{commit}")"
tar="$(mktemp -t agos-runner-XXXXXX.tar)"
trap 'rm -f "$tar"' EXIT
git -C "$REPO" archive --format=tar "$commit" runner > "$tar"
sha="$(sha256sum "$tar" | cut -d' ' -f1)"
contract="$(git -C "$REPO" show "$commit:runner/contract.json" | sha256sum | cut -d' ' -f1)"
echo "runner $commit  archive sha256 $sha  contract $contract"

# shellcheck disable=SC2087  # the variables below are meant to expand here, on the operator's side
ssh "$HOST" "bash -s" < <(cat <<REMOTE
set -euo pipefail
cd "$DIR"
umask 077
ts=\$(date -u +%Y%m%dT%H%M%SZ)
P=(sudo docker compose -p agos)
"\${P[@]}" ps --format 'table {{.Service}}\t{{.State}}\t{{.Status}}'
db_before=\$(sudo docker inspect -f '{{.Created}}' \$("\${P[@]}" ps -q db))
cat > "runner-src.$commit.tar"
echo "$sha  runner-src.$commit.tar" | sha256sum -c -
rm -rf runner-src.new && mkdir runner-src.new
tar -xf "runner-src.$commit.tar" -C runner-src.new && rm -f "runner-src.$commit.tar"
echo "$commit" > runner-src.new/REVISION
[ -d runner-src ] && mv runner-src "backups/runner-src_prev_\$ts"
mv runner-src.new runner-src
chmod -R a+rX runner-src
"\${P[@]}" build runner
"\${P[@]}" up -d --no-deps runner
for i in \$(seq 1 45); do
  [ "\$(sudo docker inspect -f '{{.State.Health.Status}}' \$("\${P[@]}" ps -q runner))" = healthy ] && break
  sleep 2
done
[ "\$(sudo docker inspect -f '{{.State.Health.Status}}' \$("\${P[@]}" ps -q runner))" = healthy ] || { echo "runner not healthy"; exit 1; }
"\${P[@]}" logs --tail 5 runner | grep -q "contract ${contract:0:16} egress none" || { echo "runner did not start with contract ${contract:0:16} and egress none"; exit 1; }
"\${P[@]}" exec -T runner python3 - < runner-src/runner/tests/smoke_image.py
[ "\$(sudo docker inspect -f '{{.Created}}' \$("\${P[@]}" ps -q db))" = "\$db_before" ] || { echo "db was recreated"; exit 1; }
if [ "$PIN" = 1 ]; then
  install -m 600 .env "backups/env_prerunnerpin_\$ts"
  if grep -q '^AGOS_RUNNER_CONTRACT=' .env; then   # .env belongs to the deploy user (600): no sudo, keep its owner
    sed -i "s/^AGOS_RUNNER_CONTRACT=.*/AGOS_RUNNER_CONTRACT=$contract/" .env
  else
    echo "AGOS_RUNNER_CONTRACT=$contract" >> .env
  fi
  echo "pinned AGOS_RUNNER_CONTRACT=$contract in .env: redeploy the app (scripts/deploy.sh) to apply it"
fi
echo "runner deployed: REVISION \$(cat runner-src/REVISION), db not recreated"
REMOTE
) < /dev/null
