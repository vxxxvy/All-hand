#!/bin/sh
# strftime_guard_check.sh GAWK ORIG_AWK PATCHED_AWK
# Deterministic check of gawk_patches/0002-strftime-race-guard.patch (docs/security/SANDBOX_GAWK.md, R17-2).
# A fake date command replays the observed race: its first call prints the next second (what date printed while
# time() still returned the previous one, run 53263183563); later calls print the true time.
#   1. original strftime.awk + racing date  -> mismatch (the CI failure, reproduced)      expected: FAIL
#   2. patched strftime.awk + racing date   -> match                                       expected: PASS
#   3. patched strftime.awk + date one day ahead on every call (a strftime that is really wrong) expected: FAIL
set -eu
GAWK=$1; ORIG=$2; PATCHED=$3
work=$(mktemp -d); trap 'rm -rf "$work"' EXIT
cat > "$work/racing_date" <<'EOS'
#!/bin/sh
c="$(dirname "$0")/count"; n=$(cat "$c" 2>/dev/null || echo 0); echo $((n + 1)) > "$c"
if [ "$n" -eq 0 ]; then date -d '+1 second'; else date; fi
EOS
cat > "$work/wrong_date" <<'EOS'
#!/bin/sh
date -d '+1 day'
EOS
chmod +x "$work/racing_date" "$work/wrong_date"
run() {  # run AWKFILE DATECMD -> 0 when strftime.ok equals the output, as gawk's checkmany.sh compares them
    rm -f "$work/count" "$work/strftime.ok" "$work/out"
    (cd "$work" && TZ=GMT0 "$GAWK" -v OUTPUT="$work/out" -v DATECMD="$2" -f "$1" 2>/dev/null)
    cmp -s "$work/strftime.ok" "$work/out"
}
# A real second boundary during a run would flip case 1 to a false "match"; wait until early in a second.
while [ "$(date +%N | cut -c1)" -ge 5 ]; do :; done
fail=0
if run "$ORIG" "$work/racing_date"; then echo "case 1 original+racing: PASS (expected FAIL)"; fail=1; else echo "case 1 original+racing: FAIL (expected)"; fi
if run "$PATCHED" "$work/racing_date"; then echo "case 2 patched+racing: PASS (expected)"; else echo "case 2 patched+racing: FAIL (expected PASS)"; fail=1; fi
if run "$PATCHED" "$work/wrong_date"; then echo "case 3 patched+wrong: PASS (expected FAIL)"; fail=1; else echo "case 3 patched+wrong: FAIL (expected)"; fi
[ "$fail" -eq 0 ] && echo "strftime guard check: PASS" || { echo "strftime guard check: FAIL"; exit 1; }
