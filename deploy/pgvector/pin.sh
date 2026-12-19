#!/bin/sh
# agos-pin require <package>=<version> [...]
# Every listed Debian package MUST be installed at exactly <version>; missing, unreadable or any other version fails.
# Used by deploy/pgvector/Dockerfile to hold the collation-relevant packages at the production image's versions.
set -eu
die() { echo "agos-pin: $*" >&2; exit 1; }
[ "${1:-}" = require ] || die "usage: require <package>=<version> [...]"
shift
[ "$#" -ge 1 ] || die "usage: require <package>=<version> [...]"
for spec in "$@"; do
    name=${spec%%=*}; want=${spec#*=}
    [ -n "$name" ] && [ -n "$want" ] && [ "$name" != "$spec" ] || die "bad spec: '$spec'"
    status=$(dpkg-query -W -f='${db:Status-Status}' "$name" 2>/dev/null) || die "required package not installed: $name"
    [ "$status" = installed ] || die "required package not installed: $name (status '$status')"
    have=$(dpkg-query -W -f='${Version}' "$name" 2>/dev/null) || die "cannot read version of $name"
    [ "$have" = "$want" ] || die "$name is $have, required exactly $want"
    echo "agos-pin: $name $have"
done
