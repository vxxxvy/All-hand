"""AGOS rollback/replay protection: an external monotonic anchor (PR-B, docs/architecture/ADR-0002-ROLLBACK-ANCHOR.md).

The threat: someone (an operator mistake, a compromised host, a "restore") puts back an OLDER copy of a protected
store: the vault file with a secret that was revoked since, a closure certificate that was superseded, a database
row set from a backup. Every signature in the old copy still verifies: signatures prove origin, not freshness.
Detecting that needs a reference that the same restore cannot rewind. A row in the same database or a file on the
same volume is not one (it is restored with the rest).

The anchor: HashiCorp Vault (or OpenBao) KV version 2, a service outside the app's database, files and backups,
reached with its own identity (AGOS_ANCHOR_TOKEN_FILE) whose policy allows create/update/read on the anchor paths
and nothing else (no delete, no destroy, no metadata, no undelete: docs/ops/ROLLBACK_ANCHOR.md). KV v2 gives:
- a version number assigned by the server, strictly increasing per path, that no client can set or lower;
- an atomic compare-and-swap: a write with options.cas = N succeeds only if the current version is N.

Per protected stream (e.g. "vault", "legacy-closure") the anchor holds the head of a hash chain:
    {schema, env, stream, seq, head, prev, v, at, mac}
seq increases by exactly one per committed change; head = H(stream, env, seq, prev, digest of the store content);
v is the KV version this record was written at (= cas + 1, so a copy of an old record re-written later as a new
version is detected: its v no longer equals its version); mac is the integrity authority's HMAC over the record.
The store keeps the same seal (seq, prev, head, digest, mac) next to its content.

Order of a commit: the store is written first (atomically, with its new seal), then the anchor is advanced by CAS
from (seq-1, prev) to (seq, head). check() on every load compares the store's seal with the anchor:
- "fresh": same seq and head.
- "ahead": the store is exactly one step ahead and chained to the anchor's head (a crash or an outage between the
  store write and the anchor CAS): the anchor is rolled forward by CAS, then "fresh". Never more than one step.
- "rollback": the store's seq is lower than the anchor's (an older copy): refused.
- "fork": same seq, different head, or ahead but not chained (two writers, or a forged/edited store): refused.
- "anchor_missing": the store has a seal but the anchor has nothing (a different anchor, or it was wiped): refused.
- "genesis": neither has anything yet (first use); the first commit creates seq 1.
- "unsealed": the store has no seal but the anchor exists: a copy from before protection = a rollback: refused.
- "tampered": the seal's MAC or content digest does not verify.
- "anchor_invalid": the anchor record's MAC, env, stream or v does not verify.
Every refusal raises AnchorError(status). There is no silent fallback. The owner can accept a restore explicitly,
after review: accept_restore() advances the anchor (CAS) to a NEW seq that chains the restored content, and returns
a signed receipt. The old head stays in the anchor's KV version history.

Mode (AGOS_ANCHOR): "off" (default: today's production, unchanged: the gap stays open, and
`python -m app.anchor --status` says so) or "vault-kv". Any other value is "invalid" and fails closed (never off).
Configuration (vault-kv): AGOS_KMS_ADDR / AGOS_KMS_CACERT (the same service as the key authority, or another one),
AGOS_ANCHOR_MOUNT (default "agos-anchor", a KV v2 mount with cas_required=true), AGOS_ANCHOR_TOKEN_FILE (the anchor
identity's token, read on every call, never cached or logged). The MAC uses the integrity authority
(key_authority.integrity): an attacker who can restore files but does not hold the integrity identity cannot forge
a seal or an anchor record.

Declared limits: an attacker holding BOTH live identities (anchor token and integrity token) can do whatever the
app can, including writing a new anchor record; that is not a rollback, it is a compromise of the running app (its
traces are in the authority's audit device). Freshness is as of the last check: a check costs one anchor read, so
callers cache a "fresh" result for at most CHECK_CACHE_S per (stream, seal head).
"""
from __future__ import annotations

import contextlib
import hashlib
import ipaddress
import os
import re
import threading
import time
from urllib.parse import quote, urlparse

from . import key_authority

SCHEMA = "agos-anchor-v1"
SEAL_SCHEMA = "agos-seal-v1"
MAC_INFO = b"agos-anchor-v1"  # legacy mode only: HKDF info of the local integrity key
OFF, VAULT_KV = "off", "vault-kv"
CHECK_CACHE_S = 5.0
STREAM = re.compile(r"^[a-z][a-z0-9-]{1,40}$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_CACHE: dict = {}
_CACHE_LOCK = threading.Lock()
STATS = {"checks": 0, "fresh": 0, "advanced": 0, "repaired": 0, "refused": 0, "restores_accepted": 0,
         "last_refusal": ""}

REFUSALS = ("rollback", "fork", "anchor_missing", "unsealed", "tampered", "anchor_invalid", "conflict",
            "anchor_unavailable", "anchor_denied", "anchor_not_configured", "anchor_bad_response")


class AnchorError(Exception):
    """A refusal or an unavailable anchor: str(e) is one of REFUSALS. Never carries a value or a token."""


INVALID = "invalid"


def mode() -> str:
    """"off" only when unset or explicitly "off". Any other unknown value (a typo such as "vault_kv") is "invalid":
    enforced, and every check/advance refuses with anchor_not_configured. A typo never silently disables protection."""
    m = (os.environ.get("AGOS_ANCHOR") or OFF).strip().lower()
    return m if m in (OFF, VAULT_KV) else INVALID


def enforced() -> bool:
    return mode() != OFF


# ------------------------------------------------------------------ the external store (Vault KV v2)
class VaultKV:
    def __init__(self):
        self.addr = (os.environ.get("AGOS_KMS_ADDR") or "").rstrip("/")
        self.mount = (os.environ.get("AGOS_ANCHOR_MOUNT") or "agos-anchor").strip("/")
        self.token_file = os.environ.get("AGOS_ANCHOR_TOKEN_FILE") or ""
        self.cacert = os.environ.get("AGOS_KMS_CACERT") or None
        self.timeout = float(os.environ.get("AGOS_KMS_TIMEOUT_S") or 5)

    def check(self) -> None:
        if not self.addr or not self.token_file:
            raise AnchorError("anchor_not_configured")
        u = urlparse(self.addr)
        if u.scheme == "http":
            loop = False
            with contextlib.suppress(ValueError):
                loop = ipaddress.ip_address(u.hostname or "").is_loopback
            if not (loop or u.hostname == "localhost" or os.environ.get("AGOS_KMS_ALLOW_HTTP") == "1"):
                raise AnchorError("anchor_not_configured")  # a token is never sent in clear over a network
        elif u.scheme != "https":
            raise AnchorError("anchor_not_configured")

    def _token(self) -> str:
        try:
            with open(self.token_file, encoding="utf-8") as f:
                t = f.read().strip()
        except OSError as e:
            raise AnchorError("anchor_not_configured") from e
        if not t:
            raise AnchorError("anchor_not_configured")
        return t

    def _url(self, stream: str) -> str:
        return f"{self.addr}/v1/{self.mount}/data/{quote(key_authority.env_name(), safe='')}/{stream}"

    def _send(self, method: str, stream: str, body: dict | None = None):
        import httpx
        self.check()
        try:
            return httpx.request(method, self._url(stream), json=body, headers={"X-Vault-Token": self._token()},
                                 timeout=self.timeout, verify=self.cacert or True, follow_redirects=False)
        except httpx.HTTPError as e:
            raise AnchorError("anchor_unavailable") from e

    def read(self, stream: str) -> tuple[int, dict | None]:
        """(current version, record) or (0, None) when the path was never written."""
        r = self._send("GET", stream)
        if r.status_code == 404:
            return 0, None
        if r.status_code in (401, 403):
            raise AnchorError("anchor_denied")
        if r.status_code != 200:
            raise AnchorError("anchor_unavailable")
        try:
            d = r.json()["data"]
            ver = d["metadata"]["version"]
            rec = d["data"]
        except (ValueError, KeyError, TypeError) as e:
            raise AnchorError("anchor_bad_response") from e
        if not isinstance(ver, int) or isinstance(ver, bool) or ver < 1:
            raise AnchorError("anchor_bad_response")
        if rec is None or d["metadata"].get("deletion_time") or d["metadata"].get("destroyed"):
            # a soft-deleted/destroyed version: the policy forbids it; seen anyway = the anchor was tampered with
            raise AnchorError("anchor_invalid")
        if not isinstance(rec, dict):
            raise AnchorError("anchor_bad_response")
        return ver, rec

    def cas(self, stream: str, version: int, record: dict) -> bool:
        """Writes `record` only if the current version is `version` (0: the path must not exist). True if written,
        False if another writer got there first (the caller re-reads). Atomic in the server."""
        r = self._send("POST", stream, {"options": {"cas": int(version)}, "data": record})
        if r.status_code == 200:
            try:
                got = r.json()["data"]["version"]
            except (ValueError, KeyError, TypeError) as e:
                raise AnchorError("anchor_bad_response") from e
            if got != version + 1:
                raise AnchorError("anchor_invalid")  # the server did not do what CAS promises
            return True
        if r.status_code == 400 and "check-and-set" in (r.text or ""):
            return False
        if r.status_code in (401, 403):
            raise AnchorError("anchor_denied")
        raise AnchorError("anchor_unavailable")


def store():
    """The anchor store in use (tests replace it with a double that has the same contract)."""
    if mode() != VAULT_KV:
        raise AnchorError("anchor_not_configured")
    return VaultKV()


# ------------------------------------------------------------------ records and seals
def _integrity():
    """The integrity authority, without the closure gate (the anchor is part of what the gate verifies: going
    through key_authority.integrity() would recurse). External mode: Transit HMAC; legacy: the KEK-derived key."""
    if key_authority.external():
        return key_authority.TransitIntegrity()
    k = key_authority.legacy_subkey(MAC_INFO)
    if k is None:
        raise AnchorError("anchor_not_configured")
    return key_authority.LocalIntegrity(k)


def current(stream: str) -> dict | None:
    """The anchor's verified head {seq, head} for `stream`, None if never written (AnchorError if invalid)."""
    _, rec = _read(stream)
    return {"seq": rec["seq"], "head": rec["head"]} if rec else None


def _body(kind: str, d: dict) -> bytes:
    return f"{kind}|".encode() + key_authority.canon({k: v for k, v in d.items() if k != "mac"})


def content_digest(obj) -> str:
    return hashlib.sha256(key_authority.canon(obj)).hexdigest()


def head_of(stream: str, seq: int, prev: str, digest: str) -> str:
    return hashlib.sha256(b"agos-anchor-head|" + key_authority.canon(
        {"stream": stream, "env": key_authority.env_name(), "seq": int(seq), "prev": prev, "digest": digest}
    )).hexdigest()


def new_seal(stream: str, digest: str, prev_seal: dict | None) -> dict:
    """The seal of the next committed state after `prev_seal` (None: the first one). An invalid mode refuses here,
    before the store is written."""
    if mode() == INVALID:
        raise AnchorError("anchor_not_configured")
    seq = int(prev_seal["seq"]) + 1 if prev_seal else 1
    prev = prev_seal["head"] if prev_seal else ""
    s = {"schema": SEAL_SCHEMA, "stream": stream, "env": key_authority.env_name(), "seq": seq, "prev": prev,
         "digest": digest, "head": head_of(stream, seq, prev, digest)}
    s["mac"] = _integrity().mac(_body("seal", s))
    return s


def seal_ok(stream: str, s, digest: str) -> bool:
    if not isinstance(s, dict) or s.get("schema") != SEAL_SCHEMA or s.get("stream") != stream:
        return False
    if s.get("env") != key_authority.env_name() or s.get("digest") != digest:
        return False
    seq = s.get("seq")
    if not isinstance(seq, int) or isinstance(seq, bool) or seq < 1:
        return False
    if s.get("head") != head_of(stream, seq, str(s.get("prev") or ""), digest):
        return False
    if (seq == 1) != (s.get("prev") == ""):
        return False
    return _integrity().verify(_body("seal", s), str(s.get("mac") or ""))


def _record(stream: str, seal: dict, version: int, why: str = "commit") -> dict:
    r = {"schema": SCHEMA, "env": key_authority.env_name(), "stream": stream, "seq": seal["seq"],
         "head": seal["head"], "prev": seal["prev"], "v": int(version) + 1, "at": int(time.time()), "why": why}
    r["mac"] = _integrity().mac(_body("anchor", r))
    return r


def _record_ok(stream: str, version: int, r: dict) -> bool:
    if r.get("schema") != SCHEMA or r.get("env") != key_authority.env_name() or r.get("stream") != stream:
        return False
    if r.get("v") != version or not isinstance(r.get("seq"), int) or not _HEX64.match(str(r.get("head") or "")):
        return False
    return _integrity().verify(_body("anchor", r), str(r.get("mac") or ""))


def _refuse(stream: str, status: str):
    STATS["refused"] += 1
    STATS["last_refusal"] = f"{stream}:{status}"
    _forget(stream)
    raise AnchorError(status)


def _forget(stream: str) -> None:
    with _CACHE_LOCK:
        for k in [k for k in _CACHE if k[0] == stream]:
            _CACHE.pop(k, None)


def _read(stream: str) -> tuple[int, dict | None]:
    ver, rec = store().read(stream)
    if rec is not None and not _record_ok(stream, ver, rec):
        _refuse(stream, "anchor_invalid")
    return ver, rec


# ------------------------------------------------------------------ the protocol
def check(stream: str, seal, digest: str) -> str:
    """The freshness of a store whose content has `digest` and whose seal is `seal` (None if it has none).
    Returns "off" (not enforced), "genesis", "fresh" or "repaired"; any other outcome raises AnchorError."""
    if not enforced():
        return "off"
    if not STREAM.match(stream):
        raise ValueError("bad stream name")
    if seal is not None and not seal_ok(stream, seal, digest):
        _refuse(stream, "tampered")
    ck = (stream, seal["head"] if seal else "")
    with _CACHE_LOCK:
        hit = _CACHE.get(ck)
    if hit and hit > time.monotonic():
        return "fresh"
    STATS["checks"] += 1
    ver, rec = _read(stream)
    if rec is None:
        if seal is None:
            return "genesis"
        _refuse(stream, "anchor_missing")
    if seal is None:
        _refuse(stream, "unsealed")
    if seal["seq"] == rec["seq"] and seal["head"] == rec["head"]:
        status = "fresh"
    elif seal["seq"] < rec["seq"]:
        _refuse(stream, "rollback")
    elif seal["seq"] == rec["seq"] + 1 and seal["prev"] == rec["head"]:
        if not store().cas(stream, ver, _record(stream, seal, ver, "repair")):
            _refuse(stream, "conflict")  # another writer moved the anchor meanwhile: re-check from the start
        STATS["repaired"] += 1
        status = "repaired"
    else:
        _refuse(stream, "fork")
    STATS["fresh"] += 1
    with _CACHE_LOCK:
        _CACHE[ck] = time.monotonic() + CHECK_CACHE_S
    return status


def advance(stream: str, seal: dict) -> str:
    """After the store has durably written its content with `seal`: moves the anchor from seal.prev to seal.head by
    CAS. Idempotent (already there: "fresh"). If the anchor is not at seal.prev (another writer, a rollback):
    AnchorError("conflict") / ("rollback"). If the anchor is unreachable the error propagates: the store is then
    one step ahead and the next check() repairs it (never more than one step)."""
    if not enforced():
        return "off"
    ver, rec = _read(stream)
    if rec is not None and rec["seq"] == seal["seq"] and rec["head"] == seal["head"]:
        return "fresh"
    want_seq, want_head = (rec["seq"], rec["head"]) if rec else (0, "")
    if seal["seq"] != want_seq + 1 or seal["prev"] != want_head:
        _refuse(stream, "rollback" if rec and seal["seq"] < rec["seq"] else "conflict")
    if not store().cas(stream, ver, _record(stream, seal, ver)):
        _refuse(stream, "conflict")
    STATS["advanced"] += 1
    with _CACHE_LOCK:
        _CACHE[(stream, seal["head"])] = time.monotonic() + CHECK_CACHE_S
    return "advanced"


def accept_restore(stream: str, digest: str, actor: str, reason: str) -> tuple[dict, dict]:
    """The owner's explicit decision to keep a restored (older) content: a NEW seal one step after the anchor's
    current head, chaining the restored content, and the anchor advanced to it by CAS. The caller writes the seal
    into the store. Returns (seal, receipt). The superseded head stays in the KV version history."""
    if not enforced():
        raise AnchorError("anchor_not_configured")
    if not reason.strip() or not actor.strip():
        raise ValueError("an actor and a reason are required")
    ver, rec = _read(stream)
    prev = {"seq": rec["seq"], "head": rec["head"]} if rec else None
    s = new_seal(stream, digest, prev)
    if not store().cas(stream, ver, _record(stream, s, ver, "restore_accepted")):
        _refuse(stream, "conflict")
    STATS["restores_accepted"] += 1
    _forget(stream)
    receipt = {"schema": "agos-anchor-restore-v1", "stream": stream, "env": key_authority.env_name(),
               "actor": actor, "reason": reason[:500], "at": int(time.time()), "superseded_seq": prev["seq"] if prev
               else 0, "superseded_head": prev["head"] if prev else "", "seq": s["seq"], "head": s["head"],
               "digest": digest, "anchor_version": ver + 1}
    receipt["mac"] = _integrity().mac(_body("restore", receipt))
    return s, receipt


def clear_cache() -> None:
    with _CACHE_LOCK:
        _CACHE.clear()


def status() -> dict:
    """For the owner's diagnostics: the mode and counters; never a token, a head of a secret store's content is
    a hash only."""
    out = {"mode": mode(), **{k: v for k, v in STATS.items()}}
    if not enforced():
        out["note"] = "rollback protection off: an older copy of the vault or of a certificate is not detected"
    else:
        try:
            VaultKV().check()
            out["configured"] = True
        except AnchorError:
            out["configured"] = False
    return out


def _cli(argv=None) -> int:
    """python -m app.anchor --status | --init vault | --accept-restore vault --actor A --reason R
    --init seals an existing vault now (otherwise the first change does), so that an older copy is detected from
    this point on. A replayed closure certificate is not "accepted": run the inventory again
    (python -m app.key_migration --close-check --attest), which issues a new one chained to the anchor."""
    import argparse
    import json
    import sys
    p = argparse.ArgumentParser(prog="python -m app.anchor")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--status", action="store_true")
    g.add_argument("--init", choices=["vault"])
    g.add_argument("--accept-restore", choices=["vault"])
    p.add_argument("--actor", default="")
    p.add_argument("--reason", default="")
    a = p.parse_args(argv)
    from . import vault  # noqa: PLC0415
    try:
        if a.status:
            out = status()
            if enforced():
                out["streams"] = {s: current(s) for s in ("vault", key_authority.CLOSURE_STREAM)}
        elif a.init:
            out = vault.anchor_init()
        else:
            out = vault.accept_restore(a.actor, a.reason)
    except (AnchorError, vault.VaultError, ValueError) as e:
        print(json.dumps({"error": str(e)}), file=sys.stderr)
        return 2
    print(json.dumps(out, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
