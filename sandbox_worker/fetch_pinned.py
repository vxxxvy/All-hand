#!/usr/bin/env python3
"""Download one file from the first of several sources whose bytes match a pinned SHA-256 (directive 10, E3, F-12).

    fetch_pinned.py <sha256> <output> <url> [<url> ...]

Sources are tried in order. Bytes are kept only when their SHA-256 equals the pin; a source that fails or serves other
bytes is reported on stderr and the next is tried, so a second mirror changes availability, never what is built.
Nothing matching: exit 1 with every source's reason. Standard library only (it runs in a build stage before any
package is installed); no source is trusted more than another, the pin is the only authority.
"""
from __future__ import annotations

import hashlib
import sys
import urllib.request


def fetch(want: str, urls: list[str], opener=None, timeout: float = 300) -> tuple[bytes, str, list[str]]:
    """(bytes, url, reasons) of the first source matching `want`; raises SystemExit(1) when none does."""
    opener = opener or (lambda u: urllib.request.urlopen(u, timeout=timeout).read())
    want = want.strip().lower()
    if len(want) != 64 or any(c not in "0123456789abcdef" for c in want):
        raise SystemExit(f"fetch_pinned: {want!r} is not a SHA-256")
    if not urls or any(not u.startswith("https://") for u in urls):
        raise SystemExit("fetch_pinned: at least one source, every source https")
    reasons = []
    for u in urls:
        try:
            data = opener(u)
        except Exception as e:  # noqa: BLE001 - recorded as this source's reason, then the next source is tried
            reasons.append(f"{u}: {type(e).__name__}: {str(e)[:200]}")
            continue
        got = hashlib.sha256(data).hexdigest()
        if got == want:
            return data, u, reasons
        reasons.append(f"{u}: sha256 {got} != {want}")
    raise SystemExit("fetch_pinned: no source served the pinned bytes\n  " + "\n  ".join(reasons))


def main(argv: list[str]) -> int:
    if len(argv) < 3:
        print(__doc__, file=sys.stderr)
        return 2
    want, out, urls = argv[0], argv[1], argv[2:]
    data, used, reasons = fetch(want, urls)
    for r in reasons:
        print("fetch_pinned: skipped " + r, file=sys.stderr)
    with open(out, "wb") as f:
        f.write(data)
    print(f"fetch_pinned: {out} from {used} (sha256 {want})")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
