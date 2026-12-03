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

import httpx
import ops_env
import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app import accounts, key_migration, operations, receipts, vault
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
    yield ctl
    ka.clear_cache()
    operations.reset()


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
    dry = key_migration.run(apply=False)
    assert dry["vault"] == {"current": 0, "migrated": 2, "unverifiable": []}
    assert dry["operations"]["migrated"] == 1 and dry["operations"]["unverifiable"] == [bad]
    assert _vault_file()["secrets"]["BRAVE_API_KEY"].get("v") is None  # dry run wrote nothing
    res = key_migration.run(apply=True)
    assert res["vault"]["migrated"] == 2 and res["operations"]["migrated"] == 1
    again = key_migration.run(apply=False)
    assert again["vault"] == {"current": 2, "migrated": 0, "unverifiable": []}
    assert again["operations"] == {"current": 1, "migrated": 0, "unverifiable": [bad]}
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
    out = json.dumps([vault.migrate_to_envelope(apply=True), vault.rewrap_all()])
    assert VALUE not in out and "second-test-value" not in out
    assert any(a["action"] == "migrate_envelope" for a in _vault_file()["audit"])
    root = os.path.join(os.path.dirname(__file__), "..", "app")
    for d, _, fs in os.walk(root):
        for f in fs:
            if f.endswith(".py") and f not in ("vault.py", "key_migration.py"):
                src = open(os.path.join(d, f), encoding="utf-8").read()
                assert "migrate_to_envelope" not in src and "rewrap_all" not in src, f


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
