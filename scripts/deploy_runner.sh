#!/usr/bin/env bash
# Deploy the private runner (github.com/vxxxvy/All-hand-private, runner/) to the AGOS server: docs/RUNNER_DEPLOY.md.
#
#     scripts/deploy_runner.sh <path to a clone of All-hand-private> [commit] [--pin] [--owner-override]
#
# Runs on the operator's machine (it needs read access to the private repo and the `agos-server` ssh alias). The
# server never holds a GitHub credential: the code travels as a `git archive` of one pinned commit, checked by sha256
# on arrival. Only the compose service `runner` is rebuilt and replaced (`up -d --no-deps runner`). With --pin, the
# app's AGOS_RUNNER_CONTRACT in .env is set to the new contract's sha256 (the app must then be redeployed:
# scripts/deploy.sh, which recreates it with `--no-deps`). Prints no secret.
set -euo pipefail

USAGE="usage: deploy_runner.sh <All-hand-private clone> [commit] [--pin] [--owner-override]"
PIN=0
OVERRIDE=0
pos=()
for a in "$@"; do
  case "$a" in
    --pin) PIN=1 ;;
    --owner-override) OVERRIDE=1 ;;
    -*) echo "unknown option $a; $USAGE" >&2; exit 2 ;;
    *) pos+=("$a") ;;
  esac
done
[ "${#pos[@]}" -ge 1 ] && [ "${#pos[@]}" -le 2 ] || { echo "$USAGE" >&2; exit 2; }
REPO="${pos[0]}"
REV="${pos[1]:-origin/main}"
HOST="${AGOS_SSH:-agos-server}"
DIR="${AGOS_DIR:-/opt/agos-project}"

git -C "$REPO" fetch -q origin
commit="$(git -C "$REPO" rev-parse --verify "$REV^{commit}")"

# The private repository has no branch protection (GitHub Free): a commit is deployed only if it came from a merged
# pull request approved, on its final head, by an account other than its author, and the latest `test` CI run on it
# passed (AUDIT_24 G-M6). The approving account must be listed in REVIEWERS on All-hand main (REVIEW_14 §3-4; the rules
# and their reasons: scripts/runner_deploy_gate.py).
# Skipping the gate takes both AGOS_DEPLOY_UNREVIEWED=1 and --owner-override, and the server's backups/ gets one line
# (UTC time, operator, commit) before anything else is done there; if that line cannot be written, nothing is deployed.
PRIV="${AGOS_RUNNER_REPO:-vxxxvy/All-hand-private}"
UNREVIEWED=0
if [ "${AGOS_DEPLOY_UNREVIEWED:-0}" = 1 ] || [ "$OVERRIDE" = 1 ]; then
  [ "${AGOS_DEPLOY_UNREVIEWED:-0}" = 1 ] && [ "$OVERRIDE" = 1 ] || {
    echo "an unreviewed deploy needs both AGOS_DEPLOY_UNREVIEWED=1 and --owner-override (owner only); refusing to deploy" >&2
    exit 1; }
  UNREVIEWED=1
  OPERATOR="$(id -un 2>/dev/null || echo unknown)@$(hostname 2>/dev/null || echo unknown)"
  case "$OPERATOR" in *[!A-Za-z0-9@._-]*) OPERATOR=unknown ;; esac
  echo "UNREVIEWED runner deploy of $commit by $OPERATOR (--owner-override): the review gate is skipped" >&2
else
  command -v gh >/dev/null || { echo "gh is needed to check the commit (or AGOS_DEPLOY_UNREVIEWED=1 with --owner-override, owner only)"; exit 1; }
  python3 "$(dirname "$0")/runner_deploy_gate.py" "$PRIV" "$commit" || exit 1
fi
tar="$(mktemp -t agos-runner-XXXXXX.tar)"
trap 'rm -f "$tar"' EXIT
git -C "$REPO" archive --format=tar "$commit" runner > "$tar"
sha="$(sha256sum "$tar" | cut -d' ' -f1)"
contract="$(git -C "$REPO" show "$commit:runner/contract.json" | sha256sum | cut -d' ' -f1)"
echo "runner $commit  archive sha256 $sha  contract $contract"

# The archive travels on its own connection first. It used to be read by `cat` from the same stdin as the script
# (`bash -s`), which swallowed the rest of the script instead of the archive (review 2026-12-29, deploy).
ssh "$HOST" "umask 077 && cat > '$DIR/runner-src.$commit.tar'" < "$tar"

# The remote script is ssh's only stdin. Until REVIEW_14 this line ended in "< /dev/null", a later redirection that
# replaced the script: the server ran an empty `bash -s` and exited 0, so none of the checks below ever ran.
# shellcheck disable=SC2087  # the variables below are meant to expand here, on the operator's side
ssh "$HOST" "bash -s" < <(cat <<REMOTE
set -euo pipefail
cd "$DIR"
umask 077
ts=\$(date -u +%Y%m%dT%H%M%SZ)
if [ "$UNREVIEWED" = 1 ]; then
  mkdir -p backups
  printf '%s unreviewed-runner-deploy commit=%s operator=%s flag=--owner-override\\n' "\$ts" "$commit" "${OPERATOR:-unknown}" \\
    >> backups/unreviewed_deploys.log
fi
P=(sudo docker compose -p agos)
"\${P[@]}" ps --format 'table {{.Service}}\t{{.State}}\t{{.Status}}'
db_before=\$(sudo docker inspect -f '{{.Created}}' \$("\${P[@]}" ps -q db))
echo "$sha  runner-src.$commit.tar" | sha256sum -c -
rm -rf runner-src.new && mkdir runner-src.new
tar -xf "runner-src.$commit.tar" -C runner-src.new && rm -f "runner-src.$commit.tar"
echo "$commit" > runner-src.new/REVISION
[ -d runner-src ] && mv runner-src "backups/runner-src_prev_\$ts"
mv runner-src.new runner-src
chmod -R a+rX runner-src
# the runner service is defined by the private repository's runner/compose.runner.yml (audit 2026-12-27 M-6), merged
# over the main compose file; the effective service must have the per-job-uid capabilities and start as root, or no deploy
# the server's main compose file: docker-compose.yml on the AGOS server (compose.yaml accepted too)
base=docker-compose.yml; [ -f "\$base" ] || base=compose.yaml
[ -f "\$base" ] || { echo "no docker-compose.yml or compose.yaml in $DIR"; exit 1; }
P=(sudo docker compose -p agos -f "\$base" -f runner-src/runner/compose.runner.yml)
cfg="\$("\${P[@]}" config --format json)"
python3 - "\$cfg" <<'PY' || { echo "the effective runner service does not match runner/compose.runner.yml"; exit 1; }
import json, sys
r = json.loads(sys.argv[1])["services"]["runner"]
caps = set(r.get("cap_add") or [])
assert str(r.get("user")) == "0", "user"
assert caps == {"SETUID", "SETGID", "KILL"}, sorted(caps)
assert "ALL" in (r.get("cap_drop") or []), "cap_drop"
assert r.get("read_only") is True, "read_only"
assert any("no-new-privileges" in x for x in r.get("security_opt") or []), "no-new-privileges"
assert list(r.get("networks") or {}) == ["agos_runner_net"], "networks"
assert not r.get("env_file"), "env_file"
# adversarial audit 2026-12-29 H-3: /tmp and /dev/shm are the runner's (0711), never a directory jobs share
tm = {t.split(":", 1)[0]: t for t in (r.get("tmpfs") or [])}
for d in ("/tmp", "/dev/shm"):
    assert d in tm and "mode=0711" in tm[d] and "uid=10001" in tm[d], "tmpfs " + d
PY
"\${P[@]}" build runner
"\${P[@]}" up -d --no-deps runner
for i in \$(seq 1 45); do
  [ "\$(sudo docker inspect -f '{{.State.Health.Status}}' \$("\${P[@]}" ps -q runner))" = healthy ] && break
  sleep 2
done
[ "\$(sudo docker inspect -f '{{.State.Health.Status}}' \$("\${P[@]}" ps -q runner))" = healthy ] || { echo "runner not healthy"; exit 1; }
# captured, then matched: "cmd | grep -q" can exit 141 under pipefail, and "! cmd | grep" is exempt from set -e
logs="\$("\${P[@]}" logs --tail 20 runner 2>&1)"
grep -qF "contract ${contract:0:16} egress none" <<<"\$logs" || { echo "runner did not start with contract ${contract:0:16} and egress none"; exit 1; }
grep -qF "key: file, then uid 10001; uid 10001; seccomp on; reaper on; job uids 20000-20015" <<<"\$logs" || { echo "runner key is not a root-only file, seccomp/reaper is off, or jobs do not get their own uids (docs/PRIVATE_RUNNER.md, Deployment)"; exit 1; }
envs="\$("\${P[@]}" exec -T runner env)"
if grep -q 'RUNNER_KEY=' <<<"\$envs"; then echo "the runner key is in the container environment"; exit 1; fi
smoke="\$("\${P[@]}" exec -T -u 0 runner python3 - < runner-src/runner/tests/smoke_image.py)"
printf '%s\\n' "\$smoke"
grep -qF "hardening smoke ok" <<<"\$smoke" || { echo "smoke_image.py did not finish"; exit 1; }
grep -qF "isolation smoke ok" <<<"\$smoke" || { echo "smoke_image.py did not prove job isolation (signals, /tmp)"; exit 1; }
[ "\$(sudo docker inspect -f '{{.Created}}' \$("\${P[@]}" ps -q db))" = "\$db_before" ] || { echo "db was recreated"; exit 1; }
if [ "$PIN" = 1 ]; then
  install -m 600 .env "backups/env_prerunnerpin_\$ts"
  if grep -q '^AGOS_RUNNER_CONTRACT=' .env; then   # .env belongs to the deploy user (600): no sudo, keep its owner
    sed -i "s/^AGOS_RUNNER_CONTRACT=.*/AGOS_RUNNER_CONTRACT=$contract/" .env
  else
    echo "AGOS_RUNNER_CONTRACT=$contract" >> .env
  fi
  # review 2026-12-29 M-5: the code sha comes from the deployed runner itself (it depends on the server's arch)
  code="\$(grep -oE 'agos-runner code [0-9a-f]{64}' <<<"\$logs" | tail -1 | awk '{print \$3}')"
  [ -n "\$code" ] || { echo "the runner did not log its code sha (agos-runner code ...)"; exit 1; }
  if grep -q '^AGOS_RUNNER_CODE=' .env; then
    sed -i "s/^AGOS_RUNNER_CODE=.*/AGOS_RUNNER_CODE=\$code/" .env
  else
    echo "AGOS_RUNNER_CODE=\$code" >> .env
  fi
  echo "pinned AGOS_RUNNER_CONTRACT=$contract and AGOS_RUNNER_CODE=\$code in .env: redeploy the app (scripts/deploy.sh) to apply it"
fi
echo "runner deployed: REVISION \$(cat runner-src/REVISION), db not recreated"
REMOTE
)
