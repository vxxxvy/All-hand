"""AGOS secrets vault: write-only secrets for the instance's integrations (Google OAuth, WhatsApp Cloud API, search keys).

- Stored in one file (AGOS_VAULT_PATH, default /data/vault/vault.json) on a volume only the app mounts. Each value is
  encrypted with AES-256-GCM under a key derived from AGOS_BYOK_KEK (HKDF-SHA256, info "agos-vault-v1"). The key never
  touches the disk or the database; the secret name is bound as associated data, so a ciphertext cannot be moved to
  another name.
- Nothing returns a value through the API: listing shows the name, kind, when it was set and a short fingerprint
  (first 8 hex of SHA-256), so the owner can tell which key is stored without revealing it.
- Every change is appended to an audit log (name, action, time, actor fingerprint), never the value.
- get() is for server-side use only (the OAuth exchange, sending mail). Tools and agents do not get a vault tool.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import tempfile
import threading
import time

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
_LOCK = threading.Lock()


class VaultError(Exception):
    pass


def path() -> str:
    return os.environ.get("AGOS_VAULT_PATH", "/data/vault/vault.json")


def configured() -> bool:
    return len(os.environ.get("AGOS_BYOK_KEK", "")) >= 32


def _key() -> bytes:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    kek = os.environ.get("AGOS_BYOK_KEK", "")
    if len(kek) < 32:
        raise VaultError("vault_not_configured")
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=b"agos-vault", info=b"agos-vault-v1").derive(kek.encode())


def subkey(info: bytes) -> bytes:
    """A separate AES-256 key for another encrypted store (e.g. browser sessions), derived from the same KEK with
    its own HKDF info, so a ciphertext from one store can never be decrypted as the other."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    kek = os.environ.get("AGOS_BYOK_KEK", "")
    if len(kek) < 32 or info == b"agos-vault-v1":
        raise VaultError("vault_not_configured")
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=b"agos-vault", info=info).derive(kek.encode())


def _load() -> dict:
    try:
        with open(path(), encoding="utf-8") as f:
            d = json.load(f)
    except FileNotFoundError:
        return {"version": 1, "secrets": {}, "audit": []}
    except ValueError as e:
        raise VaultError("vault_corrupt") from e
    d.setdefault("secrets", {})
    d.setdefault("audit", [])
    return d


def _save(d: dict) -> None:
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


def _audit(d: dict, name: str, action: str, actor: str) -> None:
    d["audit"].append({"name": name, "action": action, "at": int(time.time()), "actor": actor[:12]})
    d["audit"] = d["audit"][-500:]


def put(name: str, value: str, actor: str = "owner") -> dict:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    if not NAME.match(name or ""):
        raise VaultError("bad_name")
    value = (value or "").strip()
    if not value or len(value) > MAX_VALUE:
        raise VaultError("bad_value")
    nonce = os.urandom(12)
    ct = AESGCM(_key()).encrypt(nonce, value.encode(), name.encode())
    with _LOCK:
        d = _load()
        prev = d["secrets"].get(name)
        d["secrets"][name] = {"nonce": base64.b64encode(nonce).decode(), "ct": base64.b64encode(ct).decode(),
                              "kind": KNOWN.get(name, "custom"), "fp": fingerprint(value),
                              "created": prev["created"] if prev else int(time.time()), "updated": int(time.time())}
        _audit(d, name, "replace" if prev else "set", actor)
        _save(d)
    return describe(name)


def get(name: str) -> str | None:
    """Server-side only. Never pass the result to an agent, a log, an event or a response."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    if not configured():
        return None
    e = _load()["secrets"].get(name)
    if not e:
        return None
    try:
        return AESGCM(_key()).decrypt(base64.b64decode(e["nonce"]), base64.b64decode(e["ct"]), name.encode()).decode()
    except InvalidTag as ex:
        raise VaultError("vault_key_mismatch") from ex  # AGOS_BYOK_KEK changed, or the file was edited


def delete(name: str, actor: str = "owner") -> bool:
    with _LOCK:
        d = _load()
        if name not in d["secrets"]:
            return False
        del d["secrets"][name]
        _audit(d, name, "delete", actor)
        _save(d)
    return True


def describe(name: str) -> dict | None:
    e = _load()["secrets"].get(name)
    if not e:
        return None
    return {"name": name, "kind": e["kind"], "fingerprint": e["fp"], "created": e["created"], "updated": e["updated"]}


def listing() -> list[dict]:
    d = _load()
    return [describe(n) for n in sorted(d["secrets"])]


def audit(limit: int = 50) -> list[dict]:
    return list(reversed(_load()["audit"][-limit:]))


def status() -> dict:
    if not configured():
        return {"enabled": False, "note": "AGOS_BYOK_KEK غير مضبوط"}
    try:
        return {"enabled": True, "count": len(_load()["secrets"])}
    except VaultError as e:
        return {"enabled": True, "error": str(e)}
