#!/usr/bin/env bash
# Full off-server backup round trip with real services in docker (no accounts, no internet storage):
#   source pgvector DB -> real deploy/db-backup.sh -> deploy/offsite-backup.sh (age + rclone) -> MinIO (S3) and sftp
#   -> list -> download -> checksum -> decrypt -> pg_restore into a throwaway pgvector DB -> row counts must match.
# Failure cases: wrong key, truncated object, network failure + recovery, retention pruning.
#
# Run:  sudo bash tests/integration/offsite_roundtrip.sh   (backup files are root-owned, mode 600, like production)
# Uses host networking (works where the docker bridge is unavailable) on ports 55432, 55433, 59000, 52222.
#
# Cross-image directions (owner decision 2026-12-18, collation compatibility): the database images are chosen with
#   SRC_PG=built|prod   source server + the real deploy/db-backup.sh (pg_dump of the same image, as in compose)
#   DST_PG=built|prod   restore target + the restore drill (deploy/restore-check.sh; with RESTORE_IMAGE set to the production ref if prod)
# built = agos-pgvector (deploy/pgvector/Dockerfile), prod = the documented production db image (deploy/BACKUPS.md).
# Default built/built. CI runs prod->built and built->prod as well (workflow offsite-backup).
set -euo pipefail
DOCKER="${DOCKER:-docker}"
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
W="$(mktemp -d /tmp/offsite-it.XXXXXX)"
P=offsite-it
MINIO_IMAGE="${MINIO_IMAGE:-pgsty/silo:RELEASE.2026-12-16T00-00-00Z-distroless@sha256:48f08ae4e9e666cd609b71261c87d339b7f7b05ca9678296f5e19f954cc03cbb}"   # Silo, the maintained pgsty MinIO fork (formerly pgsty/minio; minio/minio images are no longer published)
PG_BUILT=agos-pgvector:test   # built below from deploy/pgvector/Dockerfile (never pulled), like agos-offsite:test
PG_PROD="pgvector/pgvector:pg17@sha256:5b07d56d9dff59b4dcfa6bb385f1870c9c4a2f30389bab4444e8d361e0739061"   # deploy/BACKUPS.md
pick() { case "$1" in built) echo "$PG_BUILT" ;; prod) echo "$PG_PROD" ;; *) echo "SRC_PG/DST_PG must be built or prod, got '$1'" >&2; exit 2 ;; esac; }
SRC_PG="${SRC_PG:-built}"; DST_PG="${DST_PG:-built}"
PG_SRC="$(pick "$SRC_PG")"; PG_DST="$(pick "$DST_PG")"
RECEIPT_OUT="${RECEIPT_OUT:-}"   # if set, receipts + manifests are copied here (CI uploads them)
PASS=0; FAILN=0
ok()   { echo "PASS: $*"; PASS=$((PASS + 1)); }
bad()  { echo "FAIL: $*"; FAILN=$((FAILN + 1)); }
cleanup() {
  $DOCKER rm -f $P-src $P-dst $P-minio $P-sftp $P-backup >/dev/null 2>&1 || true
  # The built agos-offsite:test image (busybox floor applied) removes the root-owned files: no separate alpine pull.
  $DOCKER run --rm --network none -v "$W:/w" --entrypoint rm agos-offsite:test -rf /w/backups /w/state /w/status /w/out /w/receipts >/dev/null 2>&1 || true
  rm -rf "$W"
}
trap cleanup EXIT
wait_s3() {  # fail closed with the server's own output: a silent timeout here surfaced later as a CreateBucket error
  for _ in $(seq 120); do curl -fs http://127.0.0.1:59000/minio/health/ready >/dev/null && return 0; sleep 1; done
  echo "S3 server (Silo) not ready after 120 s on 127.0.0.1:59000" >&2
  $DOCKER ps -a --filter "name=$P-minio" --format '{{.Names}} {{.Status}}' >&2 || true
  $DOCKER logs --tail 50 $P-minio >&2 || true
  exit 1
}
mkdir -p "$W"/{backups,state,status,config,out,vault}
echo '{"v":1,"items":{"FAKE":"ciphertext-only-test-value"}}' > "$W/vault/vault.json"

echo "== build offsite and pgvector images"
$DOCKER build -q --network host --build-arg APK_REPO_SCHEME="${APK_REPO_SCHEME:-https}" \
  -t agos-offsite:test -f "$ROOT/deploy/offsite/Dockerfile" "$ROOT/deploy" >/dev/null
$DOCKER build -q --network host --build-arg APK_REPO_SCHEME="${APK_REPO_SCHEME:-https}" \
  -t agos-sftp-it:test -f "$ROOT/deploy/sftp-it/Dockerfile" "$ROOT/deploy/sftp-it" >/dev/null
$DOCKER build --progress=plain --network host -t $PG_BUILT -f "$ROOT/deploy/pgvector/Dockerfile" "$ROOT/deploy/pgvector" \
  > "${TMPDIR:-/tmp}/agos-pgvector.build.log" 2>&1 || { tail -n 80 "${TMPDIR:-/tmp}/agos-pgvector.build.log" >&2; exit 1; }
if [ "$SRC_PG" = prod ] || [ "$DST_PG" = prod ]; then $DOCKER pull -q "$PG_PROD" >/dev/null; fi
echo "direction: source=$SRC_PG ($PG_SRC $($DOCKER image inspect --format '{{.Id}}' "$PG_SRC"))"
echo "direction: target=$DST_PG ($PG_DST $($DOCKER image inspect --format '{{.Id}}' "$PG_DST"))"

echo "== keys (fake, test only)"
$DOCKER run --rm --network none -v "$W/config:/c" --entrypoint sh agos-offsite:test -c \
  'age-keygen -o /c/owner.key 2>/dev/null && age-keygen -y /c/owner.key > /c/age-recipients.txt && age-keygen -o /c/wrong.key 2>/dev/null; chmod 644 /c/*'
ssh-keygen -q -t ed25519 -N '' -f "$W/config/ssh_key" >/dev/null
chmod 644 "$W/config/ssh_key"

echo "== source database with data (pgvector, 6 tables incl. a vector column)"
$DOCKER run -d --name $P-src --network host -e POSTGRES_PASSWORD=fakepw -e POSTGRES_USER=agos_admin -e POSTGRES_DB=agos \
  -e PGPORT=55432 "$PG_SRC" >/dev/null
$DOCKER run -d --name $P-dst --network host -e POSTGRES_PASSWORD=fakepw -e POSTGRES_USER=agos_admin -e POSTGRES_DB=scratch \
  -e PGPORT=55433 "$PG_DST" >/dev/null
for port in 55432 55433; do
  for _ in $(seq 60); do $DOCKER exec $P-src pg_isready -q -h 127.0.0.1 -p $port && break; sleep 1; done
done
sleep 2
psrc() { $DOCKER exec -i -e PGPASSWORD=fakepw $P-src psql -X -q -v ON_ERROR_STOP=1 -h 127.0.0.1 -p 55432 -U agos_admin -d agos "$@"; }
psrc < "$ROOT/migrations/001_baseline.sql" >/dev/null
psrc < "$ROOT/migrations/002_memory_provenance.sql" >/dev/null 2>&1 || true
psrc <<'SQL' >/dev/null
create extension if not exists vector;
create table if not exists it_vectors (id serial primary key, emb vector(3), note text);
insert into it_vectors (emb, note) select array[random(), random(), random()]::vector, 'n' || g from generate_series(1, 2500) g;
create table if not exists it_requests (id bigserial primary key, body jsonb, at timestamptz default now());
insert into it_requests (body) select jsonb_build_object('k', g, 'arabic', 'طلب ' || g) from generate_series(1, 4000) g;
create table if not exists it_empty (id int);
create table if not exists it_blob (id int, b bytea);
insert into it_blob select g, decode(md5(g::text) || md5((g+1)::text), 'hex') from generate_series(1, 3000) g;
SQL
counts() {  # counts PORT DB
  $DOCKER exec -e PGPASSWORD=fakepw $P-src psql -X -At -h 127.0.0.1 -p "$1" -U agos_admin -d "$2" -c \
    "select format('%I.%I', schemaname, relname) from pg_stat_user_tables order by 1" |
  while read -r t; do [ -n "$t" ] && echo "$t $($DOCKER exec -e PGPASSWORD=fakepw $P-src psql -X -At -h 127.0.0.1 -p "$1" -U agos_admin -d "$2" -c "select count(*) from $t")"; done
}
counts 55432 agos > "$W/src_counts"
echo "source tables: $(wc -l < "$W/src_counts")"

run_backup() {  # the real deploy/db-backup.sh, as in production compose; one dump then stop
  $DOCKER rm -f $P-backup >/dev/null 2>&1 || true
  old=$(cat "$W/backups/db/STATUS" 2>/dev/null || true)
  $DOCKER run -d --name $P-backup --network host -e PGHOST=127.0.0.1 -e PGPORT=55432 -e PGUSER=agos_admin \
    -e PGPASSWORD=fakepw -e PGDATABASE=agos -e BACKUP_INTERVAL_S=3600 -e BACKUP_KEEP=14 \
    -v "$ROOT/deploy/db-backup.sh:/script/db-backup.sh:ro" -v "$ROOT/deploy/backup-manifest.sql:/script/backup-manifest.sql:ro" \
    -v "$W/backups:/backups" -v "$W/status:/status" -v "$W/vault:/vault:ro" \
    --entrypoint sh "$PG_SRC" /script/db-backup.sh >/dev/null
  for _ in $(seq 60); do
    cur=$(cat "$W/backups/db/STATUS" 2>/dev/null || true)
    [ -n "$cur" ] && [ "$cur" != "$old" ] && break; sleep 1
  done
  $DOCKER rm -f $P-backup >/dev/null
  echo "backup: $(cat "$W/backups/db/STATUS")"
  grep -q 'manifest=yes' "$W/backups/db/STATUS" || bad "backup made without manifest (compose mounts backup-manifest.sql)"
  sleep 1  # next timestamp must differ (1 s resolution)
}

echo "== MinIO + sftp servers"
$DOCKER run -d --name $P-minio --network host -e MINIO_ROOT_USER=fakeminio -e MINIO_ROOT_PASSWORD=fake-minio-secret-123 \
  "$MINIO_IMAGE" server /data --address 127.0.0.1:59000 --console-address 127.0.0.1:59001 >/dev/null
mkdir -p "$W/sftp"
printf 'Port 52222\nListenAddress 127.0.0.1\nProtocol 2\nHostKey /etc/ssh/ssh_host_ed25519_key\nUseDNS no\nPermitRootLogin no\nX11Forwarding no\nAllowTcpForwarding no\nSubsystem sftp internal-sftp\nForceCommand internal-sftp\nChrootDirectory %%h\nPasswordAuthentication no\n' > "$W/sftp/sshd_config"
$DOCKER run -d --name $P-sftp --network host -v "$W/sftp/sshd_config:/etc/ssh/sshd_config:ro" \
  -v "$W/config/ssh_key.pub:/home/agos/.ssh/keys/id.pub:ro" agos-sftp-it:test agos::1001:1001:upload >/dev/null
wait_s3
sleep 2

S3ENV=(-e OFFSITE_REMOTE=offsite:agos-backups/agos -e RCLONE_CONFIG_OFFSITE_TYPE=s3 -e RCLONE_CONFIG_OFFSITE_PROVIDER=Minio
       -e RCLONE_CONFIG_OFFSITE_ENDPOINT=http://127.0.0.1:59000 -e RCLONE_CONFIG_OFFSITE_ACCESS_KEY_ID=fakeminio
       -e RCLONE_CONFIG_OFFSITE_SECRET_ACCESS_KEY=fake-minio-secret-123 -e OFFSITE_RETRIES=1)
SFTPENV=(-e OFFSITE_REMOTE=offsite:upload/agos -e RCLONE_CONFIG_OFFSITE_TYPE=sftp -e RCLONE_CONFIG_OFFSITE_HOST=127.0.0.1
         -e RCLONE_CONFIG_OFFSITE_PORT=52222 -e RCLONE_CONFIG_OFFSITE_USER=agos -e RCLONE_CONFIG_OFFSITE_KEY_FILE=/config/ssh_key
         -e RCLONE_CONFIG_OFFSITE_SHELL_TYPE=none -e OFFSITE_RETRIES=1)
offsite() {  # offsite STATE_SUBDIR ENV... -- ARGS   (the production service image, one pass)
  local st="$1"; shift; local envs=(); while [ "$1" != -- ]; do envs+=("$1"); shift; done; shift
  mkdir -p "$W/state/$st"
  $DOCKER run --rm --network host "${envs[@]}" -v "$W/backups/db:/backups/db:ro" -v "$W/state/$st:/state" \
    -v "$W/status:/status" -v "$W/config:/config:ro" -v "$W/out:/out" agos-offsite:test "$@"
}
restore() { local envs=(); while [ "$1" != -- ]; do envs+=("$1"); shift; done; shift
  $DOCKER run --rm --network host "${envs[@]}" -v "$W/config:/config:ro" -v "$W/out:/out" \
    -e PGHOST=127.0.0.1 -e PGPORT=55433 -e PGUSER=agos_admin -e PGPASSWORD=fakepw \
    --entrypoint sh agos-offsite:test /script/offsite-restore.sh "$@"; }
$DOCKER run --rm --network host "${S3ENV[@]}" --entrypoint rclone agos-offsite:test mkdir offsite:agos-backups

echo "== 1. round trip via MinIO (S3)"
run_backup
TS1=$(awk '{print $2}' "$W/backups/db/STATUS")
if offsite s3 "${S3ENV[@]}" -- once > "$W/up.log" 2>&1 && grep -q "^OK .*uploaded=$TS1" "$W/state/s3/STATUS"; then
  ok "upload+verify to MinIO: $(cat "$W/state/s3/STATUS")"; else bad "upload to MinIO: $(cat "$W/up.log")"; fi
grep -q "uploaded=$TS1" "$W/status/OFFSITE_STATUS" && ok "OFFSITE_STATUS published for the monitor" || bad "no published status"
grep -q "fake-minio-secret-123\|fakeminio" "$W/up.log" "$W/state/s3/STATUS" && bad "credential in log" || ok "no credential in logs/status"
LIST=$(restore "${S3ENV[@]}" -- list)
[ "$LIST" = "$TS1" ] && ok "list: $LIST" || bad "list returned '$LIST'"
$DOCKER run --rm --network host "${S3ENV[@]}" --entrypoint rclone agos-offsite:test cat --count 21 "offsite:agos-backups/agos/$TS1/agos_$TS1.dump.age" > "$W/head"
[ "$(cat "$W/head")" = "age-encryption.org/v1" ] && ok "object at rest is age ciphertext" || bad "object header '$(cat "$W/head")'"
if restore "${S3ENV[@]}" -e OFFSITE_AGE_IDENTITY=/config/owner.key -e RESTORE_INTO_DB=scratch -- fetch latest /out/s3 > "$W/r.log" 2>&1; then
  ok "fetch+decrypt+pg_restore: $(head -n 1 "$W/r.log")"; else bad "restore: $(cat "$W/r.log")"; fi
counts 55433 scratch > "$W/dst_counts"
if diff "$W/src_counts" "$W/dst_counts" >/dev/null && [ -s "$W/src_counts" ]; then
  ok "row counts match in all $(wc -l < "$W/src_counts") tables ($(tr '\n' ' ' < "$W/src_counts"))"
else bad "row counts differ: $(diff "$W/src_counts" "$W/dst_counts")"; fi
cmp -s "$W/backups/db/agos_$TS1.dump" "$W/out/s3/agos_$TS1.dump" && ok "restored dump is byte-identical" || bad "dump differs"
[ -s "$W/backups/db/vault_$TS1.tar" ] && cmp -s "$W/backups/db/vault_$TS1.tar" "$W/out/s3/vault_$TS1.tar" && ok "restored vault tar is byte-identical" || bad "vault differs"

echo "== 2. wrong key"
if restore "${S3ENV[@]}" -e OFFSITE_AGE_IDENTITY=/config/wrong.key -- fetch "$TS1" /out/wrong > "$W/w.log" 2>&1; then
  bad "wrong key accepted"; else grep -q "decrypt failed" "$W/w.log" && ok "wrong key rejected" || bad "wrong key: $(cat "$W/w.log")"; fi
ls "$W/out/wrong"/agos_* >/dev/null 2>&1 && bad "plaintext left after wrong key" || ok "no output left after wrong key"

echo "== 3. truncated object in the bucket"
$DOCKER run --rm --network host "${S3ENV[@]}" -v "$W/out:/out" --entrypoint sh agos-offsite:test -c \
  "rclone copyto offsite:agos-backups/agos/$TS1/agos_$TS1.dump.age /out/full.age && head -c \$((\$(wc -c < /out/full.age) / 2)) /out/full.age > /out/cut.age \
   && rclone copyto /out/cut.age offsite:agos-backups/agos/$TS1/agos_$TS1.dump.age"
if restore "${S3ENV[@]}" -e OFFSITE_AGE_IDENTITY=/config/owner.key -- fetch "$TS1" /out/trunc > "$W/t.log" 2>&1; then
  bad "truncated object accepted"; else grep -q "checksum mismatch" "$W/t.log" && ok "truncated object rejected (checksum)" || bad "truncation: $(cat "$W/t.log")"; fi
$DOCKER run --rm --network host "${S3ENV[@]}" -v "$W/out:/out" --entrypoint sh agos-offsite:test -c \
  "cd /out && mkdir -p re && cp cut.age re/agos_$TS1.dump.age && cd re && sha256sum agos_$TS1.dump.age > SHA256SUMS \
   && rclone copyto SHA256SUMS offsite:agos-backups/agos/$TS1/SHA256SUMS"
if restore "${S3ENV[@]}" -e OFFSITE_AGE_IDENTITY=/config/owner.key -- fetch "$TS1" /out/trunc2 > "$W/t2.log" 2>&1; then
  bad "truncated object with forged SHA256SUMS accepted"; else grep -q "decrypt failed" "$W/t2.log" && ok "truncation caught by age even with forged SHA256SUMS" || bad "forged: $(cat "$W/t2.log")"; fi
$DOCKER run --rm --network host "${S3ENV[@]}" -v "$W/out:/out" --entrypoint rclone agos-offsite:test purge "offsite:agos-backups/agos/$TS1"

echo "== 4. network failure, then recovery"
$DOCKER stop $P-minio >/dev/null
run_backup
TS2=$(awk '{print $2}' "$W/backups/db/STATUS")
if offsite s3 "${S3ENV[@]}" -- once > "$W/n.log" 2>&1; then bad "upload succeeded with MinIO down"
else grep -q "^FAILED .* upload:" "$W/state/s3/STATUS" && ok "network failure reported: $(cut -c1-110 "$W/state/s3/STATUS")" || bad "net: $(cat "$W/state/s3/STATUS")"; fi
grep -q "fake-minio-secret-123" "$W/n.log" "$W/state/s3/STATUS" && bad "credential in failure log" || ok "no credential in failure output"
$DOCKER start $P-minio >/dev/null
wait_s3
offsite s3 "${S3ENV[@]}" -- once > "$W/n2.log" 2>&1 && grep -q "uploaded=$TS2" "$W/state/s3/STATUS" \
  && ok "next cycle uploads after recovery" || bad "recovery: $(cat "$W/n2.log")"

echo "== 5. retention pruning (OFFSITE_KEEP=2)"
run_backup; TS3=$(awk '{print $2}' "$W/backups/db/STATUS")
offsite s3 "${S3ENV[@]}" -e OFFSITE_KEEP=2 -- once >/dev/null 2>&1
run_backup; TS4=$(awk '{print $2}' "$W/backups/db/STATUS")
offsite s3 "${S3ENV[@]}" -e OFFSITE_KEEP=2 -- once >/dev/null 2>&1
LIST=$(restore "${S3ENV[@]}" -- list | tr '\n' ' ')
[ "$LIST" = "$TS3 $TS4 " ] && ok "remote keeps newest 2: $LIST ($(cut -c1-120 "$W/state/s3/STATUS"))" || bad "retention list '$LIST'"

echo "== 6. round trip via sftp (second machine)"
if offsite sftp "${SFTPENV[@]}" -- once > "$W/s.log" 2>&1 && grep -q "^OK .*uploaded=$TS4" "$W/state/sftp/STATUS"; then
  ok "upload+verify to sftp: $(cat "$W/state/sftp/STATUS")"; else bad "sftp upload: $(cat "$W/s.log")"; fi
$DOCKER exec -e PGPASSWORD=fakepw $P-src psql -X -q -h 127.0.0.1 -p 55433 -U agos_admin -d postgres -c 'drop database scratch' -c 'create database scratch'
if restore "${SFTPENV[@]}" -e OFFSITE_AGE_IDENTITY=/config/owner.key -e RESTORE_INTO_DB=scratch -- fetch latest /out/sftp > "$W/sr.log" 2>&1; then
  ok "sftp fetch+decrypt+pg_restore: $(head -n 1 "$W/sr.log")"; else bad "sftp restore: $(cat "$W/sr.log")"; fi
counts 55433 scratch > "$W/dst2_counts"
diff "$W/src_counts" "$W/dst2_counts" >/dev/null && ok "sftp restore row counts match" || bad "sftp counts differ"

echo "== 7. disabled by default"
mkdir -p "$W/status-off"
$DOCKER run --rm --network host -v "$W/backups/db:/backups/db:ro" -v "$W/status-off:/status" agos-offsite:test once >/dev/null
grep -q '^DISABLED' "$W/status-off/OFFSITE_STATUS" && ok "no OFFSITE_REMOTE -> DISABLED, nothing uploaded" || bad "disabled mode"

echo "== 8. restore drill: the real deploy/restore-check.sh on the target image ($DST_PG)"
if [ "$DST_PG" = prod ]; then RC_ENV=(env RESTORE_IMAGE="$PG_PROD"); RC_IMG="$PG_PROD"; else RC_ENV=(env -u RESTORE_IMAGE); RC_IMG=agos-pgvector:restore-check; fi
if AGOS_DIR="$W" "${RC_ENV[@]}" bash "$ROOT/deploy/restore-check.sh" "$W/backups/db" latest > "$W/rc.log" 2>&1 \
   && grep -q '^RESULT OK$' "$W"/receipts/restore_"$TS4"_*.txt; then
  ok "restore-check.sh: $(grep -E '^## (image|server|manifest):' "$W"/receipts/restore_"$TS4"_*.txt | tr '\n' ' ')"
else bad "restore-check.sh: $(tail -n 20 "$W/rc.log")"; fi
grep -qF "## image: $RC_IMG (sha256:" "$W"/receipts/restore_"$TS4"_*.txt \
  && ok "receipt names the drill image and its ID" || bad "receipt has no image ID"
(cd "$W/receipts" && sha256sum -c restore_"$TS4"_*.txt.sha256 >/dev/null) && ok "receipt checksum verifies" || bad "receipt checksum"

echo "== 9. row hashes: every table restored on the target ($DST_PG) equals the backup's manifest (source $SRC_PG)"
# step 6 restored set $TS4 into scratch on the target server; run the unchanged deploy/backup-manifest.sql there
$DOCKER exec -i -e PGPASSWORD=fakepw $P-dst psql -X -At -q -v ON_ERROR_STOP=1 -h 127.0.0.1 -p 55433 -U agos_admin -d scratch \
  < "$ROOT/deploy/backup-manifest.sql" > "$W/dst_manifest.tsv"
grep $'^rows\t' "$W/backups/db/manifest_$TS4.tsv" > "$W/rows_src"; grep $'^rows\t' "$W/dst_manifest.tsv" > "$W/rows_dst"
for t in public.it_blob public.it_requests public.it_vectors; do
  s=$(grep -F $'rows\t'"$t"$'\t' "$W/rows_src" | cut -f3,4); d=$(grep -F $'rows\t'"$t"$'\t' "$W/rows_dst" | cut -f3,4)
  if [ -n "$s" ] && [ "$s" = "$d" ]; then ok "row hash $t: source $s = restored $d"; else bad "row hash $t: source '$s' restored '$d'"; fi
done
if [ -s "$W/rows_src" ] && diff -u "$W/rows_src" "$W/rows_dst" > "$W/rows.diff"; then
  ok "row count + hash identical in all $(wc -l < "$W/rows_src") tables"
else bad "row hashes differ: $(head -n 20 "$W/rows.diff")"; fi
echo "== 10. restore-verify counts manifest differences with BusyBox diff (agos-offsite runs it via RESTORE_VERIFY=yes)"
if $DOCKER run --rm --network none -v "$ROOT/tests/sh:/t:ro" --entrypoint sh agos-offsite:test \
     /t/restore_verify_diff_count.sh /script/restore-verify.sh > "$W/rvd.log" 2>&1 \
   && grep -q '^ALL PASS$' "$W/rvd.log" && grep -q 'diff -> /bin/busybox' "$W/rvd.log"; then
  ok "intentional differences counted exactly under busybox diff ($(grep -c '^PASS' "$W/rvd.log") cases)"
else bad "restore-verify diff count under busybox: $(cat "$W/rvd.log")"; fi

if [ -n "$RECEIPT_OUT" ]; then
  mkdir -p "$RECEIPT_OUT"; cp "$W"/receipts/* "$W/backups/db/manifest_$TS4.tsv" "$W/dst_manifest.tsv" "$W/rc.log" "$RECEIPT_OUT"/ 2>/dev/null || true
fi

echo "RESULT: $PASS passed, $FAILN failed"
[ "$FAILN" -eq 0 ]
