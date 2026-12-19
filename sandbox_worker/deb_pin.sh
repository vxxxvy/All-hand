#!/bin/sh
# Reproducible Debian packages for the images built here (all-hand, agos-sandbox).
#
#   deb_pin.sh sources <codename> <YYYYMMDDTHHMMSSZ>
#       Point APT at snapshot.debian.org at one fixed instant (debian + debian-security), so the same commit
#       installs the same package versions whenever it is rebuilt. Fails if the image is not <codename>.
#   deb_pin.sh require <package>=<version> [...]
#       Every listed package MUST be installed at exactly <version>. A package that is missing, that
#       dpkg-query cannot report, or that has any other version fails the build. There is no optional entry.
#
# Test hooks (tests/test_deb_pin.py): DEB_PIN_SOURCES, DEB_PIN_OS_RELEASE, DEB_PIN_LIST_DIR.
set -eu

die() { echo "deb_pin: $*" >&2; exit 1; }

sources() {
    [ "$#" -eq 2 ] || die "usage: sources <codename> <YYYYMMDDTHHMMSSZ>"
    codename=$1; ts=$2
    case "$codename" in ''|*[!a-z]*) die "bad codename: '$codename'" ;; esac
    printf '%s\n' "$ts" | grep -Eq '^[0-9]{8}T[0-9]{6}Z$' || die "bad snapshot timestamp: '$ts'"
    os_release=${DEB_PIN_OS_RELEASE:-/etc/os-release}
    have=$(sed -n 's/^VERSION_CODENAME=//p' "$os_release" | tr -d '"')
    [ "$have" = "$codename" ] || die "image is '$have', expected '$codename'"
    list_dir=${DEB_PIN_LIST_DIR:-/etc/apt}
    target=${DEB_PIN_SOURCES:-$list_dir/sources.list.d/debian.sources}
    # no other APT source may stay active: a second, moving mirror would defeat the snapshot
    [ ! -s "$list_dir/sources.list" ] || die "$list_dir/sources.list is not empty"
    for f in "$list_dir"/sources.list.d/*; do
        [ -e "$f" ] || continue
        [ "$f" = "$target" ] || die "unexpected APT source: $f"
    done
    cat > "$target" <<EOF
Types: deb
URIs: http://snapshot.debian.org/archive/debian/$ts
Suites: $codename $codename-updates
Components: main
Signed-By: /usr/share/keyrings/debian-archive-keyring.gpg
Check-Valid-Until: no

Types: deb
URIs: http://snapshot.debian.org/archive/debian-security/$ts
Suites: $codename-security
Components: main
Signed-By: /usr/share/keyrings/debian-archive-keyring.gpg
Check-Valid-Until: no
EOF
}

require() {
    [ "$#" -ge 1 ] || die "usage: require <package>=<version> [...]"
    for spec in "$@"; do
        name=${spec%%=*}; want=${spec#*=}
        [ -n "$name" ] && [ -n "$want" ] && [ "$name" != "$spec" ] || die "bad spec: '$spec'"
        status=$(dpkg-query -W -f='${db:Status-Status}' "$name" 2>/dev/null) || die "required package not installed: $name"
        [ "$status" = "installed" ] || die "required package not installed: $name (status '$status')"
        have=$(dpkg-query -W -f='${Version}' "$name" 2>/dev/null) || die "cannot read version of $name"
        [ -n "$have" ] || die "empty version for $name"
        [ "$have" = "$want" ] || die "$name is $have, required exactly $want"
        echo "deb_pin: $name $have"
    done
}

[ "$#" -ge 1 ] || die "usage: deb_pin.sh sources|require ..."
cmd=$1; shift
case "$cmd" in
    sources) sources "$@" ;;
    require) require "$@" ;;
    *) die "unknown command: $cmd" ;;
esac
