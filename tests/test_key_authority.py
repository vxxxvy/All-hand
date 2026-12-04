"""External key authority (app/key_authority.py, ADR-0001): adversarial tests.

Every test runs twice when a sandbox Vault is available:
- "double": an in-process stand-in with the same contract (keys generated per test, never derived from the KEK).
  Deterministic; proves the app's logic, NOT the integration.
- "transit": a real HashiCorp Vault Transit server (dev mode, throwaway, AGOS_TEST_VAULT_ADDR +
  AGOS_TEST_VAULT_ROOT_TOKEN). The root token is used only by the test harness to create a mount, two keys, two
  policies and two short-lived scoped tokens; the app only ever sees the scoped tokens. This is a sandbox
  integration, not the production authority (that one is the owner's, docs/architecture/ADR-0001...).
"""
import base64
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import time

import httpx
import ops_env
import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app import accounts, effects, key_migration, mail_otp, operations, receipts, store, tg_state, vault
from app import browser_sessions as bs
from app import key_authority as ka

KEK = ops_env.KEK
VALUE = "operational-test-value-0123456789"
VAULT_ADDR = os.environ.get("AGOS_TEST_VAULT_ADDR", "")
VAULT_ROOT = os.environ.get("AGOS_TEST_VAULT_ROOT_TOKEN", "")


# ------------------------------------------------------------------ in-process double (same contract)
class _DoubleState:
    def __init__(self):
        self.data = {1: AESGCM.generate_key(bit_length=256)}
        self.integ = {1: secrets.token_bytes(32)}
        self.min_dec = 1
        self.down = False
        self.denied = False
        self.calls = []

    def gate(self, op):
        self.calls.append(op)
        if self.down:
            raise ka.KeyAuthorityError("kms_unavailable")
        if self.denied:
            raise ka.KeyAuthorityError("kms_denied")


class _DoubleData:
    def __init__(self, st):
        self.st = st

    def check(self):
        pass

    def key_id(self):
        return "double:agos-data"

    def wrap(self, dek, ad):
        self.st.gate("encrypt")
        v = max(self.st.data)
        n = os.urandom(12)
        return f"vault:v{v}:" + base64.b64encode(n + AESGCM(self.st.data[v]).encrypt(n, dek, ad)).decode()

    def unwrap(self, wrapped, ad):
        self.st.gate("decrypt")
        _, ver, b = wrapped.split(":", 2)
        v = int(ver[1:])
        if v < self.st.min_dec or v not in self.st.data:
            raise ka.KeyAuthorityError("kms_rejected")
        raw = base64.b64decode(b)
        try:
            return AESGCM(self.st.data[v]).decrypt(raw[:12], raw[12:], ad)
        except InvalidTag as e:
            raise ka.KeyAuthorityError("kms_rejected") from e


class _DoubleIntegrity:
    def __init__(self, st):
        self.st = st

    def check(self):
        pass

    def key_id(self):
        return "double:agos-integrity"

    def mac(self, msg):
        self.st.gate("hmac")
        v = max(self.st.integ)
        return f"vault:v{v}:" + base64.b64encode(hmac.new(self.st.integ[v], msg, hashlib.sha256).digest()).decode()

    def verify(self, msg, tag):
        self.st.gate("verify")
        if not isinstance(tag, str) or not tag.startswith("vault:v"):
            return False
        v = int(tag.split(":")[1][1:])
        if v not in self.st.integ:
            return False
        exp = base64.b64encode(hmac.new(self.st.integ[v], msg, hashlib.sha256).digest()).decode()
        return hmac.compare_digest(tag.split(":", 2)[2], exp)


class DoubleCtl:
    kind = "double"

    def __init__(self, monkeypatch):
        self.st = _DoubleState()
        monkeypatch.setattr(ka, "TransitData", lambda: _DoubleData(self.st))
        monkeypatch.setattr(ka, "TransitIntegrity", lambda: _DoubleIntegrity(self.st))

    def rotate_data(self):
        self.st.data[max(self.st.data) + 1] = AESGCM.generate_key(bit_length=256)

    def min_decrypt(self, v):
        self.st.min_dec = v

    def latest(self):
        return max(self.st.data)

    def down(self, monkeypatch):
        self.st.down = True

    def deny_data(self, monkeypatch):
        self.st.denied = True


# ------------------------------------------------------------------ real Vault Transit (sandbox)
class TransitCtl:
    kind = "transit"

    def __init__(self, monkeypatch, tmp_path):
        self.mount = "t" + secrets.token_hex(5)
        self._root("post", f"sys/mounts/{self.mount}", {"type": "transit"})
        self._root("post", f"{self.mount}/keys/agos-data", {"type": "aes256-gcm96"})
        self._root("post", f"{self.mount}/keys/agos-integrity", {"type": "hmac", "key_size": 32})
        m = self.mount
        self._root("post", f"sys/policies/acl/{m}-data", {"policy": (
            f'path "{m}/encrypt/agos-data" {{ capabilities = ["update"] }}\n'
            f'path "{m}/decrypt/agos-data" {{ capabilities = ["update"] }}\n')})
        self._root("post", f"sys/policies/acl/{m}-integrity", {"policy": (
            f'path "{m}/hmac/agos-integrity" {{ capabilities = ["update"] }}\n'
            f'path "{m}/verify/agos-integrity" {{ capabilities = ["update"] }}\n')})
        self.data_token = self._token(f"{m}-data")
        self.integ_token = self._token(f"{m}-integrity")
        self.dtf, self.itf = tmp_path / "kms_data.token", tmp_path / "kms_integrity.token"
        self.dtf.write_text(self.data_token)
        self.itf.write_text(self.integ_token)
        for k, v in {"AGOS_KMS_ADDR": VAULT_ADDR, "AGOS_KMS_MOUNT": m, "AGOS_KMS_DATA_TOKEN_FILE": str(self.dtf),
                     "AGOS_KMS_INTEGRITY_TOKEN_FILE": str(self.itf), "AGOS_KMS_ALLOW_HTTP": "1"}.items():
            monkeypatch.setenv(k, v)

    def _root(self, method, path, body=None):
        r = httpx.request(method, f"{VAULT_ADDR}/v1/{path}", json=body, headers={"X-Vault-Token": VAULT_ROOT},
                          timeout=10)
        assert r.status_code in (200, 204), (path, r.status_code)
        return r.json() if r.content else {}

    def _token(self, policy):
        r = self._root("post", "auth/token/create", {"policies": [policy], "ttl": "15m", "no_default_policy": True,
                                                     "renewable": False})
        return r["auth"]["client_token"]

    def rotate_data(self):
        self._root("post", f"{self.mount}/keys/agos-data/rotate")

    def min_decrypt(self, v):
        self._root("post", f"{self.mount}/keys/agos-data/config", {"min_decryption_version": v})

    def latest(self):
        return int(self._root("get", f"{self.mount}/keys/agos-data")["data"]["latest_version"])

    def down(self, monkeypatch):
        monkeypatch.setenv("AGOS_KMS_ADDR", "http://127.0.0.1:9")  # nothing listens: connection refused

    def deny_data(self, monkeypatch):
        self._root("post", "auth/token/revoke", {"token": self.data_token})

    def as_token(self, token, method, path, body=None):
        return httpx.request(method, f"{VAULT_ADDR}/v1/{path}", json=body, headers={"X-Vault-Token": token},
                             timeout=10).status_code


BACKENDS = ["double"] + (["transit"] if VAULT_ADDR and VAULT_ROOT else [])
if os.environ.get("AGOS_REQUIRE_KMS_IT") == "1":  # CI: the sandbox integration must run, never skip
    assert "transit" in BACKENDS, "AGOS_REQUIRE_KMS_IT=1 but no sandbox Vault (AGOS_TEST_VAULT_ADDR/ROOT_TOKEN)"


@pytest.fixture(params=BACKENDS)
def kms(request, tmp_path, monkeypatch):
    ops_env.setup(tmp_path, monkeypatch)
    ka.clear_cache()
    ctl = DoubleCtl(monkeypatch) if request.param == "double" else TransitCtl(monkeypatch, tmp_path)
    monkeypatch.setenv("AGOS_KEY_AUTHORITY", ka.TRANSIT)
    monkeypatch.setenv("AGOS_ENV", "test")
    monkeypatch.delenv("AGOS_KEY_LEGACY_READ", raising=False)
    for v in ("AGOS_TG_STATE_PATH", "AGOS_EFFECTS_PATH", "AGOS_KEYRING_PATH", "AGOS_KEY_CLOSURE_PATH"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setattr(store, "URL", "")  # tg_state/effects on their SQLite files under tmp_path, never a database
    tg_state.reset()
    effects.reset()
    # a fresh external instance: the inventory is empty, so the closure can be attested (the runtime refuses to
    # run with the window closed without it; tests that need the unattested state remove it)
    assert key_migration.close_check(attest=True, ack_effects=False)["safe_to_close"] is True
    yield ctl
    ka.clear_cache()
    operations.reset()
    tg_state.reset()
    effects.reset()


def _vault_file():
    with open(vault.path(), encoding="utf-8") as f:
        return json.load(f)


def _write_vault(d):
    with open(vault.path(), "w", encoding="utf-8") as f:
        json.dump(d, f)


def _legacy(info: bytes) -> bytes:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=b"agos-vault", info=info).derive(KEK.encode())


# ------------------------------------------------------------------ KEK compromise
def test_kek_alone_does_not_decrypt_a_v2_secret(kms):
    """The attacker has AGOS_BYOK_KEK and the vault file. Every key derivable from the KEK fails on the
    ciphertext and on the wrapped DEK; the value is not in the file."""
    vault.put("TAVILY_API_KEY", VALUE)
    e = _vault_file()["secrets"]["TAVILY_API_KEY"]
    assert e["v"] == 2 and e["wdek"].startswith("vault:v") and VALUE not in json.dumps(_vault_file())
    nonce, ct = base64.b64decode(e["nonce"]), base64.b64decode(e["ct"])
    for info in (b"agos-vault-v1", b"agos-operations-receipts-hmac-v1", b"agos-accounts-v1", b"agos-vault"):
        for ad in (b"TAVILY_API_KEY", vault._secret_aad("TAVILY_API_KEY", 1), b""):
            with pytest.raises(InvalidTag):
                AESGCM(_legacy(info)).decrypt(nonce, ct, ad)
    assert vault.access("TAVILY_API_KEY", "server:providers", "test") == VALUE


def test_kek_is_not_used_at_runtime(kms, monkeypatch):
    """With the window closed, nothing reaches the KEK even when it is still in the environment, and the instance
    works with no KEK at all."""
    assert ka.legacy_kek() is None and ka.legacy_subkey(b"agos-vault-v1") is None
    monkeypatch.delenv("AGOS_BYOK_KEK")
    assert vault.configured()
    vault.put("BRAVE_API_KEY", VALUE)
    assert vault.access("BRAVE_API_KEY", "server:providers", "t") == VALUE
    op = operations.create("registration", "x")
    assert operations.verify(op["id"]) == (True, None)
    assert ka.status()["kek_in_environment"] is False


def test_receipt_forged_with_the_kek_is_rejected(kms):
    """The attacker edits an operation and re-signs row and receipts with the KEK-derived receipt key (what
    protected them before this change). The external integrity authority does not accept it."""
    op = operations.create("registration", "x")
    operations.receipt(op["id"], "step", True, input="a", output="b")
    k = _legacy(operations.RECEIPT_KEY_INFO)
    c = sqlite3.connect(operations.path())
    _, recs = c.execute("select status, receipts from ops where id=?", (op["id"],)).fetchone()
    recs = json.loads(recs)
    for r in recs:
        r["mac"] = hmac.new(k, f"agos-receipt|{op['id']}|{r['hash']}".encode(), hashlib.sha256).hexdigest()
    row = operations.get(op["id"])
    row.update(status="awaiting_owner", receipts=recs)
    forged = hmac.new(k, operations._row_msg(row), hashlib.sha256).hexdigest()
    c.execute("update ops set status='awaiting_owner', receipts=?, seal=? where id=?", (json.dumps(recs), forged, op["id"]))
    c.commit()
    c.close()
    assert operations.verify(op["id"])[0] is False
    with pytest.raises(operations.OpError, match="tampered"):
        operations.update_data(op["id"], {"x": 1})


# ------------------------------------------------------------------ AAD / binding
def test_ciphertext_moved_to_another_name_fails(kms):
    vault.put("BRAVE_API_KEY", VALUE)
    vault.put("TAVILY_API_KEY", "another-test-value-9876543210")
    d = _vault_file()
    a, b = d["secrets"]["BRAVE_API_KEY"], d["secrets"]["TAVILY_API_KEY"]
    for f in ("ct", "wdek", "nonce"):
        a[f] = b[f]
    _write_vault(d)
    with pytest.raises(vault.VaultError, match="tampered"):  # the metadata seal catches the swap
        vault.access("BRAVE_API_KEY", "owner", "t")
    # even an insider who can also make the integrity authority sign the edited entry: the AAD binds the name
    a2 = dict(a)
    vault._sign_entry("BRAVE_API_KEY", a2)
    d["secrets"]["BRAVE_API_KEY"] = a2
    _write_vault(d)
    with pytest.raises(vault.VaultError, match="kms_rejected|envelope_mismatch"):
        vault.access("BRAVE_API_KEY", "owner", "t")


def test_ciphertext_from_another_environment_fails(kms, monkeypatch):
    vault.put("BRAVE_API_KEY", VALUE)
    monkeypatch.setenv("AGOS_ENV", "production")
    ka.clear_cache()
    with pytest.raises(vault.VaultError, match="legacy_closure_invalid"):  # the closure is per environment too
        vault.access("BRAVE_API_KEY", "owner", "t")
    ka.write_closure("test", {})  # even with a closure for "production": the AAD binds the environment
    with pytest.raises(vault.VaultError, match="tampered|kms_rejected|envelope_mismatch"):
        vault.access("BRAVE_API_KEY", "owner", "t")


def test_older_version_ciphertext_under_newer_metadata_fails(kms):
    vault.put("BRAVE_API_KEY", VALUE)
    old = dict(_vault_file()["secrets"]["BRAVE_API_KEY"])
    vault.rotate("BRAVE_API_KEY", "rotated-test-value-0123456789")
    d = _vault_file()
    e = d["secrets"]["BRAVE_API_KEY"]
    for f in ("ct", "wdek", "nonce"):
        e[f] = old[f]
    vault._sign_entry("BRAVE_API_KEY", e)  # even re-signed: version 2 metadata does not open a version 1 blob
    _write_vault(d)
    with pytest.raises(vault.VaultError, match="kms_rejected|envelope_mismatch"):
        vault.access("BRAVE_API_KEY", "owner", "t")


def test_edited_reader_policy_is_detected(kms):
    vault.put("CUSTOM_TOKEN", VALUE, readers=["server:mcp"])
    d = _vault_file()
    d["secrets"]["CUSTOM_TOKEN"]["readers"] = ["server:mcp", "server:monitor"]
    _write_vault(d)
    for who in ("server:monitor", "server:mcp", "owner"):
        with pytest.raises(vault.VaultError, match="tampered"):
            vault.access("CUSTOM_TOKEN", who, "t")


def test_revoked_entry_cannot_be_resurrected_by_editing_status(kms):
    vault.put("BRAVE_API_KEY", VALUE)
    live = dict(_vault_file()["secrets"]["BRAVE_API_KEY"])
    vault.revoke("BRAVE_API_KEY")
    d = _vault_file()
    d["secrets"]["BRAVE_API_KEY"] = {**d["secrets"]["BRAVE_API_KEY"], "status": "active", "ct": live["ct"],
                                     "wdek": live["wdek"], "nonce": live["nonce"]}
    _write_vault(d)
    with pytest.raises(vault.VaultError, match="tampered"):
        vault.access("BRAVE_API_KEY", "owner", "t")


# ------------------------------------------------------------------ fail closed
def test_authority_unavailable_fails_closed_without_fallback(kms, monkeypatch):
    vault.put("BRAVE_API_KEY", VALUE)
    op = operations.create("registration", "x")
    monkeypatch.setenv("AGOS_KEY_LEGACY_READ", "1")  # even with the KEK usable for legacy reads
    ka.clear_cache()
    kms.down(monkeypatch)
    with pytest.raises(vault.VaultError, match="kms_unavailable"):
        vault.access("BRAVE_API_KEY", "owner", "t")
    with pytest.raises(vault.VaultError, match="kms_unavailable"):
        vault.put("TAVILY_API_KEY", VALUE)
    with pytest.raises(operations.OpError, match="no_receipt_key"):
        operations.create("registration", "y")
    with pytest.raises(operations.OpError, match="no_receipt_key"):
        operations.update_data(op["id"], {"x": 1})
    with pytest.raises(vault.VaultError, match="kms_unavailable"):
        vault.subkey(accounts.KEY_INFO)


def test_refused_token_fails_closed(kms, monkeypatch):
    vault.put("BRAVE_API_KEY", VALUE)
    ka.clear_cache()
    kms.deny_data(monkeypatch)
    with pytest.raises(vault.VaultError, match="kms_denied"):
        vault.access("BRAVE_API_KEY", "owner", "t")


def test_plain_http_to_a_remote_authority_is_refused(monkeypatch, tmp_path):
    tf = tmp_path / "t"
    tf.write_text("x")
    monkeypatch.setenv("AGOS_KMS_ADDR", "http://kms.example:8200")
    monkeypatch.setenv("AGOS_KMS_DATA_TOKEN_FILE", str(tf))
    monkeypatch.delenv("AGOS_KMS_ALLOW_HTTP", raising=False)
    with pytest.raises(ka.KeyAuthorityError, match="kms_not_configured"):
        ka.TransitData().check()


# ------------------------------------------------------------------ rotation
def test_rotation_without_rewrap_then_raising_min_version_fails_closed(kms):
    vault.put("BRAVE_API_KEY", VALUE)
    kms.rotate_data()
    kms.min_decrypt(kms.latest())
    ka.clear_cache()
    with pytest.raises(vault.VaultError, match="kms_rejected"):
        vault.access("BRAVE_API_KEY", "owner", "t")


def test_rotation_with_rewrap_keeps_everything_readable(kms):
    vault.put("BRAVE_API_KEY", VALUE)
    with accounts._LOCK:
        accounts._save({"version": 1, "accounts": {}})
    kms.rotate_data()
    vault.put("TAVILY_API_KEY", "after-rotation-value-0123456789")
    res = vault.rewrap_all()
    assert res["entries"] == 1 and res["domain_keys"] >= 1
    kms.min_decrypt(kms.latest())
    ka.clear_cache()
    assert vault.access("BRAVE_API_KEY", "owner", "t") == VALUE
    assert vault.access("TAVILY_API_KEY", "owner", "t") == "after-rotation-value-0123456789"
    with accounts._LOCK:
        assert accounts._load()["accounts"] == {}
    assert vault.rewrap_all() == {"entries": 0, "domain_keys": 0}  # idempotent


# ------------------------------------------------------------------ migration
def _legacy_instance(monkeypatch, tmp_path):
    """State written by today's production code path (legacy-kek)."""
    monkeypatch.setenv("AGOS_KEY_AUTHORITY", ka.LEGACY)
    vault.put("BRAVE_API_KEY", VALUE)
    vault.put("TAVILY_API_KEY", "second-test-value-0123456789")
    vault.revoke("TAVILY_API_KEY")
    op = operations.create("registration", "legacy", idem="mig-1")
    operations.receipt(op["id"], "step", True, input="a", output="b")
    bad = operations.create("registration", "tampered", idem="mig-2")
    c = sqlite3.connect(operations.path())
    c.execute("update ops set status='awaiting_owner' where id=?", (bad["id"],))  # edited outside, legacy seal now invalid
    c.commit()
    c.close()
    with accounts._LOCK:
        accounts._save({"version": 1, "accounts": {"a1": {"service": "gitlab.com"}}})
    sid = "s" + secrets.token_hex(4)
    with bs._LOCK:
        idx = bs._load()
        idx["sessions"][sid] = {"id": sid}
        bs._save(idx)
        bs._write(bs._blob_path(sid), bs._seal({"cookies": []}, b"agos-bs:" + sid.encode()))
    operations.reset()
    return op["id"], bad["id"], sid


def test_migration_is_complete_idempotent_and_does_not_launder_tampering(kms, monkeypatch, tmp_path):
    good, bad, sid = _legacy_instance(monkeypatch, tmp_path)
    monkeypatch.setenv("AGOS_KEY_AUTHORITY", ka.TRANSIT)
    # window closed: legacy entries are refused, not silently read with the KEK
    with pytest.raises(vault.VaultError, match="needs_migration"):
        vault.access("BRAVE_API_KEY", "owner", "t")
    monkeypatch.setenv("AGOS_KEY_LEGACY_READ", "1")
    dry = key_migration.run(apply=False)["inventory"]
    assert dry["vault"]["legacy_active"] == 1 and dry["vault"]["legacy_tombstone"] == 1
    assert dry["operations"]["rows_legacy_open"] == 1 and dry["operations"]["rows_unverifiable"] == [bad]
    assert _vault_file()["secrets"]["BRAVE_API_KEY"].get("v") is None  # dry run wrote nothing
    res = key_migration.run(apply=True)
    assert res["vault"]["migrated"] == 2 and res["operations"]["migrated"] == 1
    again = key_migration.run(apply=True)
    assert again["vault"] == {"current": 2, "migrated": 0, "unverifiable": []}
    assert again["operations"] == {"current": 1, "migrated": 0, "reencrypted": 0, "unverifiable": [bad]}
    assert again["after"]["needs_review"]["operations_unverifiable"] == [bad]  # reported, never laundered
    # an unverifiable row blocks the closure until it is settled explicitly (quarantine: row unchanged)
    assert key_migration.close_check(attest=True, ack_effects=False)["safe_to_close"] is False
    assert key_migration.main(["--quarantine-op", bad, "--reason", "edited outside the journal"]) == 0
    assert key_migration.close_check(attest=True, ack_effects=False)["safe_to_close"] is True
    # close the window and remove the KEK: everything migrated still works, the tampered row stays refused
    monkeypatch.delenv("AGOS_KEY_LEGACY_READ")
    monkeypatch.delenv("AGOS_BYOK_KEK")
    ka.clear_cache()
    assert vault.access("BRAVE_API_KEY", "server:providers", "t") == VALUE
    with pytest.raises(vault.VaultError, match="revoked"):
        vault.access("TAVILY_API_KEY", "owner", "t")
    assert operations.verify(good) == (True, None)
    assert operations.verify(bad)[0] is False
    with accounts._LOCK:
        assert accounts._load()["accounts"] == {"a1": {"service": "gitlab.com"}}
    assert bs._open(bs._blob_path(sid), b"agos-bs:" + sid.encode()) == {"cookies": []}
    e = _vault_file()["secrets"]["BRAVE_API_KEY"]
    assert e["v"] == 2 and e["mac"].startswith("vault:v") and VALUE not in json.dumps(_vault_file())


def test_maintenance_paths_return_no_values(kms, monkeypatch, tmp_path):
    """migrate_to_envelope/rewrap_all decrypt outside access(): they must return counts only, be audited, and be
    reachable from app/key_migration.py alone."""
    _legacy_instance(monkeypatch, tmp_path)
    monkeypatch.setenv("AGOS_KEY_AUTHORITY", ka.TRANSIT)
    monkeypatch.setenv("AGOS_KEY_LEGACY_READ", "1")
    out = json.dumps([vault.inventory(), vault.migrate_to_envelope(apply=True), vault.rewrap_all(),
                      key_migration.inventory()])
    assert VALUE not in out and "second-test-value" not in out
    assert any(a["action"] == "migrate_envelope" for a in _vault_file()["audit"])
    root = os.path.join(os.path.dirname(__file__), "..", "app")
    for d, _, fs in os.walk(root):
        for f in fs:
            if f.endswith(".py") and f not in ("vault.py", "key_migration.py"):
                src = open(os.path.join(d, f), encoding="utf-8").read()
                assert "migrate_to_envelope" not in src and "rewrap_all" not in src, f
                assert "vault.inventory" not in src, f


def test_migration_refuses_outside_the_window(kms):
    with pytest.raises(SystemExit, match="window closed"):
        key_migration.run(apply=True)


# ------------------------------------------------------------------ separation (real authority only)
def test_data_and_integrity_identities_are_separate_and_cannot_manage_keys(kms):
    if kms.kind != "transit":
        pytest.skip("needs the sandbox Vault: policies are enforced by the authority, not by the app")
    m = kms.mount
    pt = base64.b64encode(b"x" * 32).decode()
    # the data identity cannot sign; the integrity identity cannot decrypt or encrypt
    assert kms.as_token(kms.data_token, "post", f"{m}/hmac/agos-integrity", {"input": pt}) == 403
    assert kms.as_token(kms.integ_token, "post", f"{m}/encrypt/agos-data", {"plaintext": pt}) == 403
    assert kms.as_token(kms.integ_token, "post", f"{m}/decrypt/agos-data", {"ciphertext": "vault:v1:AAAA"}) == 403
    # neither can read, export, back up, rotate, reconfigure or delete a key, nor touch another mount
    for tok in (kms.data_token, kms.integ_token):
        for method, path, body in (("get", f"{m}/keys/agos-data", None),
                                   ("get", f"{m}/export/encryption-key/agos-data", None),
                                   ("get", f"{m}/backup/agos-data", None),
                                   ("post", f"{m}/keys/agos-data/rotate", {}),
                                   ("post", f"{m}/keys/agos-data/config", {"deletion_allowed": True}),
                                   ("delete", f"{m}/keys/agos-data", None),
                                   ("post", f"{m}/keys/agos-integrity/rotate", {}),
                                   ("get", "sys/mounts", None),
                                   ("post", "auth/token/create", {"policies": ["root"]})):
            assert kms.as_token(tok, method, path, body) == 403, (method, path)


def test_status_never_contains_a_token_or_key(kms):
    vault.put("BRAVE_API_KEY", VALUE)
    s = json.dumps(ka.status())
    assert ka.status()["mode"] == ka.TRANSIT
    for t in (getattr(kms, "data_token", "x" * 40), getattr(kms, "integ_token", "x" * 40), KEK, VALUE):
        assert t not in s


def test_only_key_authority_reads_the_kek():
    """Static: no module but app/key_authority.py (and the legacy effects key id) reads AGOS_BYOK_KEK."""
    root = os.path.join(os.path.dirname(__file__), "..", "app")
    hits = set()
    for d, _, fs in os.walk(root):
        for f in fs:
            if f.endswith(".py") and 'environ.get("AGOS_BYOK_KEK"' in open(os.path.join(d, f), encoding="utf-8").read():
                hits.add(f)
    assert hits <= {"key_authority.py", "effects.py"}, hits


def test_receipts_ledger_accepts_a_remote_signer():
    class S:
        def mac(self, m):
            return "vault:v1:" + hashlib.sha256(b"k" + m).hexdigest()

        def verify(self, m, t):
            return t == self.mac(m)

    led = receipts.Ledger("r1", mac_key=S())
    led.add("k", None, True)
    assert receipts.Ledger("r1", led.export(), mac_key=S()).verify() == (True, None)
    bad = led.export()
    bad[0]["mac"] = "vault:v1:00"
    with pytest.raises(receipts.LedgerBroken):
        receipts.Ledger("r1", bad, mac_key=S())


# ------------------------------------------------------------------ PR #504 review: dry run, inventory, closure gate
def _tree(root) -> dict:
    """Every file under root (lock files, -wal/-shm, temp files, metadata) with content hash, size, mode, mtime."""
    out = {}
    for d, _, fs in os.walk(root):
        for f in fs:
            p = os.path.join(d, f)
            st = os.stat(p)
            with open(p, "rb") as fh:
                out[os.path.relpath(p, root)] = (hashlib.sha256(fh.read()).hexdigest(), st.st_size, st.st_mode,
                                                 st.st_mtime_ns)
    return out


def _legacy_full(monkeypatch, tmp_path) -> dict:
    """Every store holding KEK-protected data, written by today's (legacy-kek) code path: vault, journal (one open
    registration with a started->done step, an open OTP challenge with its sealed code, a tampered row), accounts,
    an active browser session with a stored result, Telegram state (an update body and pending answers), and the
    effects ledger (a done and a started row hashed under the legacy input-MAC key)."""
    import time as _t
    good, bad, sid = _legacy_instance(monkeypatch, tmp_path)  # leaves AGOS_KEY_AUTHORITY=legacy-kek
    with bs._LOCK:
        idx = bs._load()
        idx["sessions"][sid].update(status="active", expires=_t.time() + 3600)
        rid = "r" + secrets.token_hex(4)
        idx["results"][rid] = {"session_id": sid, "run_id": "run1", "url": "https://x.example/", "created": _t.time()}
        bs._save(idx)
        bs._write(bs._result_path(rid), bs._seal({"text": "page"}, b"agos-bsr:" + rid.encode()))
    ops_env.run(operations.step(good, "fetch", _async_value({"n": 1})))
    otp = operations.create("otp", "otp", {"expires": int(_t.time()) + 600, "senders": ["x.example"]})
    code = "493817"
    operations.transition(otp["id"], "received", data={"sealed_code": operations.seal(otp["id"], code)},
                          expect="waiting")
    tg_state.reset()
    ops_env.run(tg_state.receive_update("bot1", 7, "message", {"text": "hello"}))
    ops_env.run(tg_state.set_pending(42, "owner", {"q": 1}, ttl=3600, answers={"a": "yes"}))
    tg_state.reset()
    old_id = effects._key_id(_legacy(effects.MAC_INFO))
    c = sqlite3.connect(effects.sqlite_path())
    c.execute(effects.SqliteLedger.DDL)
    for k, st in (("e-done", "done"), ("e-started", "started")):
        c.execute("insert into run_effects (key, chain, run_id, tool, side_effect, status, in_sha, in_fields, "
                  "created_at, updated_at) values (?, 'c', 'r', 'send', 'external', ?, 'x', ?, 't', 't')",
                  (k, st, json.dumps({"__key": old_id, "to": "h"})))
    c.commit()
    c.close()
    operations.reset()
    return {"good": good, "bad": bad, "sid": sid, "rid": rid, "otp": otp["id"], "code": code}


def _async_value(v):
    async def f():
        return v
    return f


def _window(monkeypatch, open_: bool):
    monkeypatch.setenv("AGOS_KEY_AUTHORITY", ka.TRANSIT)
    if open_:
        monkeypatch.setenv("AGOS_KEY_LEGACY_READ", "1")
        monkeypatch.setenv("AGOS_BYOK_KEK", KEK)
    else:
        monkeypatch.delenv("AGOS_KEY_LEGACY_READ", raising=False)
        monkeypatch.delenv("AGOS_BYOK_KEK", raising=False)
    ka.clear_cache()
    effects._MAC.clear()
    operations.reset()
    tg_state.reset()


def test_dry_run_and_inventory_write_nothing_even_without_domain_keys(kms, monkeypatch, tmp_path):
    """HIGH 1: a dry run against a legacy instance whose external domain keys do not exist yet must not create
    keyring.json, a domain key, a lock file, a -wal/-shm, or change any byte or mtime of any file."""
    _legacy_full(monkeypatch, tmp_path)
    os.remove(ka.closure_path())  # the real situation before a migration: nothing attested
    _window(monkeypatch, True)
    assert not os.path.exists(ka.keyring_path())
    for d, _, fs in os.walk(tmp_path):  # as on a volume restored from backup: no lock file exists yet either
        for f in fs:
            if f.endswith(".lock"):
                os.remove(os.path.join(d, f))
    before = _tree(tmp_path)
    dry = key_migration.run(apply=False)
    inv = key_migration.inventory()
    assert key_migration.main(["--inventory"]) == 2  # blockers remain: exit code says so
    assert _tree(tmp_path) == before
    assert not os.path.exists(ka.keyring_path()) and not os.path.exists(ka.keyring_path() + ".lock")
    # and it saw everything
    assert inv["vault"]["legacy_active"] == 1 and inv["vault"]["legacy_tombstone"] == 1
    assert inv["accounts"]["file"] == "legacy"
    assert inv["browser_sessions"]["legacy_active"] == 2  # session blob + its result
    o = inv["operations"]
    assert o["rows_legacy_open"] == 2 and o["sealed_legacy_open"] == 1 and len(o["rows_unverifiable"]) == 1
    assert inv["tg_state"]["sqlite"]["legacy_active"] == 2
    assert inv["effects"]["legacy_done_replay_conflict"] == ["e-done"]
    assert inv["effects"]["legacy_needs_settlement"] == ["e-started"]
    assert inv["safe_to_close"] is False and inv["blocking"]
    assert dry["would"]["operations_sealed"] == 1 and VALUE not in json.dumps(dry)


def test_tree_comparison_detects_an_unintended_write(kms, monkeypatch, tmp_path):
    """The comparator of the dry-run test is not vacuous: creating a domain key (what the dry run used to do),
    touching a file's mtime, or creating a lock file are all detected."""
    _legacy_full(monkeypatch, tmp_path)
    _window(monkeypatch, True)
    before = _tree(tmp_path)
    ka.domain_key(b"agos-accounts-v1")  # the creating read
    assert _tree(tmp_path) != before
    before = _tree(tmp_path)
    st = os.stat(vault.path())
    os.utime(vault.path(), ns=(st.st_atime_ns, st.st_mtime_ns + 1000))
    assert _tree(tmp_path) != before
    before = _tree(tmp_path)
    with vault._locked():
        pass
    assert _tree(tmp_path) != before or os.path.exists(vault.path() + ".lock")


def test_decryption_never_creates_a_domain_key(kms, monkeypatch, tmp_path):
    _window(monkeypatch, True)
    assert vault.subkeys(b"agos-accounts-v1") == [_legacy(b"agos-accounts-v1")]
    # every reader of an encrypted store, on data written before the migration
    n = os.urandom(12)
    tok = "v1:" + base64.b64encode(n + AESGCM(_legacy(tg_state.KEY_INFO)).encrypt(n, b'{"a":1}', b"k1")).decode()
    assert tg_state.unseal(tok, "k1") == {"a": 1}
    blob = base64.b64encode(n + AESGCM(_legacy(operations.KEY_INFO)).encrypt(n, b"123456", b"agos-op:op1")).decode()
    assert operations.unseal("op1", blob) == "123456"
    assert not os.path.exists(ka.keyring_path()) and not os.path.exists(ka.keyring_path() + ".lock")
    assert ka.domain_key(b"agos-accounts-v1", create=False) is None


def test_migration_reencrypts_active_data_and_everything_works_after_the_window_closes(kms, monkeypatch, tmp_path):
    """HIGH 2: after --apply and an attested close, with the KEK gone: journal restart/resume, the open OTP
    challenge, Telegram state, vault, accounts and browser data all work; nothing still needs the legacy key."""
    s = _legacy_full(monkeypatch, tmp_path)
    os.remove(ka.closure_path())
    _window(monkeypatch, True)
    res = key_migration.run(apply=True)
    assert res["operations"]["reencrypted"] == 1 and res["tg_state"]["resealed"] == 2
    after = res["after"]
    assert after["vault"]["legacy_active"] == 0 and after["accounts"]["file"] == "current"
    assert after["operations"]["sealed_legacy_open"] == 0 and after["operations"]["rows_legacy_open"] == 0
    assert after["tg_state"]["sqlite"]["legacy_active"] == 0 and after["tg_state"]["sqlite"]["current"] == 2
    assert after["browser_sessions"]["legacy_active"] == 0
    # what still blocks is shown, not hidden: the effects rows (they cannot be re-hashed) and the unverifiable row
    bad = after["operations"]["rows_unverifiable"]
    assert len(bad) == 1 and len(after["blocking"]) == 3, after["blocking"]
    assert sum(b.startswith("effects:") for b in after["blocking"]) == 2
    assert any(b.startswith(f"operations: row {bad[0]} not verifiable") for b in after["blocking"])
    assert key_migration.run(apply=True)["operations"]["migrated"] == 0  # idempotent
    assert key_migration.main(["--quarantine-op", bad[0], "--reason", "tampered fixture row"]) == 0
    # settle the in-doubt effect (owner decision), acknowledge the replay conflict, attest
    c = sqlite3.connect(effects.sqlite_path())
    c.execute("update run_effects set status='failed' where key='e-started'")
    c.commit()
    c.close()
    assert key_migration.close_check(attest=False, ack_effects=False)["safe_to_close"] is False
    chk = key_migration.close_check(attest=True, ack_effects=True)
    assert chk["safe_to_close"] is True and os.path.exists(ka.closure_path())
    # close the window, remove the KEK, "restart"
    _window(monkeypatch, False)
    assert ka.legacy_subkey(operations.KEY_INFO) is None
    assert vault.access("BRAVE_API_KEY", "server:providers", "t") == VALUE
    assert operations.verify(s["good"]) == (True, None)
    again = ops_env.run(operations.step(s["good"], "fetch", _async_value({"n": 2})))
    assert again == {"replayed": True, "result": {"n": 1}}  # resumed after restart: the step is not run twice
    assert mail_otp.consume(s["otp"], "owner") == s["code"]  # the open OTP challenge survived
    assert ops_env.run(tg_state.get_pending(42, "owner"))["answers"] == {"a": "yes"}
    leased = ops_env.run(tg_state.lease_update(tg_state.ukey("bot1", 7), "w1"))
    assert leased["body"] == {"text": "hello"}
    with accounts._LOCK:
        assert accounts._load()["accounts"] == {"a1": {"service": "gitlab.com"}}
    assert bs._open(bs._blob_path(s["sid"]), b"agos-bs:" + s["sid"].encode()) == {"cookies": []}
    assert bs._open(bs._result_path(s["rid"]), b"agos-bsr:" + s["rid"].encode()) == {"text": "page"}
    import gc
    operations.reset()
    gc.collect()  # the app is stopped before an inventory: no connection left to checkpoint during it
    inv = key_migration.inventory(ack_effects=True)
    assert inv["safe_to_close"] is True, inv["blocking"]


def test_closing_with_active_legacy_data_fails_closed(kms, monkeypatch, tmp_path):
    """A store the migration missed (simulated: Telegram state not migrated) keeps active legacy rows: --apply
    exits 2, --close-check refuses to attest, and with the window closed anyway the runtime refuses to run."""
    _legacy_full(monkeypatch, tmp_path)
    os.remove(ka.closure_path())
    _window(monkeypatch, True)

    async def missed():
        return {"store": "sqlite", "resealed": 0, "raced": 0}
    monkeypatch.setattr(tg_state, "migrate_keys", missed)
    assert key_migration.main(["--apply", "--ack-effects-replay"]) == 2
    res = key_migration.close_check(attest=True, ack_effects=True)
    assert res["safe_to_close"] is False and any("tg_state.sqlite" in b for b in res["blocking"])
    assert not os.path.exists(ka.closure_path())
    _window(monkeypatch, False)  # the owner removes the KEK regardless
    with pytest.raises(vault.VaultError, match="legacy_closure_unattested"):
        vault.access("BRAVE_API_KEY", "owner", "t")
    with pytest.raises(operations.OpError, match="no_receipt_key"):
        operations.create("registration", "x")
    # and with the window closed the inventory cannot tell legacy from damaged: still blocking
    inv = key_migration.inventory(ack_effects=True)
    assert inv["safe_to_close"] is False and inv["tg_state"]["sqlite"]["unclassified"]


def test_closure_attestation_is_verified(kms, monkeypatch, tmp_path):
    vault.put("BRAVE_API_KEY", VALUE)
    with open(ka.closure_path(), encoding="utf-8") as f:
        good = json.load(f)
    for edit in ({"safe_to_close": False}, {"env": "production"}, {"summary": {"x": 1}}, {"mac": "vault:v1:AAAA"}):
        with open(ka.closure_path(), "w", encoding="utf-8") as f:
            json.dump({**good, **edit}, f)
        ka._CLOSURE_OK.clear()
        with pytest.raises(vault.VaultError, match="legacy_closure_invalid"):
            vault.access("BRAVE_API_KEY", "owner", "t")
    # a closure written with the KEK-derived integrity key (the attacker's) is not accepted either
    forged = dict(good)
    forged["mac"] = hmac.new(_legacy(operations.RECEIPT_KEY_INFO), ka._closure_body(forged), hashlib.sha256).hexdigest()
    with open(ka.closure_path(), "w", encoding="utf-8") as f:
        json.dump(forged, f)
    ka._CLOSURE_OK.clear()
    with pytest.raises(vault.VaultError, match="legacy_closure_invalid"):
        vault.access("BRAVE_API_KEY", "owner", "t")
    with open(ka.closure_path(), "w", encoding="utf-8") as f:
        json.dump(good, f)
    ka._CLOSURE_OK.clear()
    assert vault.access("BRAVE_API_KEY", "owner", "t") == VALUE
    assert ka.status()["closure"] == "attested"


def test_effects_legacy_rows_are_reported_not_hidden(kms, monkeypatch, tmp_path):
    """The input-MAC key is not re-encrypted: a done row hashed under the legacy key becomes a replay conflict,
    a started one stays in doubt. Both are listed; started/unknown blocks even with the acknowledgement."""
    _legacy_full(monkeypatch, tmp_path)
    _window(monkeypatch, True)
    inv = key_migration.inventory(ack_effects=True)
    eff = [b for b in inv["blocking"] if b.startswith("effects:")]
    assert len(eff) == 1 and "started/unknown" in eff[0]
    inv = key_migration.inventory(ack_effects=False)
    assert len([b for b in inv["blocking"] if b.startswith("effects:")]) == 2


def test_sqlite_image_reads_uncheckpointed_wal_without_writing(tmp_path):
    """The inventory reads a live/crashed SQLite store (data still only in -wal) from memory: same rows as SQLite
    itself, no file created or changed, and a torn last frame is ignored exactly like SQLite's recovery."""
    p = str(tmp_path / "s.sqlite3")
    c = sqlite3.connect(p, isolation_level=None)
    c.execute("pragma journal_mode=wal")
    c.execute("pragma wal_autocheckpoint=0")
    c.execute("create table t (k text primary key, v text)")
    for i in range(300):
        c.execute("insert into t values (?, ?)", (f"k{i}", "x" * 200))
    c.execute("delete from t where k = 'k7'")
    assert os.path.getsize(p + "-wal") > 0
    before = _tree(tmp_path)
    img, why = ka.sqlite_image(p)
    assert why == "ok" and img.execute("select count(*) from t").fetchone()[0] == 299
    assert img.execute("select v from t where k='k7'").fetchone() is None
    img.close()
    assert _tree(tmp_path) == before
    # a torn frame at the end (crash mid-write): the image stops at the last valid commit
    c.execute("insert into t values ('late', 'y')")
    with open(p + "-wal", "rb") as f:
        wal = f.read()
    torn = tmp_path / "torn"
    torn.mkdir()
    import shutil
    shutil.copy(p, torn / "s.sqlite3")
    (torn / "s.sqlite3-wal").write_bytes(wal[:-100])
    img, _ = ka.sqlite_image(str(torn / "s.sqlite3"))
    assert img.execute("select count(*) from t").fetchone()[0] == 299
    img.close()
    c.close()


# ------------------------------------------------------------------ PR #504 review round 2, HIGH 1: unverifiable rows
def _settle_effects():
    c = sqlite3.connect(effects.sqlite_path())
    c.execute("update run_effects set status='failed' where key='e-started'")
    c.commit()
    c.close()


def _raw_op(op_id) -> tuple:
    c = sqlite3.connect(operations.path())
    try:
        return c.execute("select data, seal, owner, receipts from ops where id = ?", (op_id,)).fetchone()
    finally:
        c.close()


def _tamper(op_id, **cols):
    c = sqlite3.connect(operations.path())
    for k, v in cols.items():
        c.execute(f"update ops set {k} = ? where id = ?", (v, op_id))
    c.commit()
    c.close()
    operations.reset()


def _blocks_row(res, op_id) -> bool:
    return any(b.startswith(f"operations: row {op_id} not verifiable") for b in res["blocking"])


def test_unverifiable_row_hiding_a_legacy_sealed_code_blocks_the_closure(kms, monkeypatch, tmp_path):
    """Round 2 HIGH 1: an OTP row whose sealed_code is still under the legacy KEK, edited so that its HMAC fails.
    Its content is scanned (not skipped), the closure is refused with the window open and closed, the row is never
    re-signed or re-encrypted, and only an explicit quarantine (signed custody record, recovered copy) settles it."""
    s = _legacy_full(monkeypatch, tmp_path)
    os.remove(ka.closure_path())
    _tamper(s["otp"], owner="someone-else")  # the row seal (legacy HMAC) no longer verifies
    data0, seal0, _, rec0 = _raw_op(s["otp"])
    legacy_ct = json.loads(data0)["sealed_code"]
    _window(monkeypatch, True)
    inv = key_migration.inventory()
    u = {x["id"]: x for x in inv["operations"]["unverifiable"]}
    assert u[s["otp"]]["tokens"]["legacy"] == 1 and u[s["otp"]]["quarantine"] == "none"
    assert s["otp"] in inv["operations"]["rows_unverifiable_unsettled"]
    assert _blocks_row(inv, s["otp"]) and inv["safe_to_close"] is False
    # migrate everything else; the tampered row is neither re-signed nor re-encrypted
    res = key_migration.run(apply=True)
    assert s["otp"] in res["operations"]["unverifiable"] and res["operations"]["reencrypted"] == 0
    assert _raw_op(s["otp"]) == (data0, seal0, "someone-else", rec0)
    _settle_effects()
    key_migration.main(["--quarantine-op", s["bad"], "--reason", "other tampered row"])  # isolate the case
    chk = key_migration.close_check(attest=True, ack_effects=True)
    assert chk["safe_to_close"] is False and _blocks_row(chk, s["otp"]) and len(chk["blocking"]) == 1, chk
    assert not os.path.exists(ka.closure_path())  # no certificate
    assert key_migration.main(["--close-check", "--attest", "--ack-effects-replay"]) == 2
    assert not os.path.exists(ka.closure_path())
    # with the window closed the same row is unclassified: still refused, still no certificate
    _window(monkeypatch, False)
    inv = key_migration.inventory(ack_effects=True)
    u = {x["id"]: x for x in inv["operations"]["unverifiable"]}
    assert u[s["otp"]]["tokens"]["unclassified"] == 1 and _blocks_row(inv, s["otp"])
    with pytest.raises(operations.OpError, match="window_closed"):
        operations.quarantine(s["otp"], "x")
    # settled only explicitly, window open, with a reason; the row stays exactly as found
    _window(monkeypatch, True)
    with pytest.raises(operations.OpError, match="reason_required"):
        operations.quarantine(s["otp"], "")
    with pytest.raises(operations.OpError, match="row_verifies"):
        operations.quarantine(s["good"], "not tampered")
    q = operations.quarantine(s["otp"], "owner edited outside the journal (ticket 1)")
    assert q["tokens"] == {"legacy": 1} and q["recovered"] == 1 and s["code"] not in json.dumps(q)
    assert _raw_op(s["otp"]) == (data0, seal0, "someone-else", rec0)  # not re-signed, legacy value not dropped
    assert json.loads(_raw_op(s["otp"])[0])["sealed_code"] == legacy_ct
    with pytest.raises(operations.OpError, match="already_quarantined"):
        operations.quarantine(s["otp"], "again")
    chk = key_migration.close_check(attest=True, ack_effects=True)
    assert chk["safe_to_close"] is True and os.path.exists(ka.closure_path())
    assert key_migration.inventory(ack_effects=True)["operations"]["rows_unverifiable_unsettled"] == []
    with open(ka.closure_path(), encoding="utf-8") as f:
        assert s["otp"] in json.load(f)["summary"]["quarantined_ops"]
    # after the KEK is gone: the row is still refused by the journal, its value is still recoverable for review
    _window(monkeypatch, False)
    assert operations.verify(s["otp"])[0] is False
    tsha = operations._tok_sha(legacy_ct)
    assert operations.quarantine_open(s["otp"], tsha) == s["code"]
    assert key_migration.inventory(ack_effects=True)["safe_to_close"] is True
    # editing the quarantined row again voids its settlement
    _tamper(s["otp"], owner="third")
    inv = key_migration.inventory(ack_effects=True)
    u = {x["id"]: x for x in inv["operations"]["unverifiable"]}
    assert u[s["otp"]]["quarantine"] == "changed" and inv["safe_to_close"] is False


def test_unverifiable_row_content_is_not_trusted_by_field_name_or_position(kms, monkeypatch, tmp_path):
    """The "sealed*" naming is not trusted in an untrusted row: a legacy ciphertext under another key, nested, or
    moved from another row (other AAD) is found; an opaque base64 value no key opens needs an explicit
    acknowledgement; a forged/edited custody record does not settle anything."""
    s = _legacy_full(monkeypatch, tmp_path)
    os.remove(ka.closure_path())
    legacy_ct = json.loads(_raw_op(s["otp"])[0])["sealed_code"]
    _tamper(s["bad"], data=json.dumps({"note": {"deep": [legacy_ct]}, "blob": base64.b64encode(os.urandom(40)).decode(),
                                       "digest": hashlib.sha256(b"x").hexdigest()}))
    _window(monkeypatch, True)
    key_migration.run(apply=True)
    _settle_effects()
    inv = key_migration.inventory(ack_effects=True)
    u = {x["id"]: x for x in inv["operations"]["unverifiable"]}
    assert u[s["bad"]]["tokens"] == {"current": 0, "legacy": 1, "plain": 1, "foreign": 1, "unclassified": 0}
    assert inv["safe_to_close"] is False
    with pytest.raises(operations.OpError, match="foreign_tokens_need_acknowledgement"):
        operations.quarantine(s["bad"], "moved value")
    q = operations.quarantine(s["bad"], "moved value", ack_foreign=True)
    assert q["tokens"] == {"legacy": 1, "plain": 1, "foreign": 1} and q["recovered"] == 1
    assert key_migration.inventory(ack_effects=True)["safe_to_close"] is True
    # a custody record edited after the fact (e.g. a recovered copy removed) no longer verifies: blocks again
    c = sqlite3.connect(operations.path())
    rec = json.loads(c.execute("select record from op_quarantine where op_id = ?", (s["bad"],)).fetchone()[0])
    rec["recovered"] = {}
    c.execute("update op_quarantine set record = ? where op_id = ?", (json.dumps(rec), s["bad"]))
    c.commit()
    c.close()
    inv = key_migration.inventory(ack_effects=True)
    u = {x["id"]: x for x in inv["operations"]["unverifiable"]}
    assert u[s["bad"]]["quarantine"] == "bad_record" and inv["safe_to_close"] is False


# ------------------------------------------------------------------ independent final review of PR #504 (F1-F5)
# None of these call ka.clear_cache() before asserting: that call is what hid the cache window from the tests (F4).
def _accounts_save(d):
    with accounts._LOCK:
        accounts._save(d)


def _accounts_load():
    with accounts._LOCK:
        return accounts._load()


def test_keyring_restored_without_the_domain_never_writes_under_an_orphan_key(kms):
    """F1: the keyring is restored from a backup taken before the domain existed, while the process runs. The next
    write must go under a key that the keyring holds, so the data survives the cache expiring or a restart."""
    _accounts_save({"version": 1, "accounts": {"a1": {"service": "x"}}})  # creates K1 and caches its unwrap
    d = ka._kr_load()
    k1_wrapped = d["domains"].pop("agos-accounts-v1")["wrapped"]
    ka._kr_save(d)
    _accounts_save({"version": 1, "accounts": {"a2": {"service": "y"}}})
    e = ka._kr_load()["domains"].get("agos-accounts-v1")
    assert e is not None and e["wrapped"] != k1_wrapped  # a new key, persisted before it was used
    ka.clear_cache()  # = the cache expired / the process restarted
    assert _accounts_load()["accounts"] == {"a2": {"service": "y"}}


def test_another_process_recreating_the_domain_key_is_followed_at_once(kms):
    """F1: the keyring was lost and another process (no cache) created the domain anew (K2). This process, with K1's
    unwrap still cached, must write under K2: the cache is bound to the wrapped value it was computed from."""
    _accounts_save({"version": 1, "accounts": {}})  # this process caches K1
    os.remove(ka.keyring_path())
    mine = dict(ka._CACHE)
    ka._CACHE.clear()
    _accounts_save({"version": 1, "accounts": {"b": {"service": "other"}}})  # the other process: creates K2
    ka._CACHE.clear()
    ka._CACHE.update(mine)  # back to this process, K1 still cached
    _accounts_save({"version": 1, "accounts": {"a": {"service": "mine"}}})
    ka.clear_cache()
    assert _accounts_load()["accounts"] == {"a": {"service": "mine"}}  # written under K2, readable by anyone


def test_a_revoked_data_token_takes_effect_within_the_cache_bound(kms, monkeypatch):
    """F4: the documented bound (DOMAIN_CACHE_S) is asserted without clearing the cache."""
    _accounts_save({"version": 1, "accounts": {"a": {"service": "s"}}})
    kms.deny_data(monkeypatch)
    assert _accounts_load()["accounts"]  # inside the window: still served, as documented
    t = time.monotonic() + ka.DOMAIN_CACHE_S + 1
    monkeypatch.setattr(ka.time, "monotonic", lambda: t)
    with pytest.raises((accounts.AccountError, vault.VaultError), match="kms_denied|accounts_unreadable"):
        _accounts_load()
    with pytest.raises((accounts.AccountError, vault.VaultError)):
        _accounts_save({"version": 1, "accounts": {}})


def test_removing_the_closure_stops_domain_keys_at_once(kms):
    """The closure gate runs on every call, cache or not."""
    _accounts_save({"version": 1, "accounts": {"a": {"service": "s"}}})
    os.remove(ka.closure_path())
    with pytest.raises(vault.VaultError, match="legacy_closure_unattested"):
        vault.subkey(b"agos-accounts-v1")


def test_effects_mac_key_follows_revocation_and_the_closure_gate(kms, monkeypatch):
    """F2: the effects ledger's MAC key is not kept for the life of the process in external mode."""
    k1, id1 = effects._mac_key()
    assert effects._mac_key() == (k1, id1)
    os.remove(ka.closure_path())  # the gate closes: no ledger, at once
    with pytest.raises(effects.LedgerUnavailable):
        effects._mac_key()
    assert key_migration.close_check(attest=True, ack_effects=False)["safe_to_close"] is True
    assert effects._mac_key() == (k1, id1)
    kms.deny_data(monkeypatch)  # revoked: no ledger once the bound has passed
    t = time.monotonic() + ka.DOMAIN_CACHE_S + 1
    monkeypatch.setattr(ka.time, "monotonic", lambda: t)
    with pytest.raises(effects.LedgerUnavailable):
        effects._mac_key()


def test_closure_without_postgres_is_refused_by_a_runtime_that_uses_postgres(kms, monkeypatch):
    """F3: attested from a shell without the Postgres settings (telegram_state/run_effects never inventoried)."""
    vault.put("BRAVE_API_KEY", VALUE)
    with open(ka.closure_path(), encoding="utf-8") as f:
        assert json.load(f)["stores"] == {"postgres": False}
    monkeypatch.setattr(store, "URL", "http://db.example:3000")
    monkeypatch.setattr(store, "KEY", "k")
    with pytest.raises(vault.VaultError, match="legacy_closure_scope"):
        vault.access("BRAVE_API_KEY", "owner", "t")
    monkeypatch.setattr(store, "URL", "")
    assert vault.access("BRAVE_API_KEY", "owner", "t") == VALUE


def test_closure_for_another_database_is_refused(kms, monkeypatch):
    """F3: the attestation names the database it inventoried (a hash of its URL)."""
    vault.put("BRAVE_API_KEY", VALUE)
    with open(ka.closure_path(), encoding="utf-8") as f:
        good = json.load(f)
    monkeypatch.setattr(store, "URL", "http://db-a.example:3000")
    monkeypatch.setattr(store, "KEY", "k")
    a = {**good, "stores": ka._stores_scope()}
    with ka.maintenance():
        a["mac"] = ka.TransitIntegrity().mac(ka._closure_body(a))
    with open(ka.closure_path(), "w", encoding="utf-8") as f:
        json.dump(a, f)
    assert vault.access("BRAVE_API_KEY", "owner", "t") == VALUE  # signed for db-a, running on db-a
    monkeypatch.setattr(store, "URL", "http://db-b.example:3000")
    with pytest.raises(vault.VaultError, match="legacy_closure_scope"):
        vault.access("BRAVE_API_KEY", "owner", "t")


def test_closure_without_a_stores_field_is_refused(kms):
    """F3: an attestation from before this field existed is not trusted (it cannot say what it covered)."""
    vault.put("BRAVE_API_KEY", VALUE)
    with open(ka.closure_path(), encoding="utf-8") as f:
        d = json.load(f)
    d.pop("stores")
    with ka.maintenance():
        d["mac"] = ka.TransitIntegrity().mac(ka._closure_body(d))
    with open(ka.closure_path(), "w", encoding="utf-8") as f:
        json.dump(d, f)
    with pytest.raises(vault.VaultError, match="legacy_closure_scope"):
        vault.access("BRAVE_API_KEY", "owner", "t")


def test_a_replaced_closure_with_the_same_size_and_mtime_is_verified_again(kms):
    """F5: the verification cache is keyed by the content, not by (size, mtime)."""
    vault.put("BRAVE_API_KEY", VALUE)
    p = ka.closure_path()
    assert vault.access("BRAVE_API_KEY", "owner", "t") == VALUE  # verified and cached
    st = os.stat(p)
    with open(p, encoding="utf-8") as f:
        raw = f.read()
    flipped = raw.replace('"safe_to_close": true', '"safe_to_close": fals')  # same length, now unsigned content
    assert len(flipped) == len(raw) and flipped != raw
    with open(p, "w", encoding="utf-8") as f:
        f.write(flipped)
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))  # touch -r: same size, same mtime
    with pytest.raises(vault.VaultError, match="legacy_closure_invalid"):
        vault.access("BRAVE_API_KEY", "owner", "t")
