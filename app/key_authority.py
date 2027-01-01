"""AGOS key authority: who holds the keys that protect secrets at rest and the keys that sign operations/receipts.

ADR: docs/architecture/ADR-0001-EXTERNAL-KEY-AUTHORITY.md. Two authorities, never one key for both:

- DATA authority: wraps/unwraps data-encryption keys (DEKs). Each vault secret has its own random DEK (envelope
  encryption, app/vault.py); other encrypted stores (accounts, browser sessions, Telegram state, sealed operation
  values, the effects input-MAC) use one random domain key each, held wrapped in <vault dir>/keyring.json.
- INTEGRITY authority: computes and verifies the HMAC on receipts, operation rows, steps and claims
  (app/receipts.py, app/operations.py). It is a different key with a different access policy and a different token.

Modes (AGOS_KEY_AUTHORITY):
- "legacy-kek" (default, today's production behaviour, unchanged): every key is derived with HKDF from
  AGOS_BYOK_KEK in the app's environment. Anyone holding the KEK can decrypt and forge. This mode does NOT close the
  "KEK compromise" gap; it exists so nothing changes until the owner provisions an external authority.
- "vault-transit": HashiCorp Vault Transit (or OpenBao Transit, same API). Key material never leaves the service:
  the app sends a DEK to be wrapped/unwrapped and a message to be HMAC'd/verified. The KEK is not read at runtime;
  it is used only to read legacy (v1) entries while AGOS_KEY_LEGACY_READ=1 (the migration window, see
  docs/ops/KEY_ROTATION.md), and new data is never written under it.

Failure is closed: if the authority is unreachable, refuses the token, or returns an unexpected answer, the
operation raises KeyAuthorityError. There is no fallback to the local KEK and no "unsigned" receipt.

Configuration (vault-transit):
  AGOS_KMS_ADDR                https://vault.internal:8200 (http only for loopback, or AGOS_KMS_ALLOW_HTTP=1 in tests)
  AGOS_KMS_CACERT              CA bundle for the service's TLS certificate (optional; system store otherwise)
  AGOS_KMS_MOUNT               transit mount path (default "transit")
  AGOS_KMS_DATA_KEY            aes256-gcm96 key name (default "agos-data")
  AGOS_KMS_DATA_TOKEN_FILE     file holding the data identity's short-lived token (rewritten by Vault Agent)
  AGOS_KMS_INTEGRITY_KEY       hmac key name (default "agos-integrity")
  AGOS_KMS_INTEGRITY_TOKEN_FILE  file holding the integrity identity's token (a different identity and policy)
  AGOS_ENV                     environment name bound into every AAD (default "dev"): a staging ciphertext
                               cannot be opened as production
  AGOS_KEY_AAD_ENV             optional: the AAD name on its own (keeps "dev" ciphertexts readable after a server
                               that ran without AGOS_ENV sets AGOS_ENV=production)
Tokens are read from their file on every call (never cached in a variable, never logged), so the agent can renew
or replace them; the app never sees a long-lived root or admin token.
"""
from __future__ import annotations

import base64
import contextlib
import contextvars
import fcntl
import hashlib
import hmac
import ipaddress
import json
import os
import re
import tempfile
import threading
import time
from urllib.parse import urlparse

LEGACY = "legacy-kek"
TRANSIT = "vault-transit"
MODES = (LEGACY, TRANSIT)
KEYRING_SCHEMA = "agos-keyring-v1"
DOMAIN_CACHE_S = 60  # an unwrapped domain key is kept in memory this long; revoking the token takes effect after it
_CACHE: dict = {}
_CACHE_LOCK = threading.Lock()
_KR_LOCK = threading.RLock()
CLOSURE_SCHEMA = "agos-legacy-closure-v1"
_MAINT: contextvars.ContextVar[bool] = contextvars.ContextVar("agos_key_maintenance", default=False)
_CLOSURE_OK: dict = {}


from . import ports as _ports  # noqa: E402  the orchestrator reaches this module only through ports


class KeyAuthorityError(_ports.KeyAuthorityError):
    """kms_not_configured, kms_unavailable, kms_denied, kms_rejected, kms_bad_response, legacy_read_closed,
    keyring_corrupt, bad_mode."""


def mode() -> str:
    m = os.environ.get("AGOS_KEY_AUTHORITY", LEGACY).strip() or LEGACY
    if m not in MODES:
        raise KeyAuthorityError("bad_mode")
    return m


def external() -> bool:
    return mode() != LEGACY


env_name = _ports.env_name  # moved to app/ports.py unchanged


def legacy_kek() -> str | None:
    """The KEK, only where it may be used: always in legacy mode; in an external mode only inside the migration
    window (AGOS_KEY_LEGACY_READ=1), and then only to read legacy data."""
    kek = os.environ.get("AGOS_BYOK_KEK", "")
    if len(kek) < 32:
        return None
    if external() and os.environ.get("AGOS_KEY_LEGACY_READ") != "1":
        return None
    return kek


def install_dev_kek(kek: str) -> None:
    """Development only (app/bootstrap.py ensure_dev_key): make a generated KEK the legacy KEK of this process.
    Refused in production and in an external mode, where a generated key would shadow the real authority."""
    if env_name().lower() in ("production", "prod") or external():
        raise KeyAuthorityError("a development KEK is never installed in production or with an external authority")
    if len(kek) < 32:
        raise KeyAuthorityError("development KEK too short")
    os.environ["AGOS_BYOK_KEK"] = kek


def legacy_subkey(info: bytes) -> bytes | None:
    kek = legacy_kek()
    if kek is None:
        return None
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=b"agos-vault", info=info).derive(kek.encode())


canon = _ports.canon  # moved to app/ports.py unchanged (the orchestrator needs it without this module)


def aad(purpose: str, **fields) -> bytes:
    """Associated data bound into every wrap and every ciphertext: schema/purpose, environment and the caller's
    fields (owner, secret name, version...). A ciphertext moved to another name, version, purpose or environment
    does not open."""
    return canon({"schema": "agos-aad-v1", "purpose": purpose, "env": env_name(), **fields})


# ------------------------------------------------------------------ Vault/OpenBao Transit
class _Transit:
    def __init__(self, key_env: str, key_default: str, token_env: str):
        self.addr = (os.environ.get("AGOS_KMS_ADDR") or "").rstrip("/")
        self.mount = (os.environ.get("AGOS_KMS_MOUNT") or "transit").strip("/")
        self.key = os.environ.get(key_env) or key_default
        self.token_file = os.environ.get(token_env) or ""
        self.cacert = os.environ.get("AGOS_KMS_CACERT") or None
        self.timeout = float(os.environ.get("AGOS_KMS_TIMEOUT_S") or 5)

    def check(self) -> None:
        if not self.addr or not self.token_file:
            raise KeyAuthorityError("kms_not_configured")
        u = urlparse(self.addr)
        if u.scheme == "http":
            loop = False
            with contextlib.suppress(ValueError):
                loop = ipaddress.ip_address(u.hostname or "").is_loopback
            if not (loop or u.hostname == "localhost" or os.environ.get("AGOS_KMS_ALLOW_HTTP") == "1"):
                raise KeyAuthorityError("kms_not_configured")  # a token is never sent in clear over a network
        elif u.scheme != "https":
            raise KeyAuthorityError("kms_not_configured")

    def _token(self) -> str:
        try:
            with open(self.token_file, encoding="utf-8") as f:
                t = f.read().strip()
        except OSError as e:
            raise KeyAuthorityError("kms_not_configured") from e
        if not t:
            raise KeyAuthorityError("kms_not_configured")
        return t

    def post(self, op: str, body: dict) -> dict:
        import httpx
        self.check()
        url = f"{self.addr}/v1/{self.mount}/{op}/{self.key}"
        try:
            from . import egress  # noqa: PLC0415
            r = httpx.post(egress.check_infra(url), json=body, headers={"X-Vault-Token": self._token()}, timeout=self.timeout,
                           verify=self.cacert or True, follow_redirects=False)
        except httpx.HTTPError as e:
            raise KeyAuthorityError("kms_unavailable") from e
        if r.status_code in (401, 403):
            raise KeyAuthorityError("kms_denied")
        if r.status_code != 200:
            raise KeyAuthorityError("kms_rejected")  # body not kept: it is the service's, never logged
        try:
            data = r.json()["data"]
        except (ValueError, KeyError, TypeError) as e:
            raise KeyAuthorityError("kms_bad_response") from e
        if not isinstance(data, dict):
            raise KeyAuthorityError("kms_bad_response")
        return data


def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode()


class TransitData(_Transit):
    name = TRANSIT

    def __init__(self):
        super().__init__("AGOS_KMS_DATA_KEY", "agos-data", "AGOS_KMS_DATA_TOKEN_FILE")

    def wrap(self, dek: bytes, ad: bytes) -> str:
        ct = self.post("encrypt", {"plaintext": _b64(dek), "associated_data": _b64(ad)}).get("ciphertext")
        if not isinstance(ct, str) or not ct.startswith("vault:v"):
            raise KeyAuthorityError("kms_bad_response")
        return ct

    def unwrap(self, wrapped: str, ad: bytes) -> bytes:
        pt = self.post("decrypt", {"ciphertext": wrapped, "associated_data": _b64(ad)}).get("plaintext")
        try:
            dek = base64.b64decode(pt or "", validate=True)
        except ValueError as e:
            raise KeyAuthorityError("kms_bad_response") from e
        if len(dek) != 32:
            raise KeyAuthorityError("kms_bad_response")
        return dek

    def key_id(self) -> str:
        return f"{TRANSIT}:{self.mount}/{self.key}"


class TransitIntegrity(_Transit):
    name = TRANSIT

    def __init__(self):
        super().__init__("AGOS_KMS_INTEGRITY_KEY", "agos-integrity", "AGOS_KMS_INTEGRITY_TOKEN_FILE")

    def mac(self, msg: bytes) -> str:
        tag = self.post("hmac", {"input": _b64(msg), "algorithm": "sha2-256"}).get("hmac")
        if not isinstance(tag, str) or not tag.startswith("vault:v"):
            raise KeyAuthorityError("kms_bad_response")
        return tag

    def verify(self, msg: bytes, tag: str) -> bool:
        if not isinstance(tag, str) or not tag.startswith("vault:v"):
            return False  # a legacy local tag is not accepted by the external authority
        return self.post("verify", {"input": _b64(msg), "hmac": tag, "hash_algorithm": "sha2-256"}).get("valid") is True

    def key_id(self) -> str:
        return f"{TRANSIT}:{self.mount}/{self.key}"


LocalIntegrity = _ports.LocalIntegrity  # moved to app/ports.py unchanged (name == LEGACY)


@contextlib.contextmanager
def maintenance():
    """app/key_migration.py only: the authorities answer even while the closure is not attested (that is how the
    inventory that produces the attestation is computed)."""
    tok = _MAINT.set(True)
    try:
        yield
    finally:
        _MAINT.reset(tok)


def _gate() -> None:
    """External mode with the migration window closed: the instance runs only if a closure attestation signed by
    the integrity authority says that no active data still depends on the legacy KEK (app/key_migration.py
    --close-check --attest). Without it every wrap/unwrap/sign is refused: closing the window early fails closed
    instead of silently leaving data unreadable."""
    if not external() or _MAINT.get() or legacy_kek() is not None:
        return
    ok, why = closure_status()
    if not ok:
        raise KeyAuthorityError(why)


def data_authority():
    if not external():
        raise KeyAuthorityError("bad_mode")
    _gate()
    return TransitData()


def integrity(legacy_info: bytes | None = None):
    """The signer for receipts and operation seals. Legacy mode: local HMAC from the KEK (legacy_info is its HKDF
    info). External mode: the external integrity authority; the KEK is never used to sign."""
    if external():
        _gate()
        return TransitIntegrity()
    k = legacy_subkey(legacy_info or b"")
    if not legacy_info or k is None:
        raise KeyAuthorityError("kms_not_configured")
    return LocalIntegrity(k)


def legacy_integrity(legacy_info: bytes):
    """Only for verifying legacy tags during migration (AGOS_KEY_LEGACY_READ=1). None outside the window."""
    k = legacy_subkey(legacy_info)
    return LocalIntegrity(k) if k is not None else None


def configured() -> bool:
    if not external():
        return legacy_kek() is not None
    try:
        TransitData().check()
        TransitIntegrity().check()
    except KeyAuthorityError:
        return False
    return True


# ------------------------------------------------------------------ envelope (per-item DEK)
def seal_envelope(plaintext: bytes, ad: bytes) -> dict:
    """A fresh 256-bit DEK, AES-256-GCM over the plaintext with `ad`, the DEK wrapped by the data authority with
    the same `ad`. The DEK exists only in this call's memory."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    dek = AESGCM.generate_key(bit_length=256)
    nonce = os.urandom(12)
    ct = AESGCM(dek).encrypt(nonce, plaintext, ad)
    a = data_authority()
    return {"v": 2, "kid": a.key_id(), "wdek": a.wrap(dek, ad), "nonce": _b64(nonce), "ct": _b64(ct)}


def open_envelope(e: dict, ad: bytes) -> bytes:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    dek = data_authority().unwrap(e["wdek"], ad)
    try:
        return AESGCM(dek).decrypt(base64.b64decode(e["nonce"]), base64.b64decode(e["ct"]), ad)
    except InvalidTag as ex:
        raise KeyAuthorityError("envelope_mismatch") from ex


# ------------------------------------------------------------------ domain keys (keyring)
def keyring_path() -> str:
    from . import vault
    return os.environ.get("AGOS_KEYRING_PATH") or os.path.join(os.path.dirname(vault.path()), "keyring.json")


@contextlib.contextmanager
def _kr_locked():
    with _KR_LOCK:
        p = keyring_path() + ".lock"
        os.makedirs(os.path.dirname(p) or ".", mode=0o700, exist_ok=True)
        fd = os.open(p, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)


def _kr_load() -> dict:
    try:
        with open(keyring_path(), encoding="utf-8") as f:
            d = json.load(f)
    except FileNotFoundError:
        return {"schema": KEYRING_SCHEMA, "domains": {}}
    except ValueError as e:
        raise KeyAuthorityError("keyring_corrupt") from e
    if d.get("schema") != KEYRING_SCHEMA or not isinstance(d.get("domains"), dict):
        raise KeyAuthorityError("keyring_corrupt")
    return d


def _kr_save(d: dict) -> None:
    p = keyring_path()
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(p) or ".", prefix=".keyring.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(d, f)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def domain_key(info: bytes, *, create: bool = True) -> bytes | None:
    """External mode: the random 256-bit key of one encrypted store, created once and kept only wrapped. The
    wrapped key is bound (AAD) to the domain and the environment, so it cannot be swapped with another domain's.
    create=False (every decryption, the dry-run inventory): only an existing key is unwrapped; None when the domain
    has none yet. Nothing is written: no keyring entry, no lock file.

    The keyring entry is read on every call (a local file). Only the unwrap is cached, keyed by the wrapped value
    itself (independent review of PR #504, F1). If the keyring is replaced, restored or lost, or another process
    created the domain anew, the entry differs. The cache can then never hand out a key that the keyring does not
    hold, and data is never written under a key that is persisted nowhere."""
    dom = info.decode()
    a = data_authority()  # the closure gate, on every call
    ad = aad("domain-key", domain=dom)
    with read_lock(keyring_path() + ".lock"):
        e = _kr_load()["domains"].get(dom)
    if e is None and not create:
        return None
    if e is None:
        with _kr_locked():
            d = _kr_load()
            e = d["domains"].get(dom)
            if e is None:
                from cryptography.hazmat.primitives.ciphers.aead import AESGCM
                k = AESGCM.generate_key(bit_length=256)
                e = {"kid": a.key_id(), "wrapped": a.wrap(k, ad), "created": int(time.time())}
                d["domains"][dom] = e
                _kr_save(d)
                _cache_put(a, dom, e["wrapped"], k)
                return k
    return _unwrap_cached(a, dom, str(e["wrapped"]), ad)


def _cache_key(a, dom: str, wrapped: str) -> tuple:
    return (env_name(), a.key_id(), dom, keyring_path(), hashlib.sha256(wrapped.encode()).hexdigest())


def _cache_put(a, dom: str, wrapped: str, k: bytes) -> None:
    with _CACHE_LOCK:
        _CACHE[_cache_key(a, dom, wrapped)] = (k, time.monotonic() + DOMAIN_CACHE_S)


def _unwrap_cached(a, dom: str, wrapped: str, ad: bytes) -> bytes:
    """The plaintext of exactly this wrapped value: from the cache for at most DOMAIN_CACHE_S (the documented bound on
    how late a revoked data token takes effect), else unwrapped by the authority."""
    ck = _cache_key(a, dom, wrapped)
    with _CACHE_LOCK:
        hit = _CACHE.get(ck)
        if hit and hit[1] > time.monotonic():
            return hit[0]
        _CACHE.pop(ck, None)
    k = a.unwrap(wrapped, ad)
    _cache_put(a, dom, wrapped, k)
    return k


def rewrap_keyring() -> int:
    """After the data key is rotated in the authority: rewrap every domain key under the newest key version (the
    domain keys themselves do not change, so no store has to be re-encrypted). Returns how many were rewrapped."""
    a = data_authority()
    n = 0
    with _kr_locked():
        d = _kr_load()
        for dom, e in d["domains"].items():
            ad = aad("domain-key", domain=dom)
            nw = a.wrap(a.unwrap(e["wrapped"], ad), ad)
            if wrap_version(nw) != wrap_version(e["wrapped"]):  # same key version: keep the stored one
                e["wrapped"], e["rewrapped"] = nw, int(time.time())
                n += 1
        _kr_save(d)
    return n


@contextlib.contextmanager
def read_lock(path: str):
    """A shared flock on an existing lock file, for readers that must not write anything: when the lock file does
    not exist it is NOT created (no writer has ever run, or it is a fresh volume) and no lock is taken."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        yield
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        yield
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def sqlite_image(path: str):
    """A read-only, in-memory copy of a SQLite database, opened without touching any file (no -wal/-shm created,
    no checkpoint, no temp file). Committed frames of an existing write-ahead log are applied in memory (salts and
    the cumulative checksum verified, exactly as SQLite recovers a WAL), so the image is what a reader would see
    even after a crash. Returns (connection | None, reason): None + "absent" when there is no database file."""
    import sqlite3  # noqa: PLC0415
    if not os.path.exists(path):
        return None, "absent"
    with open(path, "rb") as f:
        img = bytearray(f.read())
    try:
        with open(path + "-wal", "rb") as f:
            wal = f.read()
    except FileNotFoundError:
        wal = b""
    if wal:
        img = _apply_wal(img, wal)
    if len(img) >= 20 and img[18] == 2:  # WAL mode in the header: an in-memory image must be rollback-journal
        img[18] = img[19] = 1
    c = sqlite3.connect(":memory:")
    if img:
        c.deserialize(bytes(img))
    return c, "ok"


def _wal_sum(data: bytes, s0: int, s1: int, big: bool) -> tuple[int, int]:
    import struct  # noqa: PLC0415
    xs = struct.unpack(f"{'>' if big else '<'}{len(data) // 4}I", data)
    m = 0xFFFFFFFF
    for i in range(0, len(xs), 2):
        s0 = (s0 + xs[i] + s1) & m
        s1 = (s1 + xs[i + 1] + s0) & m
    return s0, s1


def _apply_wal(img: bytearray, wal: bytes) -> bytearray:
    """https://www.sqlite.org/fileformat2.html#walformat: apply every frame up to the last valid commit frame."""
    import struct  # noqa: PLC0415
    if len(wal) < 32:
        return img
    magic, _ver, psz, _ckpt, salt1, salt2, c0, c1 = struct.unpack(">8I", wal[:32])
    if magic not in (0x377F0682, 0x377F0683):
        return img
    big = magic == 0x377F0683
    s0, s1 = _wal_sum(wal[:24], 0, 0, big)
    if (s0, s1) != (c0, c1):
        return img
    pages: dict[int, bytes] = {}
    committed: dict[int, bytes] = {}
    size = None
    off = 32
    while off + 24 + psz <= len(wal):
        pno, dbsize, fs1, fs2, f0, f1 = struct.unpack(">6I", wal[off:off + 24])
        if (fs1, fs2) != (salt1, salt2):
            break
        s0, s1 = _wal_sum(wal[off:off + 8], s0, s1, big)
        s0, s1 = _wal_sum(wal[off + 24:off + 24 + psz], s0, s1, big)
        if (s0, s1) != (f0, f1):
            break
        pages[pno] = wal[off + 24:off + 24 + psz]
        if dbsize:
            committed.update(pages)
            pages = {}
            size = dbsize
        off += 24 + psz
    if size is None:
        return img
    out = bytearray(img[:size * psz])
    out.extend(b"\0" * (size * psz - len(out)))
    for pno, data in committed.items():
        if pno <= size:
            out[(pno - 1) * psz:pno * psz] = data
    return out


def file_marks(paths) -> dict:
    """(size, mtime_ns) of each path that exists: compared before/after an inventory to detect a concurrent write."""
    out = {}
    for p in paths:
        with contextlib.suppress(FileNotFoundError):
            st = os.stat(p)
            out[p] = (st.st_size, st.st_mtime_ns)
    return out


def classify(info: bytes, opens) -> str:
    """Which key opens a domain-encrypted item: "current" (the domain key), "legacy" (the KEK-derived key; only
    knowable inside the migration window), "unreadable" (neither), "unclassified" (not current, and no legacy key
    to tell legacy from damaged: treated as blocking). `opens(key) -> bool`. Never creates a key."""
    cur = domain_key(info, create=False) if external() else None
    if cur is not None and _try(opens, cur):
        return "current"
    old = legacy_subkey(info)
    if old is not None:
        return "legacy" if _try(opens, old) else "unreadable"
    return "unclassified"


def _try(fn, k) -> bool:
    try:
        return bool(fn(k))
    except Exception:  # noqa: BLE001  a wrong key is just "does not open"
        return False


# ------------------------------------------------------------------ complete reads through PostgREST
class IncompleteRead(Exception):
    """A PostgREST read whose completeness could not be proven: the inventory/migration fails closed on it."""


_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_RANGE = re.compile(r"^(?:(\d+)-(\d+)|\*)/(\d+)$")


def _content_range(r) -> tuple[int | None, int | None, int]:
    m = _RANGE.match((r.headers.get("content-range") or "").strip())
    if not m:
        raise IncompleteRead(f"no exact Content-Range (got {r.headers.get('content-range')!r})")
    lo, hi, total = m.group(1), m.group(2), int(m.group(3))
    return (int(lo) if lo is not None else None), (int(hi) if hi is not None else None), total


DIGEST_COL = "agos_row_digest"  # PostgREST computed field (migration 007): sha256 of the whole row version


def fp_timeout() -> float:
    """Client timeout of one agos_scan_fingerprint call. The chain is linear in the rows (measured: 8.5M rows in
    ~83 s on PG18), so the default is generous; a timeout is an IncompleteRead (a blocker), never a pass. The
    database's own statement_timeout for the API role also applies (Supabase sets one: raise it for the
    maintenance window if a table is that large, docs/ops/KEY_ROTATION.md)."""
    try:
        return max(5.0, float(os.environ.get("AGOS_KEY_INVENTORY_FP_TIMEOUT_S") or 600))
    except ValueError:
        return 600.0


def rows_fingerprint(pairs) -> str:
    """The chain agos_scan_fingerprint computes in SQL (migration 007), recomputed from (key, row digest) pairs:
    rows in byte order of the key (COLLATE "C" = UTF-8 byte order = Python str order);
    h0 = hex(sha256(b"")), h = hex(sha256(h + hex(sha256(key)) + digest)) per row. Constant memory on both sides."""
    h = hashlib.sha256(b"").hexdigest()
    for k, d in sorted(pairs, key=lambda x: x[0].encode()):
        h = hashlib.sha256((h + hashlib.sha256(k.encode()).hexdigest() + d).encode()).hexdigest()
    return h


async def pgrest_scan(req, select: str, pk: str = "key", page: int = 1000, fingerprint=None,
                      table: str = "") -> tuple[list[dict], dict]:
    """Every row of a PostgREST table as ONE consistent state, with a proof, or IncompleteRead.

    `req(params, prefer) -> httpx.Response` sends one GET on the table; `fingerprint() -> httpx.Response` calls
    rpc/agos_scan_fingerprint(p_table=`table`) (migration 007), which returns in one statement (one MVCC snapshot)
    the row count and a digest of every row (key + sha256 of the whole row). Without it there is no proof: the read
    fails closed ("no consistency fingerprint"); counting rows is not a proof (a row already read can be rewritten,
    or a delete and an insert can balance, without the count changing).

    Keyset pagination on the primary key (order=pk.asc, pk=gt.<last key>): a fixed total order on a unique column.
    Each page selects the server's per-row digest (agos_row_digest) next to the columns, from the same row version.
    Each page must carry Content-Range "lo-hi/remaining"; db-max-rows may cap any page, so a short page is not the
    end: the end is a page holding exactly the remaining count. Checked on every page: status 200/206, a JSON
    list, lo = 0, hi-lo+1 = rows returned, every row has a string key and a 64-hex digest, no key seen twice.
    At the end: fingerprint before = fingerprint recomputed from the rows read = fingerprint after (same count, same
    digest). That proves the SET of rows returned equals the table's committed state at both instants (a row changed
    and restored byte-identically in between is not seen; the state certified is still the state). Anything else is an IncompleteRead. HTTP 200 or an empty page proves nothing."""
    def check(r):
        if r.status_code not in (200, 206):
            raise IncompleteRead(f"HTTP {r.status_code}")
        try:
            body = r.json()
        except ValueError:
            raise IncompleteRead("body is not JSON") from None
        if not isinstance(body, list):
            raise IncompleteRead("body is not a list")
        return body

    async def fp() -> dict:
        if fingerprint is None:
            raise IncompleteRead("no consistency fingerprint (migration 007 not applied): not a consistent read")
        try:
            r = await fingerprint()
        except Exception as e:  # noqa: BLE001 (a transport failure is "no proof", never a crash or a count)
            raise IncompleteRead(f"fingerprint: {type(e).__name__}") from None
        if r.status_code == 404 or (r.status_code >= 400 and "PGRST202" in (r.text or "")):
            raise IncompleteRead("no consistency fingerprint (migration 007 not applied): not a consistent read")
        if r.status_code != 200:
            raise IncompleteRead(f"fingerprint: HTTP {r.status_code}")
        try:
            d = r.json()
        except ValueError:
            raise IncompleteRead("fingerprint: body is not JSON") from None
        if (not isinstance(d, dict) or d.get("table") != table or not isinstance(d.get("rows"), int)
                or isinstance(d.get("rows"), bool) or not _HEX64.match(str(d.get("digest") or ""))):
            raise IncompleteRead("fingerprint: malformed answer")
        return d

    before = await fp()
    sel = f"{select},{DIGEST_COL}"
    rows, pairs, seen, last, pages, biggest = [], [], set(), None, 0, 0
    while True:
        params = {"select": sel, "order": f"{pk}.asc", "limit": str(page)}
        if last is not None:
            params[pk] = f"gt.{last}"
        try:
            r = await req(params, "count=exact")
        except IncompleteRead:
            raise
        except Exception as e:  # noqa: BLE001 (review F1: once the fingerprint proved the table exists, a 404, a
            # "schema missing", a transport error on a page is never "no table": the read is incomplete, a blocker)
            raise IncompleteRead(f"page {pages + 1}: {type(e).__name__}") from None
        batch = check(r)
        lo, hi, remaining = _content_range(r)
        pages += 1
        if batch:
            if lo != 0 or hi is None or hi - lo + 1 != len(batch):
                raise IncompleteRead(f"page {pages}: Content-Range {lo}-{hi} does not match {len(batch)} rows")
        elif lo is not None:
            raise IncompleteRead(f"page {pages}: empty body with Content-Range {lo}-{hi}")
        for x in batch:
            k = x.get(pk) if isinstance(x, dict) else None
            if not isinstance(k, str):
                raise IncompleteRead(f"page {pages}: a row without {pk}")
            if k in seen:
                raise IncompleteRead(f"page {pages}: duplicate row")
            d = x.pop(DIGEST_COL, None)
            if not isinstance(d, str) or not _HEX64.match(d):
                raise IncompleteRead(f"page {pages}: a row without its digest")
            seen.add(k)
            pairs.append((k, d))
        rows += batch
        biggest = max(biggest, len(batch))
        if len(batch) == remaining:
            break  # everything still after the cursor was in this page
        if not batch:
            raise IncompleteRead(f"page {pages}: empty page while {remaining} rows remain")
        if len(rows) > before["rows"]:
            raise IncompleteRead(f"read {len(rows)} rows, more than the {before['rows']} counted")
        last = batch[-1][pk]
    after = await fp()
    got = rows_fingerprint(pairs)
    if len(rows) != before["rows"] or got != before["digest"]:
        raise IncompleteRead(f"not a consistent read: the {len(rows)} rows read differ from the table's state "
                             f"before the read ({before['rows']} rows; written during the read)")
    if (after["rows"], after["digest"]) != (before["rows"], before["digest"]):
        raise IncompleteRead(f"not a consistent read: the table changed during the read ({before['rows']} rows "
                             f"before, {after['rows']} after)")
    return rows, {"rows": len(rows), "pages": pages, "largest_page": biggest, "requested_page": page,
                  "complete": True, "consistent": True, "fingerprint": got,
                  "snapshots": [before.get("snapshot"), after.get("snapshot")]}


# ------------------------------------------------------------------ closure attestation
CLOSURE_STREAM = "legacy-closure"


def closure_path() -> str:
    from . import vault  # noqa: PLC0415
    return os.environ.get("AGOS_KEY_CLOSURE_PATH") or os.path.join(os.path.dirname(vault.path()),
                                                                   "legacy_closure.json")


def _closure_body(d: dict) -> bytes:
    return b"agos-legacy-closure|" + canon({k: v for k, v in d.items() if k != "mac"})


def _stores_scope() -> dict:
    """Which shared stores this process uses: the attestation names them, and the runtime refuses an attestation that
    did not inventory a store it uses (independent review of PR #504, F3). An inventory run from a shell without
    the Postgres settings skipped telegram_state and run_effects, and its attestation was still accepted."""
    from . import store  # noqa: PLC0415
    if not store.enabled():
        return {"postgres": False}
    return {"postgres": True, "postgres_url_sha256": hashlib.sha256(store.URL.rstrip("/").encode()).hexdigest()[:24]}


def write_closure(inventory_sha: str, summary: dict) -> dict:
    """Signed by the integrity authority. Written only by app/key_migration.py after an inventory with no blocker."""
    with maintenance():
        d = {"schema": CLOSURE_SCHEMA, "env": env_name(), "data_key": TransitData().key_id(),
             "integrity_key": TransitIntegrity().key_id(), "at": int(time.time()), "safe_to_close": True,
             "inventory_sha256": inventory_sha, "summary": summary, "stores": _stores_scope()}
        from . import anchor  # noqa: PLC0415 (anchor imports this module)
        seal = None
        if anchor.enforced():
            # bound to the external anchor: one step after the certificate it supersedes, so an older certificate
            # (a restored file) no longer passes closure_status(). The seal is inside the signed body.
            seal = anchor.new_seal(CLOSURE_STREAM, anchor.content_digest(d), anchor.current(CLOSURE_STREAM))
            d["anchor"] = seal
        d["mac"] = TransitIntegrity().mac(_closure_body(d))
    p = closure_path()
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(p) or ".", prefix=".closure.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    _CLOSURE_OK.clear()
    if seal is not None:
        anchor.advance(CLOSURE_STREAM, seal)  # AnchorError propagates: the attestation is not reported as done
    return d


def closure_status() -> tuple[bool, str]:
    """(True, "attested") when the closure file is present, for this environment and these keys, and its signature
    verifies at the integrity authority. The verification is cached by the file content, keys and stores in use."""
    p = closure_path()
    try:
        with open(p, "rb") as f:
            raw = f.read()
    except FileNotFoundError:
        return False, "legacy_closure_unattested"
    t = TransitIntegrity()
    scope = _stores_scope()
    # Cached by the file's content, not its size and mtime (F5), and by the keys and the stores in use.
    ck = (p, hashlib.sha256(raw).hexdigest(), env_name(), TransitData().key_id(), t.key_id(), canon(scope))
    try:
        d = json.loads(raw)
    except ValueError:
        return False, "legacy_closure_invalid"
    if not isinstance(d, dict):
        return False, "legacy_closure_invalid"
    from . import anchor  # noqa: PLC0415
    if anchor.enforced():
        # freshness is checked even when the signature check is cached: another attestation elsewhere (same env)
        # moves the anchor without touching this file. anchor.check reads the anchor every time (never cached).
        body = {k: v for k, v in d.items() if k not in ("mac", "anchor")}
        try:
            anchor.check(CLOSURE_STREAM, d.get("anchor"), anchor.content_digest(body))
        except anchor.AnchorError as e:
            return False, f"legacy_closure_{e}"
    if _CLOSURE_OK.get("k") == ck:
        return True, "attested"
    if (d.get("schema") != CLOSURE_SCHEMA or d.get("env") != env_name() or d.get("safe_to_close") is not True
            or d.get("data_key") != TransitData().key_id() or d.get("integrity_key") != t.key_id()):
        return False, "legacy_closure_invalid"
    if not t.verify(_closure_body(d), str(d.get("mac") or "")):
        return False, "legacy_closure_invalid"
    st = d.get("stores")
    if not isinstance(st, dict) or (scope["postgres"] and st != scope):
        return False, "legacy_closure_scope"  # the inventory did not cover a store this process uses (or another DB)
    _CLOSURE_OK["k"] = ck
    return True, "attested"


def wrap_version(wrapped: str) -> str:
    """"vault:v3:..." -> "v3" (the key version that wrapped it)."""
    parts = str(wrapped or "").split(":")
    return parts[1] if len(parts) > 2 else ""


def clear_cache() -> None:
    with _CACHE_LOCK:
        _CACHE.clear()


def status() -> dict:
    """For /health and the owner: which authority is in use, never a key or a token."""
    m = mode()
    out = {"mode": m, "env": env_name(), "kek_in_environment": len(os.environ.get("AGOS_BYOK_KEK", "")) >= 32,
           "legacy_read_window": external() and os.environ.get("AGOS_KEY_LEGACY_READ") == "1"}
    if external() and legacy_kek() is None:
        try:
            out["closure"] = closure_status()[1]
        except KeyAuthorityError as e:
            out["closure"] = str(e)
    if m == TRANSIT:
        out.update(data_key=TransitData().key_id(), integrity_key=TransitIntegrity().key_id(), configured=configured())
    else:
        out.update(configured=configured(), note="legacy: the KEK is the single root of trust (gap open)")
    return out


# ---- injected into the orchestrator (app/ports.py) -------------------------------------------------------------
# The module is the interface: attributes are read at call time, so a monkeypatched function is the one run.
assert LocalIntegrity.name == LEGACY
class _Interface:
    """What the orchestrator uses of this module, and nothing else. Each call looks the function up by name in this
    module at call time, so a monkeypatched function is the one run."""
    __slots__ = ()
    CLOSURE_STREAM = CLOSURE_STREAM
    IncompleteRead = IncompleteRead
    KeyAuthorityError = KeyAuthorityError

    def integrity(self, *a, **kw):
        return integrity(*a, **kw)

    def external(self):
        return external()

    def domain_key(self, *a, **kw):
        return domain_key(*a, **kw)

    def legacy_subkey(self, *a, **kw):
        return legacy_subkey(*a, **kw)

    def TransitIntegrity(self, *a, **kw):  # noqa: N802  the class, constructed
        return TransitIntegrity(*a, **kw)

    def pgrest_scan(self, *a, **kw):
        return pgrest_scan(*a, **kw)

    def sqlite_image(self, *a, **kw):
        return sqlite_image(*a, **kw)

    def fp_timeout(self):
        return fp_timeout()


_ports.install_key_authority(_Interface())
