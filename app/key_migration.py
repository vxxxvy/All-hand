"""Move an instance from the legacy KEK root (AGOS_BYOK_KEK) to the external key authority (app/key_authority.py).

    python -m app.key_migration --inventory      # read-only: what still depends on the legacy key (any time)
    python -m app.key_migration                  # dry run: the inventory + what --apply would change (window open)
    python -m app.key_migration --apply          # migrate, then re-inventory; exit 2 if anything still blocks
    python -m app.key_migration --close-check [--attest] [--ack-effects-replay]
                                                 # the gate for closing the window (see below)

(each with AGOS_KEY_AUTHORITY=vault-transit; the migration itself also needs AGOS_KEY_LEGACY_READ=1 and the KEK.)
Runbook: docs/ops/KEY_ROTATION.md. Not run against production by this change: it is a tool for the owner's
approved migration window, after a verified backup.

Dry run and --inventory write NOTHING: no keyring entry, no domain key, no lock file, no SQLite -wal/-shm, no
cutover (tests compare a full fingerprint of the data directory before and after).

What is inventoried (each store: current / legacy split active-expired or open-terminal / unreadable):
vault.json entries, keyring domains, accounts.bin, browser session blobs and results, the operations journal
(row signatures and sealed values such as OTP codes), Telegram state sealed rows (Postgres and/or SQLite), and
the effects ledger input-MAC key ids (not a ciphertext: legacy rows become replay conflicts or stay in doubt).

--apply migrates and RE-ENCRYPTS (not only re-signs): vault v1 -> v2 envelope, journal rows re-signed and their
sealed values re-encrypted, accounts and browser blobs rewritten, Telegram sealed rows re-sealed. It is
idempotent. Effects rows are never rewritten (their hashes cannot be recomputed without the inputs).

Closing the window is gated: --close-check runs the inventory and fails (exit 2) while any blocker remains. With
--attest and no blocker it writes <vault dir>/legacy_closure.json, signed by the integrity authority. In external
mode with the window closed, the runtime refuses every wrap/unwrap/sign until that attestation verifies
(key_authority._gate): the KEK cannot be removed "early" by mistake without the instance failing closed.
Nothing printed contains a value, a key or a token: only counts and the names/ids that need attention.

Journal rows that verify under no key are never re-signed. Their raw content is scanned (operations.py) and each
blocks the closure until it is settled explicitly, window open:
    python -m app.key_migration --quarantine-op OP_ID --reason "..." [--ack-foreign]
(a signed custody record; the row itself is not changed; legacy values in it get a recovered copy).

Postgres (Telegram state, effects ledger) is read through PostgREST with a proof of completeness
(key_authority.pgrest_scan): a read that cannot be proven complete is a blocker and a migration writes nothing.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sys
import time

from . import accounts, browser_sessions, effects, key_authority, operations, tg_state, vault


def _require(window: bool) -> None:
    if not key_authority.external():
        raise SystemExit("refused: AGOS_KEY_AUTHORITY is legacy-kek (set the external authority first)")
    if not key_authority.configured():
        raise SystemExit("refused: external authority not configured")
    if window and key_authority.legacy_kek() is None:
        raise SystemExit("refused: migration window closed (AGOS_KEY_LEGACY_READ=1 and AGOS_BYOK_KEK required)")


def _aead_opens(raw: bytes, aad: bytes):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: PLC0415
    return lambda k: AESGCM(k).decrypt(raw[:12], raw[12:], aad) is not None


def _accounts_inv() -> dict:
    p = accounts._path()
    if not os.path.exists(p):
        return {"file": "absent"}
    with open(p, "rb") as f:
        raw = f.read()
    return {"file": key_authority.classify(accounts.KEY_INFO, _aead_opens(raw, b"agos-accounts"))}


def _blob_opens(p: str, aad: bytes):
    import base64  # noqa: PLC0415
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: PLC0415
    with open(p, "rb") as f:
        e = json.loads(f.read())
    return lambda k: AESGCM(k).decrypt(base64.b64decode(e["nonce"]), base64.b64decode(e["ct"]), aad) is not None


def _browser_inv(t: float) -> dict:
    out = {"current": 0, "legacy_active": 0, "legacy_expired": 0, "unreadable": [], "unclassified": []}
    if not os.path.isdir(browser_sessions.base_dir()):
        out["dir"] = "absent"
        return out
    try:
        with open(browser_sessions._index_path(), encoding="utf-8") as f:
            idx = json.load(f)
    except FileNotFoundError:
        idx = {}
    sess, res = idx.get("sessions") or {}, idx.get("results") or {}

    def live_s(sid):
        m = sess.get(sid) or {}
        return m.get("status") == "active" and float(m.get("expires") or 0) > t

    items = []
    for f in sorted(os.listdir(browser_sessions.base_dir())):
        if f.endswith(".bin"):
            sid = f[:-4]
            items.append((browser_sessions._blob_path(sid), b"agos-bs:" + sid.encode(), live_s(sid), f))
    rdir = os.path.join(browser_sessions.base_dir(), "results")
    for f in sorted(os.listdir(rdir)) if os.path.isdir(rdir) else []:
        if f.endswith(".bin"):
            rid = f[:-4]
            r = res.get(rid) or {}
            live = live_s(r.get("session_id")) and float(r.get("created") or 0) + browser_sessions.RESULT_TTL_S > t
            items.append((browser_sessions._result_path(rid), b"agos-bsr:" + rid.encode(), live, "results/" + f))
    for p, ad, live, name in items:
        try:
            opens = _blob_opens(p, ad)
        except (ValueError, KeyError):
            out["unreadable"].append(name)
            continue
        cls = key_authority.classify(browser_sessions.KEY_INFO, opens)
        if cls == "legacy":
            out["legacy_active" if live else "legacy_expired"] += 1
        elif cls == "current":
            out["current"] += 1
        else:
            out[cls].append(name)
    return out


def _keyring_inv() -> dict:
    p = key_authority.keyring_path()
    if not os.path.exists(p):
        return {"file": "absent", "domains": []}
    with key_authority.read_lock(p + ".lock"):
        d = key_authority._kr_load()
    return {"file": "ok", "domains": sorted(d["domains"])}


def _watched() -> list[str]:
    ps = [key_authority.keyring_path(), accounts._path(), operations.path(),
          operations.path() + "-wal", browser_sessions._index_path(), tg_state.sqlite_path(),
          tg_state.sqlite_path() + "-wal", effects.sqlite_path(), effects.sqlite_path() + "-wal"]
    return ps


def _blockers(inv: dict, ack_effects: bool) -> list[str]:
    b = []
    v = inv["vault"]
    if v.get("legacy_active"):
        b.append(f"vault: {v['legacy_active']} active v1 entries")
    if v.get("bad_seal"):
        b.append(f"vault: {len(v['bad_seal'])} entries whose seal does not verify")
    if v.get("legacy_undecryptable"):
        b.append(f"vault: {len(v['legacy_undecryptable'])} v1 entries the legacy key does not open")
    if inv["accounts"].get("file") not in ("absent", "current"):
        b.append(f"accounts.bin: {inv['accounts']['file']}")
    br = inv["browser_sessions"]
    for k in ("legacy_active", "legacy_expired"):
        if br.get(k):
            b.append(f"browser_sessions: {br[k]} {k} blobs")
    for k in ("unreadable", "unclassified"):
        if br.get(k):
            b.append(f"browser_sessions: {len(br[k])} {k} blobs")
    o = inv["operations"]
    if o.get("error"):
        b.append(f"operations: {o['error']}")
    for k in ("rows_legacy_open", "rows_legacy_terminal", "sealed_legacy_open"):
        if o.get(k):
            b.append(f"operations: {o[k]} {k}")
    for k in ("sealed_unreadable", "sealed_unclassified"):
        if o.get(k):
            b.append(f"operations: {len(o[k])} {k}")
    for u in o.get("unverifiable") or []:
        # An unverifiable row blocks whatever its content (window open or closed) until it is quarantined and the
        # quarantine still matches it: its content is not trusted, so "nothing legacy in it" is not assumed.
        if u["quarantine"] != "ok":
            t = u["tokens"]
            b.append(f"operations: row {u['id']} not verifiable (quarantine: {u['quarantine']}; tokens legacy="
                     f"{t['legacy']} unclassified={t['unclassified']} foreign={t['foreign']} current={t['current']})"
                     " - settle it with --quarantine-op")
    for where, t in (inv["tg_state"] or {}).items():
        if isinstance(t, dict) and "error" in t:
            b.append(f"tg_state.{where}: {t['error']}")
        elif isinstance(t, dict):
            if t.get("legacy_active"):
                b.append(f"tg_state.{where}: {t['legacy_active']} active legacy sealed rows")
            for k in ("unreadable", "unclassified"):
                if t.get(k):
                    b.append(f"tg_state.{where}: {len(t[k])} {k} sealed rows")
        elif t not in ("absent", "ok"):  # "missing" is a blocker too (review F1)
            b.append(f"tg_state.{where}: {t}")
    e = inv["effects"]
    if e.get("postgres") == "error":
        b.append("effects.postgres: unavailable")
    if e.get("postgres") == "incomplete":
        b.append(f"effects.postgres: {e.get('postgres_error')}")
    if e.get("sqlite") not in ("absent", "ok"):
        b.append(f"effects.sqlite: {e.get('sqlite')}")
    if e.get("legacy_needs_settlement"):
        b.append(f"effects: {len(e['legacy_needs_settlement'])} legacy-keyed rows started/unknown/under review "
                 "(settle them first)")
    if e.get("legacy_done_replay_conflict") and not ack_effects:
        b.append(f"effects: {len(e['legacy_done_replay_conflict'])} done rows hashed under the legacy key: a replay "
                 "will be a replay_conflict (pass --ack-effects-replay once reviewed)")
    return b


def inventory(ack_effects: bool = False) -> dict:
    """Read-only. See the module docstring. `blocking` lists every reason the window cannot close yet."""
    with key_authority.maintenance():
        before = (key_authority.file_marks(_watched()), vault.file_mark())
        t = time.time()
        inv: dict = {"env": key_authority.env_name(), "at": int(t),
                     "legacy_window_open": key_authority.legacy_kek() is not None}
        inv["keyring"] = _keyring_inv()
        inv["vault"] = vault.inventory(t)
        inv["accounts"] = _accounts_inv()
        inv["browser_sessions"] = _browser_inv(t)
        inv["operations"] = operations.inventory(key_authority.legacy_integrity(operations.RECEIPT_KEY_INFO),
                                                 key_authority.integrity())
        inv["tg_state"] = asyncio.run(tg_state.key_inventory())
        inv["effects"] = asyncio.run(effects.key_inventory())
        after = (key_authority.file_marks(_watched()), vault.file_mark())
    b = _blockers(inv, ack_effects)
    if before != after:
        b.append("changed_during_inventory: stop the app and rerun")
    inv["blocking"] = b
    inv["needs_review"] = {"operations_unverifiable": inv["operations"].get("rows_unverifiable") or [],
                           "vault_bad_seal": inv["vault"].get("bad_seal") or []}
    inv["safe_to_close"] = not b
    inv["sha256"] = hashlib.sha256(key_authority.canon({k: v for k, v in inv.items() if k != "at"})).hexdigest()
    return inv


def run(apply: bool) -> dict:
    _require(window=True)
    out: dict = {"apply": apply, "env": key_authority.env_name()}
    if not apply:
        out["inventory"] = inventory()
        out["would"] = {"vault_migrate": out["inventory"]["vault"]["legacy_active"]
                        + out["inventory"]["vault"]["legacy_expired"] + out["inventory"]["vault"]["legacy_tombstone"],
                        "operations_rows": out["inventory"]["operations"].get("rows_legacy_open", 0)
                        + out["inventory"]["operations"].get("rows_legacy_terminal", 0),
                        "operations_sealed": out["inventory"]["operations"].get("sealed_legacy_open", 0)
                        + out["inventory"]["operations"].get("sealed_legacy_terminal", 0)}
        return out
    with key_authority.maintenance():
        out["vault"] = vault.migrate_to_envelope(apply=True)
        out["operations"] = operations.migrate_integrity(
            key_authority.legacy_integrity(operations.RECEIPT_KEY_INFO), key_authority.integrity(), apply=True)
        if os.path.exists(accounts._path()):
            with accounts._LOCK:
                accounts._save(accounts._load())  # current key, else legacy (window open); saved under current
            out["accounts"] = {"rewritten": True}
        n = 0
        if os.path.isdir(browser_sessions.base_dir()):
            with browser_sessions._LOCK:
                for f in sorted(os.listdir(browser_sessions.base_dir())):
                    if f.endswith(".bin"):
                        sid = f[:-4]
                        p, ad = browser_sessions._blob_path(sid), b"agos-bs:" + sid.encode()
                        browser_sessions._write(p, browser_sessions._seal(browser_sessions._open(p, ad), ad))
                        n += 1
                rdir = os.path.join(browser_sessions.base_dir(), "results")
                for f in sorted(os.listdir(rdir)) if os.path.isdir(rdir) else []:
                    if f.endswith(".bin"):
                        rid = f[:-4]
                        p, ad = browser_sessions._result_path(rid), b"agos-bsr:" + rid.encode()
                        browser_sessions._write(p, browser_sessions._seal(browser_sessions._open(p, ad), ad))
                        n += 1
        out["browser_sessions"] = {"rewritten": n}
        out["tg_state"] = asyncio.run(tg_state.migrate_keys())
    import gc  # noqa: PLC0415
    operations.reset()  # close this process's connections before the post-migration inventory
    tg_state.reset()
    gc.collect()
    out["after"] = inventory()
    out["failed"] = [f"tg_state: {out['tg_state']['error']}"] if out["tg_state"].get("error") else []
    out["next"] = ("if after.blocking is empty except effects replay notes: review them, then close the window "
                   "(remove AGOS_KEY_LEGACY_READ and AGOS_BYOK_KEK) only after --close-check --attest succeeds")
    return out


def _pg_read_proofs(inv: dict) -> dict:
    """The consistency proofs of the Postgres reads the attestation rests on (key_authority.pgrest_scan): rows and
    fingerprint per table, so the signed certificate names the exact table states it was computed from."""
    out = {}
    tg = (inv.get("tg_state") or {}).get("postgres")
    if isinstance(tg, dict) and isinstance(tg.get("read"), dict):
        out["telegram_state"] = {k: tg["read"].get(k) for k in ("rows", "fingerprint", "consistent")}
    fx = (inv.get("effects") or {}).get("postgres_read")
    if isinstance(fx, dict):
        out["run_effects"] = {k: fx.get(k) for k in ("rows", "fingerprint", "consistent")}
    return out


def close_check(attest: bool, ack_effects: bool) -> dict:
    _require(window=False)
    inv = inventory(ack_effects)
    out = {"safe_to_close": inv["safe_to_close"], "blocking": inv["blocking"], "inventory_sha256": inv["sha256"],
           "legacy_window_open": inv["legacy_window_open"]}
    if inv["safe_to_close"] and attest:
        summary = {"vault_v2": inv["vault"]["v2_ok"], "operations_rows": inv["operations"].get("rows", 0),
                   "effects_legacy_done_acknowledged": len(inv["effects"]["legacy_done_replay_conflict"]),
                   "window_open_at_check": inv["legacy_window_open"],
                   "postgres_reads": _pg_read_proofs(inv),
                   "quarantined_ops": sorted(u["id"] for u in inv["operations"].get("unverifiable") or []
                                             if u["quarantine"] == "ok")}
        d = key_authority.write_closure(inv["sha256"], summary)
        out["attested"] = {"path": key_authority.closure_path(), "at": d["at"]}
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m app.key_migration")
    ap.add_argument("--apply", action="store_true", help="write the changes (default: dry run)")
    ap.add_argument("--inventory", action="store_true", help="read-only inventory of legacy-key dependencies")
    ap.add_argument("--close-check", action="store_true", help="fail unless nothing active depends on the KEK")
    ap.add_argument("--attest", action="store_true", help="with --close-check: write the signed closure attestation")
    ap.add_argument("--ack-effects-replay", action="store_true",
                    help="accept that done effects hashed under the legacy key become replay conflicts")
    ap.add_argument("--rewrap", action="store_true",
                    help="after a data-key rotation: rewrap every DEK and domain key under the newest version")
    ap.add_argument("--quarantine-op", metavar="OP_ID",
                    help="settle one unverifiable journal row (window open): signed custody record, row unchanged")
    ap.add_argument("--reason", default="", help="with --quarantine-op: why (recorded)")
    ap.add_argument("--ack-foreign", action="store_true",
                    help="with --quarantine-op: accept tokens no journal key opens (recorded)")
    a = ap.parse_args(argv)
    if a.quarantine_op:
        _require(window=True)
        try:
            res = operations.quarantine(a.quarantine_op, a.reason, ack_foreign=a.ack_foreign)
        except operations.OpError as e:
            print(json.dumps({"quarantined": False, "error": str(e)}))
            return 2
        print(json.dumps({"quarantined": True, **res}, indent=2))
        return 0
    if a.rewrap:
        _require(window=False)
        print(json.dumps(vault.rewrap_all(), indent=2))
        return 0
    if a.inventory:
        _require(window=False)
        res = inventory(a.ack_effects_replay)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["safe_to_close"] else 2
    if a.close_check:
        res = close_check(a.attest, a.ack_effects_replay)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["safe_to_close"] else 2
    res = run(a.apply)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    if not a.apply:
        return 0
    return 0 if res["after"]["safe_to_close"] and not res["failed"] else 2


if __name__ == "__main__":
    sys.exit(main())
