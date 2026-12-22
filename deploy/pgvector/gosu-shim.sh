#!/bin/sh
# gosu-compatible privilege drop for the PostgreSQL docker-entrypoint ("exec gosu postgres \"$BASH_SOURCE\" \"$@\"",
# its only use). Replaces the base image's Go gosu binary (go1.24.6 stdlib findings) with util-linux setpriv, so no
# Go toolchain image is needed to build agos-pgvector. Supported form: gosu USER COMMAND [ARG...]; USER is a name or
# uid in /etc/passwd; the primary group and the supplementary groups come from the account, HOME is set to its home,
# the rest of the environment is kept (as gosu does). Anything else fails closed.
set -eu
die() { echo "gosu (agos setpriv shim): $*" >&2; exit 1; }
case "${1:-}" in
    --version) echo "agos-gosu-shim 1 (util-linux setpriv)"; exit 0 ;;
    --help|-h|"") echo "usage: gosu USER COMMAND [ARG...]"; [ -n "${1:-}" ] && exit 0 || exit 1 ;;
esac
[ "$#" -ge 2 ] || die "usage: gosu USER COMMAND [ARG...]"
spec=$1; shift
case "$spec" in *:*) die "the user:group form is not supported" ;; esac
ent=$(getent passwd "$spec") || die "unknown user '$spec'"
uid=$(printf '%s' "$ent" | cut -d: -f3)
gid=$(printf '%s' "$ent" | cut -d: -f4)
HOME=$(printf '%s' "$ent" | cut -d: -f6)
export HOME
exec setpriv --reuid="$uid" --regid="$gid" --init-groups -- "$@"
