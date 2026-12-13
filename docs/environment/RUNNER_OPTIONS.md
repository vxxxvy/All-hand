# Runner host for untrusted OSS: options and recommendation

Fixed principles (directive):
- The runner is a machine fully separate from the production server "moot". It is never the shared home server.
- Nothing has been created, rented, bought or provisioned. Each option below needs the owner's approval first.

Prices are list prices seen on 2026-12-13, excluding VAT. They must be re-checked at order time.

## Options compared

| Criterion | A. Cloud VM (e.g. Hetzner Cloud CCX33: 8 dedicated vCPU, 32 GB, 240 GB NVMe) | B. Rented dedicated bare metal (e.g. Hetzner AX42: Ryzen 7 PRO 8700GE 8C/16T, 64 GB DDR5 ECC, 2×512 GB NVMe, 1 Gbit/s) | C. Owner-bought physical machine on a separate line | D. Ephemeral CI runners only (GitHub-hosted) |
|---|---|---|---|---|
| Isolation from production | separate VM; hypervisor shared with other tenants | whole machine; no co-tenant | whole machine; physical access by the owner | GitHub's VM per job |
| Isolation of each task | containers + gVisor; per-task microVMs need nested virtualisation (UNVERIFIED for this VM type) | **KVM available on the CPU** (AMD-V listed by the reseller): one Firecracker/Kata microVM per task plus netns + proxy | same as B if the CPU has VT-x/AMD-V | one VM per job; no persistent mirror store |
| Network | provider firewall + nftables; IPv4 + IPv6 | nftables on the host; provider firewall available; 1 Gbit/s guaranteed | depends on the home/office line, which shares a NAT with other devices: weakest | GitHub-controlled; outbound is open by default |
| CPU / RAM | 8 vCPU / 32 GB | 8C/16T / 64 GB ECC | owner's choice | 4 vCPU / 16 GB per standard job |
| Storage | 240 GB (volumes extra) | 2×512 GB NVMe (RAID1 or split) | owner's choice | ephemeral |
| Backup | provider snapshots (+20%) and age offsite | age offsite (Storage Box or object storage, append-only) | owner-managed, and the hardest to make append-only | none (artefacts only) |
| Cost | €117.99/mo (hel1), billed hourly with a monthly cap ([Hetzner](https://www.hetzner.com/cloud/general-purpose/)) | €99.00/mo + €49 setup ([Hetzner AX42](https://www.hetzner.com/dedicated-rootserver/ax42/), [Hetzner line-up](https://www.hetzner.com/_resources/app/data/app/live_data_finder.md)) | capital purchase + power + line: UNVERIFIED | free tier for public repos; private repo minutes limited |
| IAM | provider account with projects and API tokens; can be separate from moot's account | provider "Robot" account; can be separate | owner only | GitHub repo permissions |
| Provider risk | price changes (CCX prices were raised in 2026, per [svpremium.dev](https://svpremium.dev/compute/hetzner-cloud/)); account suspension | the same provider risks; hardware failure is the provider's to replace | none, but the owner carries hardware failure | GitHub policy on untrusted workloads; no data residency control |
| Recovery | rebuild from image in minutes; snapshots | reinstall via rescue system; restore mirrors from offsite (tested drill: BUNDLE_BACKUP.md) | slowest; physical | nothing to recover |

## Recommendation

**Option B: one rented dedicated bare-metal host, in a provider account separate from the one hosting moot,
running one microVM per task (Firecracker or Kata).** Each microVM has its own netns. The egress proxy
(EGRESS_PROXY.md) and nftables (NETNS_NFTABLES.md) run on the host, outside the microVMs.

Reasons:
- Hardware virtualisation on a machine nobody else shares gives a kernel boundary per task. Namespaces alone do
  not stop a kernel exploit.
- The most RAM and storage for the money.
- It is fully separate from moot, and in no way the shared home server.

Before any workload, the following must pass on that host:
- the netns/proxy tests;
- Gate A measurements;
- the restore drill.

Fallback if the owner prefers no commitment: Option A, with gVisor (`runsc`) per task instead of microVMs. The
isolation claim is then weaker, and must be recorded that way in Gate B.

Option D stays what it is today: the place where the egress design is proven (CI job `egress-netns`). It is not
the place to keep mirrors or run untrusted builds with credentials.

Option C is not recommended. It needs a separate line to avoid the home network, and an append-only backup is
hardest to guarantee there.

## Owner decisions

1. Approve an option and a provider account (new, separate from moot's) and a monthly budget.
2. Who holds the provider credentials (owner only; the agent receives none until a provisioning task is approved).
3. Backup destination (append-only) and RPO/RTO (BUNDLE_BACKUP.md).
