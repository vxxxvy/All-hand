"""AGOS secrets vault: write-only secrets for the instance's integrations (Google OAuth, WhatsApp Cloud API, search keys).

- External key authority (AGOS_KEY_AUTHORITY=vault-transit, app/key_authority.py, ADR-0001): entries are v2
  envelopes: a random DEK per secret and version, wrapped by the data authority with AAD binding env/name/version/
  purpose, and metadata signed by the separate integrity authority (`mac`). The KEK is not used. The rest of this
  paragraph describes the default legacy mode (v1).
- Stored in one file (AGOS_VAULT_PATH, default /data/vault/vault.json) on a volume only the app mounts. Each value is
  encrypted with AES-256-GCM under a key derived from AGOS_BYOK_KEK (HKDF-SHA256, info "agos-vault-v1"). The key never
  touches the disk or the database; the secret name is bound as associated data, so a ciphertext cannot be moved to
  another name.
- Nothing returns a value through the API: listing shows the name, kind, when it was set and a short fingerprint
  (first 8 hex of SHA-256), so the owner can tell which key is stored without revealing it.
- Every change is appended to an audit log (name, action, time, actor fingerprint), never the value.
- There is no unchecked read: decryption is private (_decrypt) and only access()/read() reach it, after the policy
  check and the audit entry. exists() answers "is it set" without decrypting. Tools and agents have no vault tool.

Lifecycle and policy (operational autonomy, docs/architecture/OPERATIONAL_AUTONOMY.md):
- Each secret may carry a `service` (google, imap, account:<id> ...), a list of `readers` (principals allowed to read
  it through access(): "server:<component>" or a role "role:<id>"), an `expires` time and a `version`.
- access(name, principal, purpose) is the policy-checked read: refused if the principal is not a reader (the stored
  readers plus the built-in owner component of a system secret, readers_of()), the secret is revoked or expired. Every access, allowed or refused, is appended to an append-only audit file
  (vault_audit.jsonl, fsync). If that audit cannot be written, the read is refused (fail closed): there is no
  unaudited access. put/rotate/revoke/delete are audited the same way before they take effect.
- rotate() replaces the value and bumps the version; revoke() deletes the ciphertext and keeps a tombstone, so a
  revoked name can never be read again until the owner sets a new value.
- redact(text) replaces every secret value this process has handled with «[vault:NAME]»: used on receipts, Telegram
  messages, tool results given to models, and model output (app/receipts.py, app/telegram.py, app/tool_contract.py,
  app/llm.py). Pattern-based masking (app/sensitive.py) still runs for values the vault never saw.
- No dynamic secrets: none of the integrations AGOS uses today issues short-lived credentials through an API that a
  secrets engine could drive (see the evaluation of HashiCorp Vault in the architecture doc). Provider-issued keys are
  stored here, and revoked through the provider's official endpoint where one exists (Google: oauth2 revoke).
"""
from __future__ import annotations

import base64
import contextlib
import fcntl
import hashlib
import json
import os
import re
import tempfile
import threading
import time

from . import anchor, key_authority

NAME = re.compile(r"^[A-Z][A-Z0-9_]{2,63}$")
# Known integrations: a name outside this list is allowed (custom) but marked as such.
KNOWN = {
    "GOOGLE_OAUTH_CLIENT_ID": "google", "GOOGLE_OAUTH_CLIENT_SECRET": "google", "GOOGLE_REFRESH_TOKEN": "google",
    "WHATSAPP_TOKEN": "whatsapp", "WHATSAPP_ALLOW_PAID": "whatsapp", "WHATSAPP_ACCESS_TOKEN": "whatsapp", "WHATSAPP_PHONE_NUMBER_ID": "whatsapp", "WHATSAPP_APP_SECRET": "whatsapp",
    "WHATSAPP_VERIFY_TOKEN": "whatsapp", "BRAVE_API_KEY": "search", "TAVILY_API_KEY": "search",
    "GITHUB_TOKEN": "github", "OPENALEX_API_KEY": "research",
    "TELEGRAM_BOT_TOKEN": "telegram", "TELEGRAM_WEBHOOK_SECRET": "telegram", "TELEGRAM_LINK": "telegram",
    "OPENROUTER_API_KEY": "models", "GEMINI_API_KEY": "models", "GROQ_API_KEY": "models",
}
MAX_VALUE = 8192
_LOCK = threading.RLock()
_HELD = {"depth": 0, "fd": None}  # guarded by _LOCK (one thread at a time holds it)
PRINCIPAL = re.compile(r"^(?:owner|server:[a-z_]{2,32}|role:[a-z_]{2,32})$")
_SEEN: dict[str, str] = {}  # value -> name, for redact(); only values this process handled; never persisted
MIN_REDACT = 6
AUDIT_ROTATE_BYTES = 20_000_000
AUDIT_KEEP = 10
_AUDIT_LOCK = threading.Lock()


from . import ports as _ports  # noqa: E402  the orchestrator reaches the vault only through ports.vault()


class VaultError(_ports.VaultError):
    pass


def path() -> str:
    return os.environ.get("AGOS_VAULT_PATH", "/data/vault/vault.json")


def configured() -> bool:
    """Legacy mode: AGOS_BYOK_KEK is set. External mode (app/key_authority.py): the data and integrity authorities
    are configured; the KEK is then not needed (and not used to write anything)."""
    try:
        return key_authority.configured()
    except key_authority.KeyAuthorityError:
        return False


def _key() -> bytes:
    """The v1 (legacy) vault key, derived from AGOS_BYOK_KEK. In an external mode it exists only inside the
    migration window (AGOS_KEY_LEGACY_READ=1) and is only used to read v1 entries."""
    try:
        k = key_authority.legacy_subkey(b"agos-vault-v1")
    except key_authority.KeyAuthorityError as e:
        raise VaultError(str(e)) from e
    if k is None:
        raise VaultError("legacy_read_closed" if key_authority.external() else "vault_not_configured")
    return k


def subkey(info: bytes) -> bytes:
    """The AES-256 key of another encrypted store (browser sessions, accounts, ...), separate from every other
    store's. Legacy mode: HKDF from the KEK with its own info. External mode: a random domain key kept wrapped by
    the data authority (key_authority.domain_key). Encrypt with this; decrypt with subkeys()."""
    if info == b"agos-vault-v1":
        raise VaultError("vault_not_configured")
    try:
        if key_authority.external():
            return key_authority.domain_key(info)
        k = key_authority.legacy_subkey(info)
    except key_authority.KeyAuthorityError as e:
        raise VaultError(str(e)) from e
    if k is None:
        raise VaultError("vault_not_configured")
    return k


def subkeys(info: bytes) -> list[bytes]:
    """Keys to try when decrypting a store: the current one, then (external mode, migration window only) the
    legacy KEK-derived one, so data written before the migration is still readable and is rewritten under the
    current key on the next save. Never creates a key: in external mode a domain that has no key yet simply
    contributes none (nothing was ever written under it), so a read or a dry run writes nothing."""
    if info == b"agos-vault-v1":
        raise VaultError("vault_not_configured")
    if not key_authority.external():
        return [subkey(info)]
    try:
        cur = key_authority.domain_key(info, create=False)
        old = key_authority.legacy_subkey(info)
    except key_authority.KeyAuthorityError as e:
        raise VaultError(str(e)) from e
    return [k for k in (cur, old) if k is not None]


def _meta_body(name: str, e: dict) -> bytes:
    """What the integrity authority signs for a v2 entry: everything access() relies on (who may read it, whether
    it is revoked or expired, which version) and a hash of the ciphertext and wrapped DEK."""
    keep = ("v", "kid", "kind", "fp", "created", "updated", "status", "version", "service", "readers", "expires",
            "revoked_at", "nonce")
    m = {k: e.get(k) for k in keep}
    m["name"] = name
    m["ct_sha"] = hashlib.sha256(str(e.get("ct") or "").encode()).hexdigest()
    m["wdek_sha"] = hashlib.sha256(str(e.get("wdek") or "").encode()).hexdigest()
    return b"agos-vault-meta|" + key_authority.aad("vault-meta", owner="instance", name=name) + b"|" + \
        key_authority.canon(m)


def _sign_entry(name: str, e: dict) -> None:
    if key_authority.external():
        try:
            e["mac"] = key_authority.integrity().mac(_meta_body(name, e))
        except key_authority.KeyAuthorityError as ex:
            raise VaultError(str(ex)) from ex


def _entry_ok(name: str, e: dict) -> bool:
    """External mode: the entry's metadata seal verifies (an edited reader list, status, expiry or a swapped
    ciphertext fails). A v1 entry without a seal passes only inside the migration window."""
    if not key_authority.external():
        return True
    if not e.get("mac"):
        return e.get("v", 1) == 1 and key_authority.legacy_kek() is not None
    try:
        return key_authority.integrity().verify(_meta_body(name, e), e["mac"])
    except key_authority.KeyAuthorityError as ex:
        raise VaultError(str(ex)) from ex


def _secret_aad(name: str, version: int) -> bytes:
    return key_authority.aad("vault-secret", owner="instance", name=name, version=int(version))


@contextlib.contextmanager
def _locked():
    """One lock for every read and every change of the vault: a thread lock plus an exclusive flock on
    <vault>.lock, so it also holds between processes (several workers on one data volume). Re-entrant within a
    thread. access() holds it from loading the entry to decrypting it, and revoke()/set_policy()/put()/delete()
    hold it for their whole change: once revoke() has returned, no read that observed the old entry can still
    decrypt it."""
    with _LOCK:
        if _HELD["depth"] == 0:
            p = path() + ".lock"
            os.makedirs(os.path.dirname(p) or ".", mode=0o700, exist_ok=True)
            fd = os.open(p, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
            except BaseException:
                os.close(fd)
                raise
            _HELD["fd"] = fd
        _HELD["depth"] += 1
        try:
            yield
        finally:
            _HELD["depth"] -= 1
            if _HELD["depth"] == 0:
                fd, _HELD["fd"] = _HELD["fd"], None
                with contextlib.suppress(OSError):
                    fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)


ANCHOR_STREAM = "vault"


def _content_digest(d: dict) -> str:
    return anchor.content_digest({k: v for k, v in d.items() if k != "anchor"})


def _load() -> dict:
    try:
        with open(path(), encoding="utf-8") as f:
            d = json.load(f)
    except FileNotFoundError:
        d = {"version": 1, "secrets": {}, "audit": []}
        absent = True
    except ValueError as e:
        raise VaultError("vault_corrupt") from e
    else:
        absent = False
    # Rollback protection (app/anchor.py): an older copy of this file (a revoked secret back, a removed reader back)
    # or the file deleted once the anchor exists is refused, every time it is read. No-op when AGOS_ANCHOR=off.
    try:
        anchor.check(ANCHOR_STREAM, None if absent else d.get("anchor"), _content_digest(d))
    except anchor.AnchorError as e:
        raise VaultError(f"vault_{e}") from e
    d.setdefault("secrets", {})
    d.setdefault("audit", [])
    return d


def _save(d: dict) -> None:
    """Atomic write; with the anchor on: the new content is sealed one step after the seal it was loaded with,
    written, then the anchor is advanced by CAS. If the advance fails the change is on disk but NOT protected:
    VaultError is raised so the caller does not report it as done (the next read repairs a one-step gap)."""
    seal = None
    if anchor.enforced():
        try:
            seal = anchor.new_seal(ANCHOR_STREAM, _content_digest(d), d.get("anchor"))
        except anchor.AnchorError as e:
            raise VaultError(f"vault_{e}") from e
        d["anchor"] = seal
    _write(d)
    if seal is not None:
        try:
            anchor.advance(ANCHOR_STREAM, seal)
        except anchor.AnchorError as e:
            raise VaultError(f"vault_{e}") from e


def _write(d: dict) -> None:
    p = path()
    os.makedirs(os.path.dirname(p), mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(p), prefix=".vault.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)  # atomic: a crash leaves the old file, never half a vault
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:8]


def audit_path() -> str:
    return os.environ.get("AGOS_VAULT_AUDIT_PATH") or os.path.join(os.path.dirname(path()), "vault_audit.jsonl")


def _append_audit(entry: dict) -> None:
    """Append-only, fsync'd. Raises VaultError("audit_unavailable") if it cannot be written: callers then refuse."""
    p = audit_path()
    try:
        os.makedirs(os.path.dirname(p) or ".", mode=0o700, exist_ok=True)
        with _AUDIT_LOCK:  # every read is audited now: keep AUDIT_KEEP files of AUDIT_ROTATE_BYTES, never truncate
            if os.path.exists(p) and os.path.getsize(p) >= AUDIT_ROTATE_BYTES:
                for i in range(AUDIT_KEEP - 1, 0, -1):
                    if os.path.exists(f"{p}.{i}"):
                        os.replace(f"{p}.{i}", f"{p}.{i + 1}")
                os.replace(p, f"{p}.1")
        fd = os.open(p, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, (json.dumps(entry, ensure_ascii=False) + "\n").encode())
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as e:
        raise VaultError("audit_unavailable") from e


def _audit(d: dict, name: str, action: str, actor: str, **kw) -> None:
    e = {"name": name, "action": action, "at": int(time.time()), "actor": actor[:24]}
    e.update({k: str(v)[:120] for k, v in kw.items() if v is not None})
    _append_audit(e)  # first: an unaudited change does not happen
    d["audit"].append(e)
    d["audit"] = d["audit"][-500:]


def _remember(name: str, value: str) -> None:
    if value and len(value) >= MIN_REDACT:
        _SEEN[value] = name
        if len(_SEEN) > 2000:
            _SEEN.pop(next(iter(_SEEN)))


def remember(name: str, value: str) -> None:
    """Have redact() mask a value that is not stored here (an OTP code read from mail). Stores nothing."""
    _remember(name, value)


def redact(text):
    """Every secret value this process has handled, replaced by its name. Non-strings are returned unchanged."""
    if not isinstance(text, str) or not text or not _SEEN:
        return text
    for v in sorted(_SEEN, key=len, reverse=True):
        if v in text:
            text = text.replace(v, f"[vault:{_SEEN[v]}]")
    return text


def put(name: str, value: str, actor: str = "owner", *, service: str | None = None, readers: list | None = None,
        expires: int | None = None, _action: str | None = None) -> dict:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    if not NAME.match(name or ""):
        raise VaultError("bad_name")
    value = (value or "").strip()
    if not value or len(value) > MAX_VALUE:
        raise VaultError("bad_value")
    if readers is not None and (not isinstance(readers, list) or not all(PRINCIPAL.match(str(r)) for r in readers)):
        raise VaultError("bad_readers")
    if expires is not None and (not isinstance(expires, int) or expires <= int(time.time())):
        raise VaultError("bad_expiry")
    with _locked():
        d = _load()
        prev = d["secrets"].get(name)
        live_prev = prev if prev and prev.get("ct") else None
        version = int((prev or {}).get("version") or (1 if prev else 0)) + 1
        if key_authority.external():  # v2: a fresh DEK for this secret and version, wrapped by the data authority
            try:
                env = key_authority.seal_envelope(value.encode(), _secret_aad(name, version))
            except key_authority.KeyAuthorityError as ex:
                raise VaultError(str(ex)) from ex
        else:  # v1 (legacy): AES-256-GCM under the KEK-derived vault key, the name as associated data
            nonce = os.urandom(12)
            env = {"nonce": base64.b64encode(nonce).decode(),
                   "ct": base64.b64encode(AESGCM(_key()).encrypt(nonce, value.encode(), name.encode())).decode()}
        e = {**env,
             "kind": KNOWN.get(name, "custom"), "fp": fingerprint(value),
             "created": prev["created"] if prev else int(time.time()), "updated": int(time.time()),
             "status": "active", "version": version,
             "service": (service if service is not None else (prev or {}).get("service")) or KNOWN.get(name, "custom"),
             "readers": readers if readers is not None else (prev or {}).get("readers") or [],
             "expires": expires if expires is not None else ((prev or {}).get("expires") if live_prev else None)}
        if prev and prev.get("fp") and prev.get("fp") != e["fp"]:
            e["previous_fp"] = prev["fp"]
        _sign_entry(name, e)
        _audit(d, name, _action or ("replace" if live_prev else "set"), actor, version=e["version"], fp=e["fp"])
        d["secrets"][name] = e
        _save(d)
    _remember(name, value)
    return describe(name)


# Built-in readers: the server component that owns each system secret may read it without a stored policy (no
# migration of existing vault files). Everything else is readable only by the owner or a principal the owner listed.
SYSTEM_READERS = {
    "google": ("server:google",), "telegram": ("server:telegram",), "whatsapp": ("server:whatsapp",),
    "search": ("server:providers",), "models": ("server:providers",), "research": ("server:providers",),
    "github": ("server:providers",),
}
NAME_READERS = {
    "GOOGLE_ACCOUNT": ("server:google", "server:monitor"),
    "OWNER_TELEGRAM_ID": ("server:auth",), "TELEGRAM_BOT_USERNAME": ("server:auth",),
    "AUTH_SESSIONS": ("server:auth",), "OWNER_PROFILE": ("server:auth",),
}
PREFIX_READERS = (("ACCT_", ("server:accounts",)), ("MCP_", ("server:mcp",)))


def readers_of(name: str, e: dict | None = None) -> list[str]:
    """Who may read `name` besides the owner: the stored policy plus the built-in reader of a system secret."""
    out = set((e or {}).get("readers") or [])
    out.update(NAME_READERS.get(name, ()))
    out.update(SYSTEM_READERS.get(KNOWN.get(name, ""), ()))
    for pre, who in PREFIX_READERS:
        if name.startswith(pre):
            out.update(who)
    return sorted(out)


def _decrypt(name: str, e: dict) -> str:
    """Private. Only access() and read() call it, after the policy check and the audit entry (a test enforces it)."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    try:
        if e.get("v") == 2:
            v = key_authority.open_envelope(e, _secret_aad(name, int(e.get("version") or 1))).decode()
        else:
            v = AESGCM(_key()).decrypt(base64.b64decode(e["nonce"]), base64.b64decode(e["ct"]), name.encode()).decode()
    except InvalidTag as ex:
        raise VaultError("vault_key_mismatch") from ex  # AGOS_BYOK_KEK changed, or the file was edited
    except key_authority.KeyAuthorityError as ex:
        raise VaultError(str(ex)) from ex  # the authority refused or is unreachable: no fallback
    _remember(name, v)
    return v


def exists(name: str) -> bool:
    """Whether an active, unexpired value is stored. Metadata only: nothing is decrypted."""
    if not configured():
        return False
    e = _load()["secrets"].get(name)
    return bool(e and e.get("ct") and e.get("status", "active") == "active"
                and not (e.get("expires") and e["expires"] <= time.time()))


def access(name: str, principal: str, purpose: str) -> str:
    """The only read: policy-checked and audited (see the module docstring). Raises VaultError: not_found, revoked,
    expired, forbidden, audit_unavailable, vault_not_configured. The audit entry is written before decryption."""
    if not PRINCIPAL.match(principal or ""):
        raise VaultError("bad_principal")
    if not configured():
        raise VaultError("vault_not_configured")
    purpose = " ".join(str(purpose or "").split())[:80] or "unspecified"
    with _locked():  # load, check, audit and decrypt as one step against revoke/policy changes (see _locked)
        e = _load()["secrets"].get(name)
        why = None
        if not e:
            why = "not_found"
        elif e.get("status", "active") == "revoked" or not e.get("ct"):
            why = "revoked"
        elif e.get("expires") and e["expires"] <= time.time():
            why = "expired"
        elif key_authority.external() and e.get("v", 1) != 2 and key_authority.legacy_kek() is None:
            why = "needs_migration"  # a v1 entry and the migration window is closed: the KEK is not used
        elif not _entry_ok(name, e):
            why = "tampered"  # external mode: metadata or ciphertext changed outside the vault
        elif principal != "owner" and principal not in readers_of(name, e):
            why = "forbidden"
        _append_audit({"name": name, "action": "read" if not why else "read_refused", "at": int(time.time()),
                       "actor": principal[:24], "purpose": purpose, **({"reason": why} if why else {})})
        if why:
            raise VaultError(why)
        return _decrypt(name, e)


def read(name: str, principal: str, purpose: str) -> str | None:
    """access(), but None when there is simply no usable value (not set, revoked, expired, vault off). A refusal
    (forbidden) and an unwritable audit still raise: those are never treated as "not configured"."""
    try:
        return access(name, principal, purpose)
    except VaultError as e:
        if str(e) in ("not_found", "revoked", "expired", "vault_not_configured"):
            return None
        raise


def rotate(name: str, value: str, actor: str = "owner", expires: int | None = None) -> dict:
    """A new value for an existing secret: version + 1, the old fingerprint kept as previous_fp."""
    with _locked():  # the check and the write see the same entry (a revoke in between cannot be overwritten)
        e = _load()["secrets"].get(name)
        if not e or not e.get("ct"):
            raise VaultError("not_found")
        if fingerprint((value or "").strip()) == e.get("fp"):
            raise VaultError("same_value")
        return put(name, value, actor, expires=expires, _action="rotate")


def revoke(name: str, actor: str = "owner", reason: str = "") -> bool:
    """Deletes the ciphertext, keeps a tombstone (name, fingerprint, revoked_at). Later reads are refused."""
    with _locked():
        d = _load()
        e = d["secrets"].get(name)
        if not e or not e.get("ct"):
            return False
        _audit(d, name, "revoke", actor, reason=reason[:120] or None)
        for k in ("nonce", "ct", "wdek"):
            e.pop(k, None)
        e.update(status="revoked", revoked_at=int(time.time()), updated=int(time.time()))
        _sign_entry(name, e)
        _save(d)
    # values stay in _SEEN on purpose: a revoked value must still be redacted if it shows up somewhere
    return True


def set_policy(name: str, actor: str = "owner", *, service: str | None = None, readers: list | None = None,
               expires: int | None = None, clear_expiry: bool = False) -> dict:
    """Who may read a secret (principals), the service it belongs to, and when it expires. Audited."""
    if readers is not None and (not isinstance(readers, list) or not all(PRINCIPAL.match(str(r)) for r in readers)):
        raise VaultError("bad_readers")
    if expires is not None and (not isinstance(expires, int) or expires <= int(time.time())):
        raise VaultError("bad_expiry")
    if service is not None and not re.match(r"^[a-z0-9_.:-]{1,60}$", service):
        raise VaultError("bad_service")
    with _locked():
        d = _load()
        e = d["secrets"].get(name)
        if not e or not e.get("ct"):
            raise VaultError("not_found")
        if readers is not None:
            e["readers"] = sorted(set(readers))
        if service is not None:
            e["service"] = service
        if expires is not None or clear_expiry:
            e["expires"] = None if clear_expiry else expires
        _audit(d, name, "policy", actor, readers=",".join(e.get("readers") or []) or "-", service=e.get("service"),
               expires=e.get("expires"))
        e["updated"] = int(time.time())
        _sign_entry(name, e)
        _save(d)
    return describe(name)


def expiring(within_s: int = 86_400, now: float | None = None) -> list[dict]:
    """Active secrets whose expiry is within `within_s` (or past): the notifier tells the owner once."""
    now = now or time.time()
    out = []
    for n, e in _load()["secrets"].items():
        if e.get("ct") and e.get("expires") and e["expires"] - now <= within_s:
            out.append({**describe(n), "expired": e["expires"] <= now})
    return out


def delete(name: str, actor: str = "owner") -> bool:
    with _locked():
        d = _load()
        if name not in d["secrets"]:
            return False
        _audit(d, name, "delete", actor)
        del d["secrets"][name]
        _save(d)
    return True


def describe(name: str) -> dict | None:
    e = _load()["secrets"].get(name)
    if not e:
        return None
    return {"name": name, "kind": e["kind"], "fingerprint": e["fp"], "created": e["created"], "updated": e["updated"],
            "status": e.get("status", "active"), "version": int(e.get("version") or 1), "service": e.get("service", e["kind"]),
            "readers": list(e.get("readers") or []), "effective_readers": readers_of(name, e),
            "expires": e.get("expires"), "revoked_at": e.get("revoked_at")}


def listing() -> list[dict]:
    d = _load()
    return [describe(n) for n in sorted(d["secrets"])]


def audit(limit: int = 50) -> list[dict]:
    return list(reversed(_load()["audit"][-limit:]))


def access_log(limit: int = 200) -> list[dict]:
    """The append-only audit (reads included), newest first."""
    try:
        with open(audit_path(), encoding="utf-8") as f:
            lines = f.readlines()[-limit:]
    except FileNotFoundError:
        return []
    out = []
    for ln in reversed(lines):
        try:
            out.append(json.loads(ln))
        except ValueError:
            out.append({"action": "corrupt_line"})
    return out


def status() -> dict:
    if not configured():
        return {"enabled": False, "note": "AGOS_BYOK_KEK غير مضبوط"}
    try:
        return {"enabled": True, "count": len(_load()["secrets"])}
    except VaultError as e:
        return {"enabled": True, "error": str(e)}


# ------------------------------------------------------------------ migration and rotation (app/key_migration.py)
def file_mark() -> tuple | None:
    """(size, mtime_ns) of the vault file, None when absent. Metadata only (the inventory's concurrent-write check)."""
    try:
        st = os.stat(path())
    except FileNotFoundError:
        return None
    return st.st_size, st.st_mtime_ns


def inventory(now: float | None = None) -> dict:
    """Read-only (no lock file is created, nothing is written): every entry classified. v2_ok: v2 with a seal that
    verifies. legacy_active: v1 with a value that is not expired (BLOCKS closing the window: it is readable only
    with the KEK). legacy_expired: v1 value past its expiry (unreadable anyway, migrated by --apply). legacy_tombstone:
    v1 revoked/deleted without a value. legacy_undecryptable: v1 that the legacy key does not open (inside the window).
    bad_seal: v2 whose seal does not verify (tampered)."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    now = time.time() if now is None else now
    out = {"v2_ok": 0, "legacy_active": 0, "legacy_expired": 0, "legacy_tombstone": 0,
           "legacy_undecryptable": [], "bad_seal": []}
    if not os.path.exists(path()):
        out["file"] = "absent"
        return out
    with key_authority.read_lock(path() + ".lock"):
        d = _load()
    old = key_authority.legacy_subkey(b"agos-vault-v1")
    for name, e in sorted(d["secrets"].items()):
        if e.get("v") == 2 or e.get("mac"):
            if e.get("mac") and _entry_ok(name, e):
                out["v2_ok"] += 1
            else:
                out["bad_seal"].append(name)
            continue
        if not e.get("ct"):
            out["legacy_tombstone"] += 1
            continue
        if old is not None:
            try:
                AESGCM(old).decrypt(base64.b64decode(e["nonce"]), base64.b64decode(e["ct"]), name.encode())
            except Exception:  # noqa: BLE001
                out["legacy_undecryptable"].append(name)
                continue
        if e.get("expires") and e["expires"] <= now:
            out["legacy_expired"] += 1
        else:
            out["legacy_active"] += 1
    return out


def migrate_to_envelope(actor: str = "migration", *, apply: bool = False) -> dict:
    """External mode, migration window open: every v1 entry decrypted with the legacy key and rewritten as v2
    (own DEK, wrapped by the data authority, metadata signed by the integrity authority); v1 tombstones signed.
    v2 entries whose seal verifies are skipped: a second run changes nothing. An entry that is neither (v2 with a
    bad seal, v1 that does not decrypt) is reported and left as is. Dry run unless apply=True."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    if not key_authority.external():
        raise VaultError("bad_mode")
    out = {"current": 0, "migrated": 0, "unverifiable": []}
    with (_locked() if apply else key_authority.read_lock(path() + ".lock")):
        d = _load()
        for name, e in sorted(d["secrets"].items()):
            if e.get("v") == 2 or e.get("mac"):
                if e.get("mac") and _entry_ok(name, e):
                    out["current"] += 1
                else:
                    out["unverifiable"].append(name)
                continue
            if e.get("ct"):
                try:
                    v = AESGCM(_key()).decrypt(base64.b64decode(e["nonce"]), base64.b64decode(e["ct"]),
                                               name.encode())
                except (InvalidTag, KeyError, ValueError):
                    out["unverifiable"].append(name)
                    continue
                out["migrated"] += 1
                if apply:
                    try:
                        env = key_authority.seal_envelope(v, _secret_aad(name, int(e.get("version") or 1)))
                    except key_authority.KeyAuthorityError as ex:
                        raise VaultError(str(ex)) from ex
                    e.pop("nonce", None)
                    e.update(env)
                    _remember(name, v.decode())
            else:
                out["migrated"] += 1  # tombstone: only gets a seal
                if apply:
                    e["v"] = 2
            if apply:
                _sign_entry(name, e)
        if apply and out["migrated"]:
            _audit(d, "*", "migrate_envelope", actor, migrated=out["migrated"])
            _save(d)
    return out


def rewrap_all(actor: str = "rotation") -> dict:
    """After the data key was rotated in the authority: every v2 entry's DEK and every domain key rewrapped under
    the newest key version (no secret value and no store is re-encrypted). Afterwards the owner may raise the
    key's min_decryption_version, which makes ciphertexts wrapped by older versions unreadable."""
    if not key_authority.external():
        raise VaultError("bad_mode")
    n = 0
    a = key_authority.data_authority()
    with _locked():
        d = _load()
        for name, e in d["secrets"].items():
            if e.get("v") != 2 or not e.get("wdek"):
                continue
            if not _entry_ok(name, e):
                raise VaultError("tampered")
            ad = _secret_aad(name, int(e.get("version") or 1))
            try:
                nw = a.wrap(a.unwrap(e["wdek"], ad), ad)
            except key_authority.KeyAuthorityError as ex:
                raise VaultError(str(ex)) from ex
            if key_authority.wrap_version(nw) != key_authority.wrap_version(e["wdek"]):
                e["wdek"], e["kid"] = nw, a.key_id()
                _sign_entry(name, e)
                n += 1
        if n:
            _audit(d, "*", "rewrap", actor, count=n)
            _save(d)
    try:
        k = key_authority.rewrap_keyring()
    except key_authority.KeyAuthorityError as ex:
        raise VaultError(str(ex)) from ex
    return {"entries": n, "domain_keys": k}


def accept_restore(actor: str, reason: str) -> dict:
    """The owner's explicit decision to keep the vault file as it is now (after a restore from a backup that the
    anchor refuses as a rollback). Audited first; the anchor is advanced by CAS to a new seq that chains this
    content (app/anchor.accept_restore); the file is re-sealed. Returns the signed receipt (no value in it).
    CLI: python -m app.anchor_cli --accept-restore vault --actor owner --reason "...". Never automatic."""
    if not str(reason or "").strip() or not str(actor or "").strip():
        raise ValueError("an actor and a reason are required")
    with _locked():
        try:
            with open(path(), encoding="utf-8") as f:
                d = json.load(f)
        except FileNotFoundError:
            d = {"version": 1, "secrets": {}, "audit": []}
        except ValueError as e:
            raise VaultError("vault_corrupt") from e
        d.setdefault("secrets", {})
        d.setdefault("audit", [])
        _append_audit({"name": "*", "action": "accept_restore", "at": int(time.time()), "actor": actor[:24],
                       "reason": reason[:120]})
        try:
            seal, receipt = anchor.accept_restore(ANCHOR_STREAM, _content_digest(d), actor, reason)
        except anchor.AnchorError as e:
            raise VaultError(f"vault_{e}") from e
        d["anchor"] = seal
        _write(d)
    return receipt


def anchor_init() -> dict:
    """Seals the existing vault now (AGOS_ANCHOR=vault-kv), so that an older copy is refused from this point on
    (otherwise the first change seals it). Idempotent: an already sealed vault is left as it is. Returns the anchor's
    {seq, head} only. CLI: python -m app.anchor_cli --init vault."""
    if not anchor.enforced():
        raise VaultError("vault_anchor_not_configured")
    with _locked():
        d = _load()  # checked: an unsealed file with an existing anchor is refused here (use accept_restore)
        if d.get("anchor") is None:
            _save(d)
    return {"stream": ANCHOR_STREAM, "anchor": anchor.current(ANCHOR_STREAM)}


# ---- injected into the orchestrator (app/ports.py) -------------------------------------------------------------
# The module is the interface: attributes are read at call time, so a monkeypatched function is the one run.
class _Interface:
    """This module as the interface: every attribute is read from the module globals at call time."""
    __slots__ = ()

    def __getattr__(self, attr):
        try:
            return globals()[attr]
        except KeyError:
            raise AttributeError(attr) from None


_ports.install_vault(_Interface())
