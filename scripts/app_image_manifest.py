#!/usr/bin/env python3
"""Which image does an archived evidence manifest name (AUDIT_24 G-H3, REVIEW_13 §4-5 (a), REVIEW_14 §3-3)?

    python3 app_image_manifest.py <manifest.json> <path of the manifest in All-hand-evidence>

prints `<commit> <image>@<digest>` and exits 0, or prints the reason on stderr and exits 1. Nothing else.

This only reads the file: it is not the proof of origin. scripts/deploy.sh gives it the bytes of
`scans/<commit>/rescan-<UTC>/manifest.json` that it read itself with git from All-hand-evidence, at a commit that
must be on the branch `evidence` (never a file an operator hands over), and then verifies the build provenance of the
digest itself with `gh attestation verify` before any `docker pull`. The fields `attestation` and `scanned` are
claims of the file and are checked only as a consistency check (REVIEW_14 §3-3: at 04829166 they were the whole
check, so a hand-written manifest naming any digest passed). Standard library only (it runs on the server with the
system python3, before any container is touched).
"""
import json
import re
import sys

REPOSITORY = "vxxxvy/All-hand"
IMAGE = "ghcr.io/vxxxvy/all-hand"
SHA40 = re.compile(r"[0-9a-f]{40}")
PATH = re.compile(r"scans/([0-9a-f]{40})/rescan-[0-9]{8}T[0-9]{6}Z/manifest\.json")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


class Refused(Exception):
    pass


def check(raw: bytes, path: str) -> tuple[str, str]:
    """(commit, image@digest) of the manifest read from `path` in All-hand-evidence; Refused otherwise."""
    pm = PATH.fullmatch(path or "")
    if not pm:
        raise Refused(f"manifest path {path!r} is not scans/<commit>/rescan-<YYYYMMDDTHHMMSSZ>/manifest.json")
    try:
        m = json.loads(raw)
    except ValueError as e:
        raise Refused(f"manifest is not JSON: {e}") from None
    if not isinstance(m, dict):
        raise Refused("manifest is not an object")
    if m.get("repository") != REPOSITORY:
        raise Refused(f"manifest repository is {m.get('repository')!r}, expected {REPOSITORY}")
    if m.get("kind") != "rescan":
        raise Refused(f"manifest kind is {m.get('kind')!r}, expected 'rescan'")
    commit = m.get("commit")
    if not isinstance(commit, str) or not SHA40.fullmatch(commit):
        raise Refused(f"manifest commit is not a full sha: {commit!r}")
    if commit != pm.group(1):
        raise Refused(f"manifest commit {commit} is not the commit of its path {path}")
    a = m.get("app_image")
    if not isinstance(a, dict):
        raise Refused("manifest has no app_image: it predates G-H3 or the scan did not resolve the CI image")
    if a.get("image") != IMAGE:
        raise Refused(f"app_image.image is {a.get('image')!r}, expected {IMAGE}")
    digest = a.get("digest")
    if not isinstance(digest, str) or not DIGEST.fullmatch(digest):
        raise Refused(f"app_image.digest is not sha256:<64 hex>: {digest!r}")
    if a.get("commit") != commit:
        raise Refused(f"app_image.commit {a.get('commit')!r} != manifest commit {commit}")
    if a.get("attestation") != "verified":
        raise Refused(f"app_image.attestation is {a.get('attestation')!r}: the provenance was not verified")
    if a.get("scanned") is not True:
        raise Refused("app_image.scanned is not true: that digest was not scanned")
    return commit, f"{IMAGE}@{digest}"


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: app_image_manifest.py <manifest.json> <path in All-hand-evidence>", file=sys.stderr)
        return 1
    try:
        raw = open(argv[0], "rb").read()
    except OSError as e:
        print(f"cannot read the manifest: {e}", file=sys.stderr)
        return 1
    try:
        commit, ref = check(raw, argv[1])
    except Refused as e:
        print(str(e), file=sys.stderr)
        return 1
    print(commit, ref)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
