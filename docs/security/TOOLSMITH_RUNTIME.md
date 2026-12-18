# Toolsmith runtime image (agos-toolsmith)

Status: **DEFAULT in code, not verified in production**. Owner decision 2026-12-18: `app/toolsmith.py`
`DEFAULT_IMAGE = "agos-toolsmith"`, subject to the runtime compatibility tests below, and `DOCKER_FLAGS` gains
`--pull never` (a missing image fails closed; nothing named `agos-toolsmith` is ever fetched from a registry).
Before: `python:3.12-slim@sha256:5b5fe805…` was run as is. No deployed host has been shown to build or run the new
image yet (no production/staging receipt): that stays UNVERIFIED.

## Why

On integration run 49734423088 (head `c8be100`), `python:3.12-slim@sha256:5b5fe805…` has 31 blocking findings. It is
a base image (Dockerfile, sandbox_worker/Dockerfile) **and** a runtime image: the toolsmith's docker isolation runs it
as is. While that is so, its findings stay blocking under any base-image classification (VULN_POLICY.md section 3).

## What

`toolsmith_runtime/Dockerfile`, built from the repository root as built image `agos-toolsmith`
(`security/scan-targets.json` `built_images`):

- `FROM` the same `python:3.12-slim` digest (same CPython bytes, same ABI);
- Debian packages from snapshot.debian.org at `20261215T210359Z` with `apt-get upgrade`, and `deb_pin require` of the
  same security set as all-hand and agos-sandbox (`tests/test_deb_pin.py` checks the three agree);
- pip removed (a generated tool never installs anything; it runs as `python -I -`); `USER 65534:65534`.

The isolation is not changed: the toolsmith's own `DOCKER_FLAGS` (network none, read-only root, cap-drop ALL,
no-new-privileges, pids 64, memory 256m without swap, 1 CPU, uid 65534, noexec 16m /tmp, ipc none) are what the tests
use, through `toolsmith.docker_cmd()`.

## Evidence (CI job `toolsmith-runtime`, and `supply-chain` for the scan)

`tests/test_toolsmith_runtime.py`, with `AGOS_REQUIRE_TOOLSMITH_RUNTIME=1` (no silent skip):

| Check | How |
|---|---|
| Python 3.12 and ABI | interpreter sha256, `sys.version`, `SOABI`, `MULTIARCH`, cache tag and libc equal to `BASE_FACTS`, recorded from the base digest's own amd64 rootfs (the base is no longer run in CI); 19 C extensions load |
| deps | every `ALLOWED_IMPORTS` module imports; the toolsmith's real runner passes a tool and its tests; pip absent |
| network | no route (`1.1.1.1:53` refused), no DNS, only `lo` |
| limits | cgroup `memory.max` 256 MiB, `memory.swap.max` 0, `pids.max` 64, `cpu.max` 1 CPU; 400 MB allocation OOM-killed (137); thread creation stops below 64; 20 MB in /tmp fails (16m) |
| privileges | uid/gid 65534, all capability sets empty, NoNewPrivs 1, `/` read-only, `/tmp` noexec,nosuid |
| timeout and cleanup | a never-ending tool is reported `timed_out` and no container of the image is left running or stopped afterwards |

The existing `tests/test_operational_toolsmith.py::test_real_docker_isolation` also runs on `agos-toolsmith`.

## Operating the switch (host side)

1. Each host that enables docker isolation (`AGOS_TOOLSMITH_DOCKER=1`) builds the image from the deployed commit:
   `docker build -t agos-toolsmith -f toolsmith_runtime/Dockerfile .` (base pinned by digest, Debian packages by
   snapshot, `deb_pin require` fails the build on any other version). Without it, generated tools fail to run
   (`--pull never`), they never fall back to the base image.
2. Residual: a local tag is not a registry digest, so the bytes on a host are proven only by that host's build log
   and `docker image inspect` ID. Publishing to a registry and pinning by digest stays a separate owner decision
   (infrastructure). The CI scan covers the image built from the same recipe (`supply-chain`, built image
   `agos-toolsmith`).

## Finding fixed on the way (isolation cleanup, independent of the image)

CI run 49757589561 (head `2d579c5`), `test_timeout_reports_and_leaves_no_container`: after the toolsmith reported a
timeout, the tool's container was **still running** 20 s later. `_run_docker` killed only the docker client
(`app/toolsmith.py` `p.kill()`), which does not stop the container. Now each run is named `agos-tool-<random>` and a
timeout ends with `docker rm -f` of that name. The same test on the next head is the evidence.
