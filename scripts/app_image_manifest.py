#!/usr/bin/env python3
"""Which image may production run? The one an archived evidence manifest names (AUDIT_24 G-H3, REVIEW_13 §4-5 (a)).

    python3 app_image_manifest.py <manifest.json> <sha256 of manifest.json>

prints `<commit> <image>@<digest>` and exits 0, or prints the reason on stderr and exits 1. Nothing else.

The manifest is `scans/<commit>/rescan-<UTC>/manifest.json` of the private evidence archive (All-hand-evidence,
branch `evidence`), written by All-hand-private's evidence-scan after it resolved ghcr.io/vxxxvy/all-hand:sha-<commit>
to a digest, verified that digest's build provenance (signed by this repository's ci.yml, job app-image-attest, for
that commit on refs/heads/main) and scanned that exact digest. The sha256 is the one that run printed
(«manifest sha256: ...»): it binds the file on the server to the archived one. Standard library only (it runs on the
server with the system python3, before any container is touched).
"""
import hashlib
import json
import re
import sys

REPOSITORY = "vxxxvy/All-hand"
IMAGE = "ghcr.io/vxxxvy/all-hand"
SHA40 = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


class Refused(Exception):
    pass


def check(raw: bytes, want_sha256: str) -> tuple[str, str]:
    """(commit, image@digest) of a manifest whose bytes hash to want_sha256; Refused otherwise."""
    if not re.fullmatch(r"[0-9a-f]{64}", want_sha256 or ""):
        raise Refused("the manifest sha256 must be 64 lowercase hex characters")
    got = hashlib.sha256(raw).hexdigest()
    if got != want_sha256:
        raise Refused(f"manifest sha256 is {got}, expected {want_sha256}: not the archived file")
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
        print("usage: app_image_manifest.py <manifest.json> <sha256>", file=sys.stderr)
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
