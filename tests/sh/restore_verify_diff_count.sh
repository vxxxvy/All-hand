#!/bin/sh
# Deterministic check of deploy/restore-verify.sh's manifest comparison, with fake psql/pg_restore (no server).
#   sh tests/sh/restore_verify_diff_count.sh <path/to/restore-verify.sh>
# Runs with whatever diff is on PATH: GNU diff from pytest (tests/test_restore_verify_diff.py) and BusyBox diff inside
# agos-offsite (tests/integration/offsite_roundtrip.sh step 10). Each case states the exact receipt line expected.
set -eu
VERIFY=$(cd "$(dirname "$1")" && pwd)/$(basename "$1")
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
mkdir -p "$T/bin" "$T/set" "$T/r"
cat > "$T/bin/psql" <<'P'
#!/bin/sh
case "$*" in
  *"show server_version"*) echo "17.12 (fake)" ;;
  *"from pg_database where datname"*) echo 0 ;;
  *backup-manifest*) cat "$FAKE_AFTER" ;;
esac
exit 0
P
cat > "$T/bin/pg_restore" <<'P'
#!/bin/sh
case "$*" in
  *--list*) printf ';     dbname: agos\n1; 0 0 TABLE DATA public t1 agos_admin\n' ;;
esac
exit 0
P
chmod +x "$T/bin/psql" "$T/bin/pg_restore"
: > "$T/backup-manifest.sql"
TS=20261218T000000Z
printf 'x' > "$T/set/agos_$TS.dump"; printf 'CREATE ROLE a;\n' > "$T/set/roles_$TS.sql"
printf 'database\tagos\nrows\tpublic.a\t3\taaa\nrows\tpublic.b\t5\tbbb\nrows\tpublic.c\t7\tccc\n' > "$T/set/manifest_$TS.tsv"
(cd "$T/set" && sha256sum "agos_$TS.dump" "roles_$TS.sql" "manifest_$TS.tsv" > "agos_$TS.sha256")
fails=0
case_() {  # case_ NAME EXPECTED_RESULT_LINE  (restored manifest on stdin)
  cat > "$T/after"
  rm -f "$T/r"/*
  set +e
  PATH="$T/bin:$PATH" FAKE_AFTER="$T/after" BACKUP_MANIFEST_SQL="$T/backup-manifest.sql" RESTORE_RECEIPT_DIR="$T/r" \
    sh "$VERIFY" "$T/set" "$TS" > /dev/null 2>&1
  rc=$?
  set -e
  got=$(grep '^RESULT' "$T"/r/restore_*.txt)
  if [ "$got" = "$2" ]; then echo "PASS $1: $got (exit $rc)"; else echo "FAIL $1: got '$got', want '$2'"; fails=$((fails + 1)); fi
  case "$2" in "RESULT OK") [ "$rc" = 0 ] || { echo "FAIL $1: exit $rc"; fails=$((fails + 1)); } ;;
               *) [ "$rc" != 0 ] || { echo "FAIL $1: exit 0 on a difference"; fails=$((fails + 1)); } ;; esac
}
cp "$T/set/manifest_$TS.tsv" "$T/same"
case_ identical "RESULT OK" < "$T/same"
# inputs go through files, never a pipe: a pipe would run case_ in a subshell and lose the failure count
sed 's/\t5\tbbb$/\t5\tBBB/' "$T/same" > "$T/in"
case_ "one hash changed" "RESULT FAILED manifest differs (2 lines)" < "$T/in"
sed 's/\t5\tbbb$/\t5\tBBB/; s/\t7\tccc$/\t8\tccc/' "$T/same" > "$T/in"
case_ "two facts changed" "RESULT FAILED manifest differs (4 lines)" < "$T/in"
grep -v 'public.c' "$T/same" > "$T/in"
case_ "one fact missing" "RESULT FAILED manifest differs (1 lines)" < "$T/in"
{ cat "$T/same"; printf 'rows\tpublic.d\t1\tddd\n'; } > "$T/in"
case_ "one fact added" "RESULT FAILED manifest differs (1 lines)" < "$T/in"
# a fact whose text starts with "-" or "+" must still count once, not be mistaken for a header
{ cat "$T/same"; printf -- '-- x\n'; } > "$T/in"
case_ "fact starting with a dash" "RESULT FAILED manifest differs (1 lines)" < "$T/in"
{ printf -- '-- x\n'; cat "$T/same"; } > "$T/set/manifest_$TS.tsv"
(cd "$T/set" && sha256sum "agos_$TS.dump" "roles_$TS.sql" "manifest_$TS.tsv" > "agos_$TS.sha256")
case_ "removed fact starting with a dash" "RESULT FAILED manifest differs (1 lines)" < "$T/same"
echo "diff used: $(command -v diff) ($(diff --version 2>&1 | head -n 1 || true))"; [ -L "$(command -v diff)" ] && echo "diff -> $(readlink "$(command -v diff)")" || true
[ "$fails" -eq 0 ] && echo "ALL PASS" || { echo "$fails FAILED"; exit 1; }
