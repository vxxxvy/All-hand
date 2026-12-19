#!/bin/sh
# gawk's own test "pma" (test/Makefile.in: two runs on one persistent heap print 1 then 2), on the shipped binary.
# Run in a container of the agos-sandbox image (see the CI step). Usage: pma_check.sh [GAWK]
set -eu
gawk=${1:-/usr/local/bin/gawk}
"$gawk" --version | head -1 | grep -q 'PMA Avon' || { echo "pma_check: $gawk has no PMA support" >&2; exit 1; }
dir=$(mktemp -d)
trap 'rm -rf "$dir"' EXIT
# test/makepmafile.c: a 4 MiB sparse file
truncate -s 4M "$dir/test.pma"
out=$(cd "$dir" && for _ in 1 2; do GAWK_PERSIST_FILE=test.pma LC_ALL=C "$gawk" 'BEGIN { print ++i }' 2>&1; done)
if [ "$out" != "$(printf '1\n2')" ]; then
    echo "pma_check: FAIL, expected 1 then 2, got:" >&2; printf '%s\n' "$out" >&2; exit 1
fi
echo "pma_check: PASS ($gawk)"
