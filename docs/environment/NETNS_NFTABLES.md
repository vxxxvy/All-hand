# Worker network namespace + nftables (kernel enforcement of the egress proxy)

Status: implemented in `deploy/netns/agos-netns.sh`. It is proven only by CI job `egress-netns`
(`tests/test_netns_egress.py`) on an ephemeral GitHub runner. It is **not** applied to any persistent machine.
Applying it to the future dedicated runner host needs the owner's approval (RUNNER_OPTIONS.md).

## Layout

```
host ns:   agw-h 10.203.0.1/30 ── proxy listens 10.203.0.1:3128 (app/egress_proxy.py, unprivileged user)
              │ veth
worker ns: agw-n 10.203.0.2/30, lo; no default route; IPv6 disabled
```

## Rules (deny by default on both sides)

- Worker ns, table `inet agos`:
  - `output` has policy **drop**. It accepts `lo`, plus TCP to 10.203.0.1:3128 only.
  - `input` has policy drop. It accepts `lo`, plus established replies from :3128.
  - `forward` drops everything.
  - The `inet` family covers IPv4 and IPv6 in one table. IPv6 is also disabled with sysctl, as a second layer.
- Host, table `inet agos_host` (priority −10, before Docker's chains). The runner keeps its own policy; only the
  veth is constrained:
  - traffic arriving on `agw-h` may reach only 10.203.0.1:3128;
  - the host's SSH, DNS stub and other services are dropped;
  - nothing is forwarded in or out of `agw-h`, even when `ip_forward=1`.
- No routes except the on-link /30. Even without nftables, nothing else would be routable. nftables makes the
  refusal explicit and counted.
- Workers run as uid 65534 with all capabilities cleared and `no_new_privs`. They cannot change the rules.

## Bypass tests (CI, `tests/test_netns_egress.py`)

| Attempt | Expected |
|---|---|
| allowlisted HTTPS / git clone via proxy (positive control) | works |
| non-allowlisted host, IP literal, or SNI ≠ CONNECT through the proxy | refused by the proxy |
| direct TCP to public IPs (443, 22, 9418), metadata 169.254.169.254, Azure wireserver 168.63.129.16, host services (10.203.0.1:22/53), host DNS stub 127.0.0.53 | dropped |
| DNS over UDP to public resolvers, the host, or the stub | dropped |
| IPv6 to public, metadata v6 `fd00:ec2::254`, `::1` | dropped |
| the same as root inside the namespace | dropped (policy, not uid) |
| name resolution inside the namespace | fails (only the proxy resolves) |
| `git://`, `ssh://`, or a non-allowlisted HTTPS remote; a submodule whose URL points outside the allowlist | fails |
| `nft flush ruleset` as the worker | refused, rules intact |
| proxy stopped | no egress at all; restored when restarted |

## What this does not prove

- Behaviour on the future runner host's kernel. This must be re-run there before readiness (gate N in
  THREAT_MODEL.md).
- Isolation against kernel exploits. That is the job of the VM or microVM boundary (RUNNER_OPTIONS.md), not of a
  namespace.
