"""Move an instance from the legacy KEK root (AGOS_BYOK_KEK) to the external key authority (app/key_authority.py).

    AGOS_KEY_AUTHORITY=vault-transit AGOS_KEY_LEGACY_READ=1 python -m app.key_migration          # dry run
    AGOS_KEY_AUTHORITY=vault-transit AGOS_KEY_LEGACY_READ=1 python -m app.key_migration --apply

Runbook: docs/ops/KEY_ROTATION.md. Not run against production by this change: it is a tool for the owner's
approved migration window, after a verified backup.

Idempotent: what is already under the external authority is skipped, so it can be rerun after an interruption.
Nothing it prints contains a value, a key or a token: only counts and the names/ids that could not be verified.
Order: vault entries (v1 -> v2 envelope), the operations journal (re-signed only where the legacy seals verify),
accounts.bin, browser session blobs. Telegram state (Postgres, TTL-bound evidence) and sealed OTP codes inside
operations are short-lived: they are re-encrypted lazily on their next write while the window is open and become
unreadable (fail closed) once it closes; the effects input-MAC changes key, which can only turn a replay into a
conflict. These are listed in the output, not hidden.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

from . import accounts, browser_sessions, key_authority, operations, vault


def run(apply: bool) -> dict:
    if not key_authority.external():
        raise SystemExit("refused: AGOS_KEY_AUTHORITY is legacy-kek (set the external authority first)")
    if key_authority.legacy_kek() is None:
        raise SystemExit("refused: migration window closed (AGOS_KEY_LEGACY_READ=1 and AGOS_BYOK_KEK required)")
    if not key_authority.configured():
        raise SystemExit("refused: external authority not configured")
    out: dict = {"apply": apply, "env": key_authority.env_name()}
    out["vault"] = vault.migrate_to_envelope(apply=apply)
    out["operations"] = operations.migrate_integrity(
        key_authority.legacy_integrity(operations.RECEIPT_KEY_INFO), key_authority.integrity(), apply=apply)
    if os.path.exists(accounts._path()):
        with accounts._LOCK:
            d = accounts._load()  # current key, else legacy (window open)
            if apply:
                accounts._save(d)  # always under the external domain key
        out["accounts"] = {"rewritten": apply}
    n = 0
    if os.path.isdir(browser_sessions.base_dir()):
        with browser_sessions._LOCK:
            idx = browser_sessions._load()
            for sid in idx["sessions"]:
                p, ad = browser_sessions._blob_path(sid), b"agos-bs:" + sid.encode()
                if os.path.exists(p):
                    st = browser_sessions._open(p, ad)
                    if apply:
                        browser_sessions._write(p, browser_sessions._seal(st, ad))
                    n += 1
            rdir = os.path.join(browser_sessions.base_dir(), "results")
            for f in sorted(os.listdir(rdir)) if os.path.isdir(rdir) else []:
                rid = f[:-4]
                p, ad = browser_sessions._result_path(rid), b"agos-bsr:" + rid.encode()
                st = browser_sessions._open(p, ad)
                if apply:
                    browser_sessions._write(p, browser_sessions._seal(st, ad))
                n += 1
    out["browser_sessions"] = {"blobs": n, "rewritten": apply}
    out["not_migrated"] = ["tg_state sealed rows (TTL-bound; lazy while the window is open)",
                           "sealed OTP codes inside open operations (minutes-long)",
                           "effects input-MAC (key changes; replays may become conflicts, never the reverse)"]
    out["next"] = ("close the window: remove AGOS_KEY_LEGACY_READ and AGOS_BYOK_KEK from the runtime environment, "
                   "then rerun this tool in dry run: it must report migrated=0 and no unverifiable entries")
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m app.key_migration")
    ap.add_argument("--apply", action="store_true", help="write the changes (default: dry run)")
    ap.add_argument("--rewrap", action="store_true",
                    help="after a data-key rotation: rewrap every DEK and domain key under the newest version")
    a = ap.parse_args(argv)
    if a.rewrap:
        if not key_authority.external():
            raise SystemExit("refused: AGOS_KEY_AUTHORITY is legacy-kek")
        print(json.dumps(vault.rewrap_all(), indent=2))
        return 0
    res = run(a.apply)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    bad = res["vault"]["unverifiable"] or res["operations"]["unverifiable"]
    return 2 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
