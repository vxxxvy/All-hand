# Egress proxy: design, enforcement and residual risk

Status: **NOT READY for import.** The proxy logic is implemented and tested (`app/egress_proxy.py`,
`tests/test_egress_proxy.py`). Enforcement at kernel level (no route except the proxy) is in the netns/nftables
PR (`deploy/netns/`, `tests/test_netns_egress.py`). Readiness requires both PRs green, both merged, and the
owner's approval (THREAT_MODEL.md gate N). Until then the mirror stays at `egress_guard: "dns-check-only"`,
which the directive classifies NOT READY.

## 1. Position in the architecture

```
worker netns (no default route, nft policy drop) ──veth──▶ egress proxy (CONNECT only) ──▶ allowlisted host:443
```

The proxy is a **Security/Policy** step of the path Orchestrator → Agent → Tool Registry → Tool Contract →
Security/Policy → Execution → Receipt → Verification. Each decision is one JSON record (allow/deny, reason, host,
vetted IP, port, time). No payload bytes are logged. The Receipt for an import run references these records.

## 2. Checks, in order (all fail closed)

| # | Check | Refusal reason |
|---|---|---|
| 1 | `CONNECT host:port HTTP/1.x`, header ≤ 8 KiB, within the handshake timeout | `not-connect`, `header-too-large`, `no-request` |
| 2 | host is a DNS name: IP literals refused in every notation (dotted, decimal, hex, octal, short `127.1`, IPv6, zone ids) | `ip-literal`, `bad-host` |
| 3 | exact host in the task allowlist; subdomains are **not** implied | `host-not-allowlisted` |
| 4 | port in the allowed ports (default 443 only) | `port-not-allowed` |
| 5 | one resolution; **every** record must be global unicast and outside the deny list (loopback, RFC1918, CGNAT, link-local, metadata `169.254.169.254`, `100.100.100.200`, `fd00:ec2::254`, multicast, reserved, documentation ranges, IPv4-mapped / NAT64 / 6to4 / Teredo carrying such v4) | `resolved-address-…` |
| 6 | connect to the vetted IP; the name is never resolved again (DNS-rebinding proof) | `upstream-failed` |
| 7 | the first client bytes are a TLS ClientHello whose single SNI equals the CONNECT host; no SNI, other SNI, duplicate extension, ECH, or non-TLS bytes are refused | `sni-mismatch`, `sni-missing`, `ech-refused`, `not-tls`, … |
| 8 | splice with an idle timeout and a byte cap | `byte-cap` |

## 3. Threat → test map (THREAT_MODEL.md)

| Threat | Test (`tests/test_egress_proxy.py` unless noted) |
|---|---|
| CONNECT authority ≠ TLS SNI | `test_sni_must_equal_the_connect_authority`, `test_sni_of_another_allowlisted_host_is_still_a_mismatch`, `test_missing_sni_is_refused`, `test_duplicate_sni_extension_is_refused`, `test_encrypted_client_hello_is_refused` |
| Domain fronting / shared hosting | SNI checks above (fronting between names is refused). Fronting via the HTTP Host header inside TLS: residual, section 5 |
| DNS rebinding | `test_dns_rebinding_cannot_change_the_connected_address`, `test_one_bad_record_among_good_ones_refuses_the_name` |
| IPv4 and IPv6 | `test_ip_literals_are_refused` (11 notations), `test_names_resolving_to_non_public_addresses_are_refused` (25 addresses), `test_dual_stack_public_records_are_allowed_and_pinned`; kernel: netns IPv6 tests |
| loopback / private / link-local / metadata | same two parametrised tests; kernel: netns direct-connection tests |
| redirects and changing destinations | `test_redirect_to_another_host_needs_its_own_allowed_connect` |
| non-TLS tunnelling (ssh over 443, plain HTTP) | `test_non_tls_payload_through_the_tunnel_is_refused`, `test_non_connect_requests_are_refused` |
| submodules / alternative channels (git://, ssh, DNS, ICMP, direct IP) | ports (`test_only_port_443`: 22, 9418, …); kernel: `tests/test_netns_egress.py` |
| unknown hosts by default | `test_unknown_host_is_refused`, `test_subdomain_of_allowlisted_host_is_not_implied` |
| fail closed | `test_upstream_failure_is_a_refusal_not_a_fallback`, `test_silent_client_times_out_closed`, `test_oversized_header_is_refused` |

Positive control: `test_allowlisted_host_with_matching_sni_is_tunnelled_to_the_vetted_ip`. Without it, a proxy
that refused everything would pass every denial test.

The tests were also checked by mutation: disabling the SNI, allowlist, port, ECH, or address checks, or changing
the pinned address, made 1 to 27 tests fail in each case (2026-12-13, local run).

## 4. Why no TLS interception

Interception would let the proxy read the Host header and stop true fronting. It would also put a CA private key on
the path of untrusted code. Every tool would have to trust it, and a proxy compromise would become a full MITM of
all traffic. The directive forbids secrets reachable from untrusted code, so interception is rejected.

## 5. Residual risks (accepted only by the owner)

1. **Host-header domain fronting** on an allowlisted shared front (a CDN) cannot be detected. Mitigations: keep
   CDN-shared fronts off the allowlist where possible; prefer source hosts (`github.com`, `codeload.github.com`)
   over generic CDN names; keep per-task allowlists minimal; apply the byte cap.
2. **Exfiltration to an allowlisted host** (e.g. pushing to a public GitHub repo of the attacker): workers get no
   credentials. Fetch-only use is enforced by the mirror (no push).
3. **Allowlisted host compromised**: out of scope for the proxy; covered by the mirror's integrity checks.
