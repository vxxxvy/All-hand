#!/usr/bin/env bash
# docker_secret_probe.sh: the real builder, not a re-implementation of .dockerignore (directive 11 B3).
# Puts secret probe files (the names of scripts/dockerfile_secret_copy_check.py PROBES) and one plain control file
# into every directory the app image copies from the root context, builds a scratch image with the same COPY lines,
# and lists the image's files. FAIL if any probe is in the image, or if the control is missing (nothing was copied).
set -euo pipefail
cd "$(dirname "$0")/.."
dirs=(app web)
mapfile -t probes < <(python3 -c 'import importlib.util as u; s = u.spec_from_file_location("c", "scripts/dockerfile_secret_copy_check.py"); m = u.module_from_spec(s); s.loader.exec_module(m); print("\n".join(m.PROBES))')
made=()
cleanup() { for f in "${made[@]}"; do rm -f "$f"; done; for d in "${dirs[@]}"; do rm -rf "$d/sub" "$d/secrets" 2>/dev/null || true; done; docker rm -f agos-secret-probe >/dev/null 2>&1 || true; docker rmi -f agos-secret-probe >/dev/null 2>&1 || true; }
trap cleanup EXIT
for d in "${dirs[@]}"; do
    [ ! -e "$d/sub" ] && [ ! -e "$d/secrets" ] || { echo "probe: $d/sub or $d/secrets exists, refusing to overwrite" >&2; exit 2; }
    for p in "${probes[@]}" zz_secret_probe_control.txt; do
        [ -e "$d/$p" ] && { echo "probe: $d/$p exists, refusing to overwrite" >&2; exit 2; }
        mkdir -p "$(dirname "$d/$p")"; echo "AGOS_SECRET_PROBE" > "$d/$p"; made+=("$d/$p")
    done
done
printf 'FROM scratch\nCOPY app ./app\nCOPY web ./web\n' | docker build -q -t agos-secret-probe -f - . >/dev/null
docker create --name agos-secret-probe agos-secret-probe /none >/dev/null
listing=$(docker export agos-secret-probe | tar -t)
fail=0
for d in "${dirs[@]}"; do
    grep -qx "$d/zz_secret_probe_control.txt" <<<"$listing" || { echo "FAIL control: $d/zz_secret_probe_control.txt not in the image"; fail=1; }
    for p in "${probes[@]}"; do
        if grep -qx "$d/$p" <<<"$listing"; then echo "FAIL probe in image: $d/$p"; fail=1; fi
    done
done
[ "$fail" -eq 0 ] && echo "docker secret probe: PASS (${#probes[@]} probes x ${#dirs[@]} dirs excluded, control copied)" \
    || { echo "docker secret probe: FAIL"; exit 1; }
