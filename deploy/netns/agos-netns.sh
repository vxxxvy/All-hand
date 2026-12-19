#!/usr/bin/env bash
# Worker network namespace whose ONLY reachable endpoint is the egress proxy (docs/environment/NETNS_NFTABLES.md).
#   sudo deploy/netns/agos-netns.sh up     create netns + veth + nftables (idempotent: tears down first)
#   sudo deploy/netns/agos-netns.sh down   remove everything it created
#   sudo deploy/netns/agos-netns.sh show   print the live ruleset of both sides
# Requires root, iproute2, nftables. Touches only objects named agos*: it never flushes the host ruleset.
set -euo pipefail
NS="${AGOS_NETNS:-agos-w}"
HOST_IF="agw-h"; NS_IF="agw-n"
HOST_IP="10.203.0.1"; NS_IP="10.203.0.2"; PREFIX=30
PROXY_PORT="${AGOS_PROXY_PORT:-3128}"

down() {
  ip netns del "$NS" 2>/dev/null || true
  ip link del "$HOST_IF" 2>/dev/null || true
  nft delete table inet agos_host 2>/dev/null || true
}

up() {
  down
  ip netns add "$NS"
  ip link add "$HOST_IF" type veth peer name "$NS_IF"
  ip link set "$NS_IF" netns "$NS"
  ip addr add "$HOST_IP/$PREFIX" dev "$HOST_IF"
  ip link set "$HOST_IF" up
  sysctl -qw "net.ipv6.conf.$HOST_IF.disable_ipv6=1"
  ip netns exec "$NS" ip addr add "$NS_IP/$PREFIX" dev "$NS_IF"
  ip netns exec "$NS" ip link set lo up
  ip netns exec "$NS" ip link set "$NS_IF" up
  # IPv6 off inside the namespace (belt), and dropped by the inet table below (braces): either alone suffices.
  ip netns exec "$NS" sysctl -qw net.ipv6.conf.all.disable_ipv6=1
  ip netns exec "$NS" sysctl -qw net.ipv6.conf.default.disable_ipv6=1
  # No default route: only 10.203.0.0/30 is on-link. Nothing else is routable even before nftables.
  ip netns exec "$NS" nft -f - <<NFT
table inet agos {
  chain output {
    type filter hook output priority 0; policy drop;
    oif "lo" accept
    meta nfproto ipv4 ip daddr $HOST_IP tcp dport $PROXY_PORT accept
    counter comment "agos: everything else leaving the worker is dropped"
  }
  chain input {
    type filter hook input priority 0; policy drop;
    iif "lo" accept
    meta nfproto ipv4 ip saddr $HOST_IP tcp sport $PROXY_PORT ct state established accept
    counter
  }
  chain forward {
    type filter hook forward priority 0; policy drop;
  }
}
NFT
  # Host side: the veth may reach the proxy port and nothing else on the host, and is never forwarded
  # (the runner may have ip_forward=1 for Docker). Priority -10 runs before Docker's own chains.
  nft -f - <<NFT
table inet agos_host {
  chain input {
    type filter hook input priority -10; policy accept;
    iifname "$HOST_IF" ip daddr $HOST_IP tcp dport $PROXY_PORT accept
    iifname "$HOST_IF" counter drop
  }
  chain forward {
    type filter hook forward priority -10; policy accept;
    iifname "$HOST_IF" counter drop
    oifname "$HOST_IF" counter drop
  }
}
NFT
}

show() {
  echo "## worker namespace $NS"; ip netns exec "$NS" ip -br addr; ip netns exec "$NS" ip route; ip netns exec "$NS" ip -6 route || true
  ip netns exec "$NS" nft list ruleset
  echo "## host table agos_host"; nft list table inet agos_host
}

[ "$(id -u)" = 0 ] || { echo "must run as root" >&2; exit 2; }
case "${1:-}" in
  up) up ;;
  down) down ;;
  show) show ;;
  *) echo "usage: $0 up|down|show" >&2; exit 2 ;;
esac
