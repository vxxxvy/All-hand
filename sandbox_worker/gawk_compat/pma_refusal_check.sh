#!/bin/sh
# Owner decision (directive 2.1): inside the sandbox, GAWK_PERSIST_FILE must be refused deterministically, with a
# clear message, never a crash (SIGSEGV). The shipped binary carries gawk_patches/0001-pma-fail-closed.patch: when
# personality(ADDR_NO_RANDOMIZE) is refused (Docker's default seccomp) gawk exits 2 instead of exec'ing anyway, and a
# re-exec'd gawk exits 2 unless ASLR really is off (a caller-set GAWK_PMA_REINCARNATION does not count).
# Run in a container of the agos-sandbox image under Docker's DEFAULT seccomp profile, as an unprivileged user.
# Every way a job can hand the variable to gawk goes through the same binary code, so each is checked here.
set -u
dir=$(mktemp -d)
trap 'rm -rf "$dir"' EXIT
fails=0
MSG='persistent memory (GAWK_PERSIST_FILE) is not available here'

# expect <label> <wanted rc> <wanted stderr fragment> <command...>
expect() {
    label=$1; want_rc=$2; want_err=$3; shift 3
    "$@" > "$dir/out" 2> "$dir/err" < /dev/null
    rc=$?
    if [ "$rc" -ne "$want_rc" ] || ! grep -qF -- "$want_err" "$dir/err"; then
        echo "FAIL $label: rc=$rc (want $want_rc); stderr: $(head -c 300 "$dir/err")" >&2; fails=$((fails+1))
    else
        echo "ok   $label (rc=$rc)"
    fi
}

truncate -s 4M "$dir/h.pma"
for g in /usr/local/bin/gawk /usr/bin/gawk /usr/bin/awk awk gawk; do
    for run in 1 2 3; do   # the crash came on reuse of the heap file: repeat on the same file
        expect "$g run $run" 2 "$MSG" env GAWK_PERSIST_FILE="$dir/h.pma" "$g" 'BEGIN { print ++i }'
    done
done
expect "file that does not exist" 2 "$MSG" env GAWK_PERSIST_FILE="$dir/none.pma" gawk 'BEGIN { print 1 }'
expect "empty value" 2 "$MSG" env GAWK_PERSIST_FILE= gawk 'BEGIN { print 1 }'
expect "relative path" 2 "$MSG" sh -c "cd '$dir' && GAWK_PERSIST_FILE=h.pma gawk 'BEGIN { print 1 }'"
expect "forged GAWK_PMA_REINCARNATION" 2 "address space randomization is still on" \
    env GAWK_PMA_REINCARNATION=true GAWK_PERSIST_FILE="$dir/h.pma" gawk 'BEGIN { print 1 }'
expect "forged reincarnation, any value" 2 "address space randomization is still on" \
    env GAWK_PMA_REINCARNATION=0 GAWK_PERSIST_FILE="$dir/h.pma" gawk 'BEGIN { print 1 }'
expect "exported in a shell" 2 "$MSG" sh -c "export GAWK_PERSIST_FILE='$dir/h.pma'; gawk 'BEGIN { print 1 }'"
expect "from python subprocess" 2 "$MSG" python3 -c "
import os, subprocess, sys
r = subprocess.run(['gawk', 'BEGIN { print 1 }'], env=dict(os.environ, GAWK_PERSIST_FILE='$dir/h.pma'))
sys.exit(r.returncode)"
expect "nested: gawk system()" 2 "$MSG" gawk "BEGIN { exit system(\"GAWK_PERSIST_FILE='$dir/h.pma' gawk 'BEGIN{print 1}'\") }"
expect "script file with -f" 2 "$MSG" sh -c "printf 'BEGIN { print 1 }\n' > '$dir/p.awk'; GAWK_PERSIST_FILE='$dir/h.pma' gawk -f '$dir/p.awk'"
expect "--persist option" 2 "GAWK_PERSIST_FILE=" gawk --persist="$dir/h.pma" 'BEGIN { print 1 }'
# the heap file must be left untouched (gawk never initialised PMA on it)
if [ -n "$(tr -d '\000' < "$dir/h.pma" | head -c 1)" ]; then echo "FAIL heap file was written" >&2; fails=$((fails+1)); else echo "ok   heap file untouched"; fi

# everything else in gawk keeps working, with no PMA variable set
out=$(printf 'a b c\n' | gawk '{ print $2 }')
[ "$out" = b ] && echo "ok   plain gawk" || { echo "FAIL plain gawk: $out" >&2; fails=$((fails+1)); }
out=$(gawk -M 'BEGIN { print 2^100 }')
[ "$out" = 1267650600228229401496703205376 ] && echo "ok   gawk -M" || { echo "FAIL gawk -M: $out" >&2; fails=$((fails+1)); }
out=$(printf 'x,"y,z"\n' | gawk --csv '{ print $2 }')
[ "$out" = y,z ] && echo "ok   gawk --csv" || { echo "FAIL gawk --csv: $out" >&2; fails=$((fails+1)); }

if [ "$fails" -ne 0 ]; then echo "pma_refusal_check: $fails failure(s)" >&2; exit 1; fi
echo "pma_refusal_check: PASS"
