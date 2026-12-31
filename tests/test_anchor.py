"""Rollback/replay protection (app/anchor.py, ADR-0002): adversarial tests.

Each test runs against two anchor backends:
- "double": an in-process KV v2 stand-in with the same contract (server-assigned versions, atomic CAS, history).
  Deterministic; proves the protocol, NOT the integration.
- "vault": a real HashiCorp Vault KV v2 mount (sandbox dev server, AGOS_TEST_VAULT_ADDR + AGOS_TEST_VAULT_ROOT_TOKEN)
  with cas_required=true and a scoped token whose policy allows create/update/read only. The root token is used
  only by the harness (mount, policy, token, and to play the attacker who reads old versions).
Restores are simulated the way they happen: the protected file is copied back from a backup taken earlier.
"""
import json
import os
import secrets
import shutil
import threading

import httpx
import ops_env
import pytest

from app import anchor, key_migration, vault
from app import key_authority as ka

VAULT_ADDR = os.environ.get("AGOS_TEST_VAULT_ADDR", "")
VAULT_ROOT = os.environ.get("AGOS_TEST_VAULT_ROOT_TOKEN", "")
BACKENDS = ["double"] + (["vault"] if VAULT_ADDR and VAULT_ROOT else [])
if os.environ.get("AGOS_REQUIRE_KMS_IT") == "1":
    assert "vault" in BACKENDS, "AGOS_REQUIRE_KMS_IT=1 but no sandbox Vault (AGOS_TEST_VAULT_ADDR/ROOT_TOKEN)"
VALUE = "anchor-test-value-0123456789abcdef"


class KVDouble:
    """Same contract as anchor.VaultKV: read -> (version, record); cas(version, record) -> bool, atomic."""

    def __init__(self):
        self.paths = {}
        self.lock = threading.Lock()
        self.down = False

    def _gate(self):
        if self.down:
            raise anchor.AnchorError("anchor_unavailable")

    def check(self):
        pass

    def read(self, stream):
        self._gate()
        with self.lock:
            h = self.paths.get((ka.env_name(), stream), [])
            return (len(h), json.loads(json.dumps(h[-1]))) if h else (0, None)

    def cas(self, stream, version, record):
        self._gate()
        with self.lock:
            h = self.paths.setdefault((ka.env_name(), stream), [])
            if len(h) != version:
                return False
            h.append(json.loads(json.dumps(record)))
            return True

    # the attacker's view (root): old versions, and a raw write of anything
    def history(self, stream, v):
        return self.paths[(ka.env_name(), stream)][v - 1]

    def raw_write(self, stream, record):
        h = self.paths[(ka.env_name(), stream)]
        h.append(record)


class VaultCtl:
    def __init__(self, monkeypatch, tmp_path):
        self.mount = "a" + secrets.token_hex(5)
        m = self.mount
        self._root("post", f"sys/mounts/{m}", {"type": "kv", "options": {"version": "2"}})
        self._root("post", f"{m}/config", {"cas_required": True})
        self._root("post", f"sys/policies/acl/{m}-anchor", {"policy": (
            f'path "{m}/data/*" {{ capabilities = ["create", "update", "read"] }}\n')})
        r = self._root("post", "auth/token/create", {"policies": [f"{m}-anchor"], "ttl": "15m",
                                                     "no_default_policy": True, "renewable": False})
        self.token = r["auth"]["client_token"]
        tf = tmp_path / "anchor.token"
        tf.write_text(self.token)
        for k, v in {"AGOS_KMS_ADDR": VAULT_ADDR, "AGOS_ANCHOR_MOUNT": m, "AGOS_ANCHOR_TOKEN_FILE": str(tf),
                     "AGOS_KMS_ALLOW_HTTP": "1"}.items():
            monkeypatch.setenv(k, v)

    def _root(self, method, path, body=None):
        r = httpx.request(method, f"{VAULT_ADDR}/v1/{path}", json=body, headers={"X-Vault-Token": VAULT_ROOT},
                          timeout=10)
        assert r.status_code in (200, 204), (path, r.status_code, r.text)
        return r.json() if r.content else {}

    def _p(self, stream):
        return f"{self.mount}/data/{ka.env_name()}/{stream}"

    def history(self, stream, v):
        return self._root("get", f"{self._p(stream)}?version={v}")["data"]["data"]

    def raw_write(self, stream, record):
        cur = self._root("get", self._p(stream))["data"]["metadata"]["version"]
        self._root("post", self._p(stream), {"options": {"cas": cur}, "data": record})

    def as_anchor(self, method, path, body=None):
        return httpx.request(method, f"{VAULT_ADDR}/v1/{path}", json=body, headers={"X-Vault-Token": self.token},
                             timeout=10).status_code


class Down:
    """Wraps the real store and fails selected operations (outage/crash injection)."""

    def __init__(self, inner):
        self.inner, self.fail_cas, self.fail_read = inner, 0, False

    def check(self):
        self.inner.check()

    def read(self, stream):
        if self.fail_read:
            raise anchor.AnchorError("anchor_unavailable")
        return self.inner.read(stream)

    def cas(self, stream, version, record):
        if self.fail_cas:
            self.fail_cas -= 1
            raise anchor.AnchorError("anchor_unavailable")
        return self.inner.cas(stream, version, record)


@pytest.fixture(params=BACKENDS)
def env(request, tmp_path, monkeypatch):
    ops_env.setup(tmp_path, monkeypatch)
    monkeypatch.setenv("AGOS_ENV", "test-" + secrets.token_hex(3))
    monkeypatch.setenv("AGOS_ANCHOR", anchor.VAULT_KV)
    anchor.clear_cache()
    for k in anchor.STATS:
        anchor.STATS[k] = "" if k == "last_refusal" else 0
    if request.param == "double":
        ctl = KVDouble()
        inner = ctl
    else:
        ctl = VaultCtl(monkeypatch, tmp_path)
        inner = anchor.VaultKV()
    wrap = Down(inner)
    monkeypatch.setattr(anchor, "store", lambda: wrap)
    ctl.wrap = wrap
    ctl.kind = request.param
    yield ctl
    anchor.clear_cache()


def _vp():
    return vault.path()


def _backup(tmp_path, name):
    dst = tmp_path / name
    shutil.copy2(_vp(), dst)
    return dst


def _restore(src):
    shutil.copy2(src, _vp())
    anchor.clear_cache()  # a restore is usually followed by a restart: nothing cached survives


def _refused(code):
    with pytest.raises(vault.VaultError) as ei:
        vault.exists("API_TOKEN")
    assert str(ei.value) == code, str(ei.value)


# ------------------------------------------------------------------ no restart between the advance and the restore
def _put_back(src):
    """A restore while the process keeps running (no restart, nothing cleared)."""
    shutil.copy2(src, _vp())


def test_restore_right_after_an_advance_is_refused_in_the_same_process(env, tmp_path):
    """Owner review of PR #508: a fresh result cached for the old head must not outlive the anchor's advance."""
    vault.put("API_TOKEN", VALUE)
    assert vault.exists("API_TOKEN")  # the old head was checked (and, before the fix, cached as fresh)
    old = _backup(tmp_path, "old.json")
    vault.put("API_TOKEN", VALUE + "-rotated")  # the anchor advances
    _put_back(old)  # immediately, inside what used to be the cache window
    _refused("vault_rollback")


def test_restore_after_a_check_and_a_delete_is_refused(env, tmp_path):
    vault.put("API_TOKEN", VALUE)
    old = _backup(tmp_path, "old.json")
    for _ in range(3):
        assert vault.exists("API_TOKEN")
    vault.delete("API_TOKEN")
    _put_back(old)
    _refused("vault_rollback")


def test_another_process_advancing_is_seen_at_once(env, tmp_path):
    """Two independent processes on one real anchor: B advances, the old file is put back, A must refuse at once."""
    if env.kind != "vault":
        pytest.skip("needs a shared external anchor (real Vault KV)")
    import subprocess
    import sys
    vault.put("API_TOKEN", VALUE)
    assert vault.exists("API_TOKEN")  # A has checked the current head
    old = _backup(tmp_path, "old.json")
    code = ("from app import vault; vault.put('API_TOKEN', %r)" % (VALUE + "-from-b"))
    r = subprocess.run([sys.executable, "-c", code], cwd=os.path.dirname(os.path.dirname(__file__)),
                       env=dict(os.environ), capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr[-800:]
    _put_back(old)
    _refused("vault_rollback")


def test_every_check_reads_the_anchor(env):
    """No freshness result is reused: each load costs one anchor read (the price of the guarantee)."""
    vault.put("API_TOKEN", VALUE)
    n = anchor.STATS["checks"]
    for _ in range(4):
        assert vault.exists("API_TOKEN")
    assert anchor.STATS["checks"] - n >= 4


# ------------------------------------------------------------------ the core rollback scenarios
def test_restored_vault_with_revoked_secret_is_refused(env, tmp_path):
    vault.put("API_TOKEN", VALUE)
    old = _backup(tmp_path, "before_revoke.json")
    assert vault.revoke("API_TOKEN", reason="leaked")
    assert vault.read("API_TOKEN", "owner", "t") is None
    _restore(old)  # the leaked secret would be back
    _refused("vault_rollback")
    with pytest.raises(vault.VaultError):
        vault.access("API_TOKEN", "owner", "t")  # never decrypts it
    assert anchor.STATS["last_refusal"] == "vault:rollback"


def test_existing_vault_is_adopted_then_its_old_copy_is_refused(env, tmp_path, monkeypatch):
    monkeypatch.setenv("AGOS_ANCHOR", anchor.OFF)
    vault.put("API_TOKEN", VALUE)
    unsealed = _backup(tmp_path, "unsealed.json")
    monkeypatch.setenv("AGOS_ANCHOR", anchor.VAULT_KV)
    assert vault.read("API_TOKEN", "owner", "t") == VALUE  # genesis: an existing vault keeps working
    assert anchor.current("vault") is None
    vault.revoke("API_TOKEN", reason="rotate")  # the first protected write seals it (seq 1)
    assert anchor.current("vault")["seq"] == 1
    _restore(unsealed)
    _refused("vault_unsealed")


def test_genesis_then_unsealed_copy_is_a_rollback(env, tmp_path, monkeypatch):
    monkeypatch.setenv("AGOS_ANCHOR", anchor.OFF)
    vault.put("API_TOKEN", VALUE)
    unsealed = _backup(tmp_path, "unsealed.json")
    os.remove(_vp())
    monkeypatch.setenv("AGOS_ANCHOR", anchor.VAULT_KV)
    vault.put("OTHER_KEY", VALUE)  # genesis: the first protected write creates seq 1
    assert anchor.current("vault")["seq"] == 1
    _restore(unsealed)
    _refused("vault_unsealed")


def test_deleted_vault_file_is_refused(env):
    vault.put("API_TOKEN", VALUE)
    os.remove(_vp())
    anchor.clear_cache()
    _refused("vault_unsealed")


def test_edited_content_under_a_valid_seal_is_refused(env):
    vault.put("API_TOKEN", VALUE)
    d = json.load(open(_vp()))
    d["secrets"]["API_TOKEN"]["readers"] = ["owner", "server:attacker"]
    json.dump(d, open(_vp(), "w"))
    anchor.clear_cache()
    _refused("vault_tampered")


def test_forged_seal_without_the_integrity_key_is_refused(env, monkeypatch):
    vault.put("API_TOKEN", VALUE)
    d = json.load(open(_vp()))
    body = {k: v for k, v in d.items() if k != "anchor"}
    body["secrets"]["API_TOKEN"]["readers"] = ["owner", "server:attacker"]
    s = dict(d["anchor"])
    s["seq"] += 1
    s["prev"] = d["anchor"]["head"]
    s["digest"] = anchor.content_digest(body)
    s["head"] = anchor.head_of("vault", s["seq"], s["prev"], s["digest"])
    s["mac"] = "legacy:" + "00" * 32  # the attacker cannot compute the real MAC
    body["anchor"] = s
    json.dump(body, open(_vp(), "w"))
    anchor.clear_cache()
    _refused("vault_tampered")


def test_seal_from_another_environment_is_refused(env, monkeypatch, tmp_path):
    vault.put("API_TOKEN", VALUE)
    monkeypatch.setenv("AGOS_ENV", "other-" + secrets.token_hex(3))
    anchor.clear_cache()
    _refused("vault_tampered")  # the seal names its env; another env's anchor cannot vouch for it


# ------------------------------------------------------------------ interruption, outage, restart
def test_crash_between_file_write_and_anchor_advance_is_repaired_once(env):
    vault.put("API_TOKEN", VALUE)
    env.wrap.fail_cas = 1  # the file is written, the CAS never reaches the anchor
    with pytest.raises(vault.VaultError) as ei:
        vault.revoke("API_TOKEN", reason="leaked")
    assert str(ei.value) == "vault_anchor_unavailable"  # not reported as done
    assert anchor.current("vault")["seq"] == 1
    anchor.clear_cache()  # restart
    assert vault.read("API_TOKEN", "owner", "t") is None  # the revocation on disk is kept
    assert anchor.STATS["repaired"] == 1
    assert anchor.current("vault")["seq"] == 2  # rolled forward exactly one step


def test_after_repair_the_pre_crash_copy_is_a_rollback(env, tmp_path):
    vault.put("API_TOKEN", VALUE)
    old = _backup(tmp_path, "seq1.json")
    env.wrap.fail_cas = 1
    with pytest.raises(vault.VaultError):
        vault.revoke("API_TOKEN", reason="leaked")
    anchor.clear_cache()
    vault.exists("API_TOKEN")  # repair
    _restore(old)
    _refused("vault_rollback")


def test_anchor_unreachable_fails_closed(env):
    vault.put("API_TOKEN", VALUE)
    anchor.clear_cache()
    env.wrap.fail_read = True
    _refused("vault_anchor_unavailable")
    with pytest.raises(vault.VaultError):
        vault.put("NEW_KEY", VALUE)
    env.wrap.fail_read = False
    assert vault.read("API_TOKEN", "owner", "t") == VALUE


def test_restart_keeps_detecting(env, tmp_path):
    vault.put("API_TOKEN", VALUE)
    old = _backup(tmp_path, "seq1.json")
    vault.put("API_TOKEN", VALUE + "x")
    for _ in range(3):
        anchor.clear_cache()
        assert vault.read("API_TOKEN", "owner", "t") == VALUE + "x"
    _restore(old)
    for _ in range(2):
        anchor.clear_cache()
        _refused("vault_rollback")


def test_repeated_restore_attempts_never_pass(env, tmp_path):
    copies = []
    for i in range(4):
        vault.put("API_TOKEN", f"{VALUE}{i}")
        copies.append(_backup(tmp_path, f"c{i}.json"))
    for c in copies[:-1]:
        _restore(c)
        _refused("vault_rollback")
    _restore(copies[-1])
    assert vault.read("API_TOKEN", "owner", "t") == f"{VALUE}3"


# ------------------------------------------------------------------ concurrency and forks
def test_concurrent_cas_only_one_writer_wins(env):
    vault.put("API_TOKEN", VALUE)
    cur = anchor.current("vault")
    seals = [anchor.new_seal("vault", f"{i:064x}", cur) for i in range(8)]
    out, errs = [], []
    gate = threading.Barrier(len(seals))

    def go(s):
        gate.wait()
        try:
            out.append(anchor.advance("vault", s))
        except anchor.AnchorError as e:
            errs.append(str(e))

    ts = [threading.Thread(target=go, args=(s,)) for s in seals]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert out == ["advanced"], (out, errs)
    assert set(errs) == {"conflict"}
    assert anchor.current("vault")["seq"] == cur["seq"] + 1


def test_cloned_instance_forks_and_is_refused(env, tmp_path):
    vault.put("API_TOKEN", VALUE)
    clone = _backup(tmp_path, "clone.json")
    vault.put("API_TOKEN", VALUE + "-a")  # instance A advances to seq 2
    _restore(clone)  # instance B (same env, same anchor) at seq 1 tries to write its own seq 2
    with pytest.raises(vault.VaultError) as ei:
        vault.put("API_TOKEN", VALUE + "-b")
    assert str(ei.value) == "vault_rollback"  # it is behind: refused before writing
    # B bypasses the check (e.g. an old build) and writes its own seq 2 directly: a fork
    d = json.load(open(clone))
    body = {k: v for k, v in d.items() if k != "anchor"}
    body["audit"] = body.get("audit", []) + [{"x": 1}]
    body["anchor"] = anchor.new_seal("vault", anchor.content_digest(body), d["anchor"])
    json.dump(body, open(_vp(), "w"))
    anchor.clear_cache()
    _refused("vault_fork")


def test_old_anchor_record_replayed_into_the_anchor_is_refused(env):
    """Attacker with write access to the KV path but not the integrity key copies an old record forward."""
    vault.put("API_TOKEN", VALUE)
    vault.put("API_TOKEN", VALUE + "2")
    old = env.history("vault", 1)
    env.raw_write("vault", old)
    anchor.clear_cache()
    _refused("vault_anchor_invalid")  # its v (1) is not its version (3)


def test_vault_kv_cas_semantics(env):
    if env.kind != "vault":
        pytest.skip("real Vault only")
    kv = anchor.VaultKV()
    rec = {"x": 1}
    assert kv.cas("probe", 0, rec) is True
    assert kv.cas("probe", 0, rec) is False  # stale version: refused atomically by the server
    assert kv.read("probe")[0] == 1
    assert kv.cas("probe", 1, rec) is True


def test_anchor_identity_cannot_delete_destroy_or_rewrite_history(env):
    if env.kind != "vault":
        pytest.skip("real Vault only")
    vault.put("API_TOKEN", VALUE)
    vault.put("API_TOKEN", VALUE + "2")
    m, e = env.mount, ka.env_name()
    assert env.as_anchor("DELETE", f"{m}/data/{e}/vault") == 403
    assert env.as_anchor("POST", f"{m}/delete/{e}/vault", {"versions": [2]}) == 403
    assert env.as_anchor("POST", f"{m}/destroy/{e}/vault", {"versions": [2]}) == 403
    assert env.as_anchor("DELETE", f"{m}/metadata/{e}/vault") == 403
    assert env.as_anchor("POST", f"{m}/metadata/{e}/vault", {"max_versions": 1}) == 403
    assert env.as_anchor("POST", f"{m}/undelete/{e}/vault", {"versions": [1]}) == 403
    assert env.as_anchor("POST", f"{m}/config", {"cas_required": False}) == 403
    # and a write without CAS is refused by the mount (cas_required)
    assert env.as_anchor("POST", f"{m}/data/{e}/vault", {"data": {"x": 1}}) == 400


# ------------------------------------------------------------------ explicit, audited recovery
def test_owner_can_accept_a_restore_explicitly(env, tmp_path):
    vault.put("API_TOKEN", VALUE)
    old = _backup(tmp_path, "old.json")
    vault.put("API_TOKEN", VALUE + "-new")
    newer = _backup(tmp_path, "newer.json")
    _restore(old)
    _refused("vault_rollback")
    rc = vault.accept_restore(actor="owner", reason="disk failure, restored from backup 2026-12-01")
    assert rc["superseded_seq"] == 2 and rc["seq"] == 3
    assert anchor._integrity().verify(anchor._body("restore", rc), rc["mac"])
    anchor.clear_cache()
    assert vault.read("API_TOKEN", "owner", "t") == VALUE
    _restore(newer)  # the superseded state cannot come back either
    _refused("vault_rollback")
    with pytest.raises(ValueError):
        vault.accept_restore(actor="owner", reason=" ")


def test_off_mode_is_unchanged(tmp_path, monkeypatch):
    ops_env.setup(tmp_path, monkeypatch)
    monkeypatch.delenv("AGOS_ANCHOR", raising=False)
    vault.put("API_TOKEN", VALUE)
    assert "anchor" not in json.load(open(_vp()))
    assert anchor.check("vault", None, "0" * 64) == "off"
    assert anchor.status()["mode"] == "off" and "not detected" in anchor.status()["note"]


@pytest.mark.parametrize("typo", ["vault_kv", "vaultkv", "on", "VAULT-KV-X"])
def test_a_mistyped_mode_fails_closed_never_off(tmp_path, monkeypatch, typo):
    ops_env.setup(tmp_path, monkeypatch)
    monkeypatch.setenv("AGOS_ANCHOR", typo)
    assert anchor.mode() == anchor.INVALID and anchor.enforced()
    with pytest.raises(vault.VaultError, match="anchor_not_configured"):
        vault.put("API_TOKEN", VALUE)
    assert not os.path.exists(_vp()) or "API_TOKEN" not in open(_vp()).read()  # refused before the write
    with pytest.raises(anchor.AnchorError, match="anchor_not_configured"):
        anchor.check("vault", None, "0" * 64)


def test_status_never_contains_the_token(env):
    vault.put("API_TOKEN", VALUE)
    s = json.dumps(anchor.status())
    if env.kind == "vault":
        assert env.token not in s
    assert VALUE not in s


# ------------------------------------------------------------------ closure certificate replay (external mode)
@pytest.fixture
def ext(env, tmp_path, monkeypatch):
    import test_key_authority as tka
    from app import effects, store, tg_state
    ctl = tka.DoubleCtl(monkeypatch) if env.kind == "double" else tka.TransitCtl(monkeypatch, tmp_path)
    monkeypatch.setenv("AGOS_KEY_AUTHORITY", ka.TRANSIT)
    monkeypatch.delenv("AGOS_KEY_LEGACY_READ", raising=False)
    for v in ("AGOS_TG_STATE_PATH", "AGOS_EFFECTS_PATH", "AGOS_KEYRING_PATH", "AGOS_KEY_CLOSURE_PATH"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setattr(store, "URL", "")
    tg_state.reset()
    effects.reset()
    ka.clear_cache()
    yield ctl
    ka.clear_cache()
    tg_state.reset()
    effects.reset()


def _attest():
    assert key_migration.close_check(attest=True, ack_effects=False)["safe_to_close"] is True
    return json.load(open(ka.closure_path()))


def test_old_closure_certificate_is_rejected(env, ext, tmp_path, monkeypatch):
    c1 = _attest()
    assert c1["anchor"]["seq"] == 1
    shutil.copy2(ka.closure_path(), tmp_path / "c1.json")
    c2 = _attest()
    assert c2["anchor"]["seq"] == 2 and c2["anchor"]["prev"] == c1["anchor"]["head"]
    monkeypatch.delenv("AGOS_BYOK_KEK", raising=False)  # window closed: the gate needs the certificate
    assert ka.closure_status() == (True, "attested")
    shutil.copy2(tmp_path / "c1.json", ka.closure_path())
    anchor.clear_cache()
    ka._CLOSURE_OK.clear()
    assert ka.closure_status() == (False, "legacy_closure_rollback")
    with pytest.raises(ka.KeyAuthorityError):
        ka.integrity().mac(b"x")  # the runtime refuses to run on a replayed certificate


def test_closure_certificate_seal_is_inside_the_signature(env, ext, monkeypatch):
    c = _attest()
    c["anchor"]["seq"] = 99
    json.dump(c, open(ka.closure_path(), "w"))
    monkeypatch.delenv("AGOS_BYOK_KEK", raising=False)
    anchor.clear_cache()
    ka._CLOSURE_OK.clear()
    assert ka.closure_status()[0] is False


def test_closure_cached_signature_still_checks_freshness(env, ext, tmp_path, monkeypatch):
    _attest()
    shutil.copy2(ka.closure_path(), tmp_path / "c1.json")
    monkeypatch.delenv("AGOS_BYOK_KEK", raising=False)
    assert ka.closure_status()[0] is True  # signature result now cached for this file
    monkeypatch.setenv("AGOS_BYOK_KEK", ops_env.KEK)
    _attest()  # another attestation advances the anchor...
    shutil.copy2(tmp_path / "c1.json", ka.closure_path())  # ...and the old file is put back with its mtime
    os.utime(ka.closure_path(), ns=(os.stat(tmp_path / "c1.json").st_atime_ns,
                                    os.stat(tmp_path / "c1.json").st_mtime_ns))
    monkeypatch.delenv("AGOS_BYOK_KEK", raising=False)
    anchor.clear_cache()
    assert ka.closure_status() == (False, "legacy_closure_rollback")


def test_cli_init_and_accept_restore(env, tmp_path, monkeypatch, capsys):
    from app import anchor_cli  # the CLI moved out of app/anchor.py (review of #647, round 2): same commands
    monkeypatch.setenv("AGOS_ANCHOR", anchor.OFF)
    vault.put("API_TOKEN", VALUE)
    monkeypatch.setenv("AGOS_ANCHOR", anchor.VAULT_KV)
    assert anchor_cli._cli(["--init", "vault"]) == 0
    assert anchor.current("vault")["seq"] == 1
    assert anchor_cli._cli(["--init", "vault"]) == 0 and anchor.current("vault")["seq"] == 1  # idempotent
    old = _backup(tmp_path, "old.json")
    vault.put("API_TOKEN", VALUE + "2")
    _restore(old)
    assert anchor_cli._cli(["--accept-restore", "vault", "--actor", "owner"]) == 2  # a reason is required
    assert anchor_cli._cli(["--accept-restore", "vault", "--actor", "owner", "--reason", "restored"]) == 0
    anchor.clear_cache()
    assert vault.read("API_TOKEN", "owner", "t") == VALUE
    assert anchor_cli._cli(["--status"]) == 0
    out = capsys.readouterr().out
    assert VALUE not in out
    if env.kind == "vault":
        assert env.token not in out
