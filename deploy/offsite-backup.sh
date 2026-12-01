#!/bin/sh
# AGOS off-server backup (optional; off unless OFFSITE_REMOTE is set). See deploy/OFFSITE.md.
# Runs as the `offsite` compose service next to `backup` (deploy/db-backup.sh). Every OFFSITE_CHECK_S it reads the
# local backup STATUS; when a new successful dump appears it:
#   1. encrypts the set (agos_<ts>.dump, roles_<ts>.sql, manifest_<ts>.tsv, vault_<ts>.tar, agos_<ts>.sha256) with age to the owner's PUBLIC key(s) (the private key is never on
#      the server, so neither the provider nor this container can read the copies; the vault tar is also still
#      encrypted with AGOS_BYOK_KEK inside, so it is protected twice)
#   2. writes SHA256SUMS of the encrypted files, uploads the files, then SHA256SUMS last (its presence = complete set)
#   3. verifies the remote copy (default: downloads it again and compares every byte)
#   4. keeps the newest OFFSITE_KEEP complete sets on the remote, removes incomplete leftovers, and refuses to go over
#      OFFSITE_MAX_MB in total (protects the free tier)
#   5. writes STATUS (OK/FAILED/DISABLED) to $OFFSITE_STATE/STATUS and a copy to /status/OFFSITE_STATUS for the monitor
# Credentials come only from the environment (RCLONE_CONFIG_OFFSITE_*); every message is passed through redact()
# so no credential value is ever printed. Never uploads anything unencrypted.
#
# Usage: offsite-backup.sh            # service loop
#        offsite-backup.sh once       # one pass (tests, manual run)
set -u
umask 077

SRC="${OFFSITE_SRC:-/backups/db}"                 # read-only: written by db-backup.sh
STATE="${OFFSITE_STATE:-/state}"                  # read-write: work dir, marker, STATUS
PUBLISH="${OFFSITE_PUBLISH_DIR:-/status}"         # STATUS copy for the app monitor (no backups here)
REMOTE="${OFFSITE_REMOTE:-}"                      # e.g. offsite:agos-backups/agos  (rclone remote:bucket/prefix)
KEEP="${OFFSITE_KEEP:-30}"
CHECK_S="${OFFSITE_CHECK_S:-900}"
VERIFY="${OFFSITE_VERIFY:-download}"              # download | hash
MAX_MB="${OFFSITE_MAX_MB:-8000}"                  # stay well below 10 GB free tiers
RECIPIENTS="${OFFSITE_AGE_RECIPIENTS_FILE:-/config/age-recipients.txt}"
RCLONE_FLAGS="--retries ${OFFSITE_RETRIES:-3} --low-level-retries 5 --contimeout 15s --timeout 120s --log-level ERROR"

now() { date -u +%Y%m%dT%H%M%SZ; }

redact() {  # replace every credential-like env value with *** (literal match, not regex)
  awk 'BEGIN { n = 0
         for (k in ENVIRON) if (k ~ /^(RCLONE_CONFIG_|OFFSITE_SECRET|AWS_)/ && k ~ /(SECRET|KEY|PASS|TOKEN|ACCOUNT|CLIENT)/ \
                                && length(ENVIRON[k]) >= 4) s[++n] = ENVIRON[k] }
       { for (j = 1; j <= n; j++) { v = s[j]; while ((i = index($0, v)) > 0) $0 = substr($0, 1, i - 1) "***" substr($0, i + length(v)) }
         print }'
}

status() {  # status LINE...
  mkdir -p "$STATE"
  printf '%s\n' "$*" | redact | cut -c1-400 > "$STATE/STATUS.tmp" && mv "$STATE/STATUS.tmp" "$STATE/STATUS"
  if [ -d "$PUBLISH" ]; then
    cp "$STATE/STATUS" "$PUBLISH/OFFSITE_STATUS.tmp" && chmod 644 "$PUBLISH/OFFSITE_STATUS.tmp" \
      && mv "$PUBLISH/OFFSITE_STATUS.tmp" "$PUBLISH/OFFSITE_STATUS"
  fi
  cat "$STATE/STATUS"
}

fail() {  # fail STAGE ERRFILE
  status "FAILED $(now) $1: $(tr '\n' ' ' < "$2" 2>/dev/null | head -c 300)"
  return 1
}

rcl() { rclone $RCLONE_FLAGS "$@"; }   # word splitting of RCLONE_FLAGS is intended

prune() {  # keep newest $KEEP complete sets; drop incomplete sets except the current one ($1)
  cur="$1"; err="$STATE/.err"
  rcl lsf --dirs-only "$REMOTE" > "$STATE/.dirs" 2>"$err" || return 1
  rcl lsf -R --files-only --include '*/SHA256SUMS' "$REMOTE" > "$STATE/.complete" 2>"$err" || return 1
  grep -E '^[0-9]{8}T[0-9]{6}Z/$' "$STATE/.dirs" | tr -d / | sort > "$STATE/.all"
  sed -n 's#^\([0-9]\{8\}T[0-9]\{6\}Z\)/SHA256SUMS$#\1#p' "$STATE/.complete" | sort > "$STATE/.ok"
  total=$(wc -l < "$STATE/.ok")
  drop=$((total - KEEP))
  { [ "$drop" -gt 0 ] && head -n "$drop" "$STATE/.ok"
    comm -23 "$STATE/.all" "$STATE/.ok" | grep -v "^$cur\$"; } | while read -r d; do
    [ -n "$d" ] || continue
    rcl purge "$REMOTE/$d" 2>>"$err" || exit 1
    echo "pruned $d"
  done
}

one() {
  err="$STATE/.err"; mkdir -p "$STATE"
  line=$(head -n 1 "$SRC/STATUS" 2>/dev/null || true)
  set -- $line
  if [ "${1:-}" != OK ] || [ -z "${2:-}" ]; then return 0; fi        # no good local backup yet: nothing to do
  ts="$2"
  [ "$(cat "$STATE/LAST_UPLOADED" 2>/dev/null)" = "$ts" ] && return 0  # already offsite
  [ -f "$SRC/agos_$ts.dump" ] || { echo "missing $SRC/agos_$ts.dump" > "$err"; fail "source" "$err"; return 1; }
  [ -s "$RECIPIENTS" ] || { echo "no age recipients file" > "$err"; fail "config" "$err"; return 1; }

  work="$STATE/work/$ts"; rm -rf "$STATE/work"; mkdir -p "$work"
  # the whole local set: dump, roles, manifest, vault, local sha256 (older sets have only dump + vault)
  for f in "agos_$ts.dump" "roles_$ts.sql" "manifest_$ts.tsv" "vault_$ts.tar" "agos_$ts.sha256"; do
    [ -f "$SRC/$f" ] || continue
    age -R "$RECIPIENTS" -o "$work/$f.age" "$SRC/$f" 2>"$err" || { fail "encrypt" "$err"; return 1; }
  done
  (cd "$work" && sha256sum -- *.age > SHA256SUMS) 2>"$err" || { fail "checksum" "$err"; return 1; }

  rcl copy --checksum --exclude SHA256SUMS "$work" "$REMOTE/$ts" 2>"$err" || { fail "upload" "$err"; return 1; }
  rcl copyto --checksum "$work/SHA256SUMS" "$REMOTE/$ts/SHA256SUMS" 2>"$err" || { fail "upload" "$err"; return 1; }
  if [ "$VERIFY" = download ]; then
    rcl check --one-way --download "$work" "$REMOTE/$ts" 2>"$err" || { fail "verify" "$err"; return 1; }
  else
    rcl check --one-way "$work" "$REMOTE/$ts" 2>"$err" || { fail "verify" "$err"; return 1; }
  fi
  echo "$ts" > "$STATE/LAST_UPLOADED"

  prune "$ts" > "$STATE/.pruned" || { fail "prune (uploaded $ts)" "$err"; return 1; }
  sets=$(rcl lsf -R --files-only --include '*/SHA256SUMS' "$REMOTE" 2>"$err" | wc -l)
  bytes=$(rcl size --json "$REMOTE" 2>>"$err" | sed -n 's/.*"bytes":\([0-9]*\).*/\1/p')
  [ -n "$bytes" ] || { fail "size (uploaded $ts)" "$err"; return 1; }
  if [ "$bytes" -gt $((MAX_MB * 1048576)) ]; then
    echo "remote holds ${bytes}B, over OFFSITE_MAX_MB=$MAX_MB" > "$err"; fail "quota (uploaded $ts)" "$err"; return 1
  fi
  rm -rf "$STATE/work" "$err"
  status "OK $(now) uploaded=$ts sets=$sets bytes=$bytes pruned=$(wc -l < "$STATE/.pruned") verify=$VERIFY"
}

if [ -z "$REMOTE" ]; then
  status "DISABLED $(now) OFFSITE_REMOTE not set"
  [ "${1:-}" = once ] && exit 0
  while :; do sleep 86400; done
fi
if [ "${1:-}" = once ]; then one; exit $?; fi
while :; do
  one || true
  sleep "$CHECK_S"
done
