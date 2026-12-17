"""Review 581, blocking item: the receipt ledger against a REAL HashiCorp Vault KV v2 anchor (not KVDouble).

Runs only with a throwaway sandbox Vault (AGOS_TEST_VAULT_ADDR + AGOS_TEST_VAULT_ROOT_TOKEN, as in CI); with
AGOS_REQUIRE_KMS_IT=1 (CI) a missing Vault is a failure, never a skip. Scenarios (review 581 acceptance):
  1. advance then check in the healthy case: the Vault record follows the ledger head, a restart verifies.
  2. a transient outage during advance, then exactly one repair step on the next check.
  3. a rollback of the ledger files and a cloned instance (fork) are refused by the real anchor.
  4. ReceiptUnanchored from a REAL rejection: a competing writer lands between the anchor read and the CAS, so
     Vault itself refuses the check-and-set (cas_required), and the receipt is reported stored-not-anchored.
"""
from __future__ import annotations

import json
import os
import shutil

import httpx
import pytest

from app import anchor, receipts
from tests.test_anchor import VAULT_ADDR, VAULT_ROOT, VaultCtl
from tests.test_receipts_integrity import _consistent, _fresh, _lines, _sys, data  # noqa: F401  (fixture)

pytestmark = pytest.mark.skipif(not (VAULT_ADDR and VAULT_ROOT) and os.environ.get("AGOS_REQUIRE_KMS_IT") != "1",
                                reason="needs the sandbox Vault (AGOS_TEST_VAULT_ADDR/ROOT_TOKEN)")


@pytest.fixture
def real(data, monkeypatch, tmp_path):  # noqa: F811
    assert VAULT_ADDR and VAULT_ROOT, "AGOS_REQUIRE_KMS_IT=1 but no sandbox Vault"
    ctl = VaultCtl(monkeypatch, tmp_path)
    monkeypatch.setenv("AGOS_ANCHOR", anchor.VAULT_KV)
    anchor.clear_cache()
    kv = anchor.VaultKV()
    monkeypatch.setattr(anchor, "store", lambda: kv)
    assert isinstance(anchor.store(), anchor.VaultKV) and anchor.enforced()
    yield ctl, kv
    anchor.clear_cache()


def _vault_rec(kv, stream):
    ver, rec = kv.read(stream)
    return ver, rec


def _stream_of(kv_calls):
    assert kv_calls, "the ledger never wrote to the anchor"
    return kv_calls[-1]


def _spy(monkeypatch, kv):
    seen, real_cas = [], kv.cas

    def cas(stream, version, record):
        seen.append(stream)
        return real_cas(stream, version, record)
    monkeypatch.setattr(kv, "cas", cas)
    return seen


def test_1_advance_then_check_follows_the_head_and_survives_a_restart(real, monkeypatch):
    _, kv = real
    seen = _spy(monkeypatch, kv)
    for _ in range(3):
        _sys().add("note", None, True)
    stream = _stream_of(seen)
    ver, rec = _vault_rec(kv, stream)
    head = json.load(open(receipts.head_path(receipts.system_path())))
    assert stream == "receipts-system" and head["count"] == 3
    assert rec["seq"] == head["count"] + 1 and ver == 4  # seal format: seq = count + 1; one CAS per seal
    _fresh()
    anchor.clear_cache()
    assert _sys().verify() == (True, None)
    assert _vault_rec(kv, stream)[0] == ver  # a check reads, it does not write


def test_2_transient_outage_during_advance_is_repaired_exactly_once(real, monkeypatch):
    _, kv = real
    seen = _spy(monkeypatch, kv)
    _sys().add("note", None, True)
    stream = _stream_of(seen)
    ver1, rec1 = _vault_rec(kv, stream)
    real_adv = anchor.advance

    def down(*a):
        raise anchor.AnchorError("anchor_unavailable")
    monkeypatch.setattr(anchor, "advance", down)
    out = _sys().add("note", None, True)  # transient (anchor_unavailable): stored, the anchor one step behind
    assert out["seq"] == 2
    monkeypatch.setattr(anchor, "advance", real_adv)
    assert _vault_rec(kv, stream)[1]["seq"] == rec1["seq"]  # Vault did not move
    _fresh()
    anchor.clear_cache()
    assert _sys().verify() == (True, None)  # the check repairs the single missing step on the real anchor
    ver2, rec2 = _vault_rec(kv, stream)
    assert rec2["seq"] == rec1["seq"] + 1 and ver2 == ver1 + 1


def test_3a_rollback_of_the_ledger_files_is_refused_by_the_real_anchor(real, monkeypatch, tmp_path):
    path, hp = receipts.system_path(), receipts.head_path(receipts.system_path())
    _sys().add("note", None, True)
    old = tmp_path / "old"
    old.mkdir()
    shutil.copy2(path, old / "l")
    shutil.copy2(hp, old / "h")
    _sys().add("note", None, True)
    shutil.copy2(old / "l", path)
    shutil.copy2(old / "h", hp)
    _fresh()
    anchor.clear_cache()
    ok, why = _sys().verify()
    assert ok is False and why


def test_3b_a_cloned_instance_that_advances_first_makes_the_original_refuse(real, monkeypatch, tmp_path):
    """Fork: two copies of the same ledger both try to extend it; the real anchor admits only one line."""
    path, hp = receipts.system_path(), receipts.head_path(receipts.system_path())
    _sys().add("note", None, True)
    a = tmp_path / "a"
    a.mkdir()
    shutil.copy2(path, a / "l")
    shutil.copy2(hp, a / "h")
    _sys().add("note", None, True)  # instance B extends the line (seq 2 on Vault)
    shutil.copy2(a / "l", path)  # instance A: the pre-fork copy, extended independently
    shutil.copy2(a / "h", hp)
    _fresh()
    anchor.clear_cache()
    with pytest.raises(receipts.ReceiptNotPersisted):
        _sys().add("note", None, True)


def test_4_receipt_unanchored_from_a_real_vault_cas_rejection(real, monkeypatch):
    """The competing write goes to Vault between the anchor's read and its check-and-set; Vault (cas_required)
    refuses the stale version. Nothing here fakes the refusal: kv.cas reaches the server and returns False."""
    ctl, kv = real
    seen = _spy(monkeypatch, kv)
    path, hp = receipts.system_path(), receipts.head_path(receipts.system_path())
    _sys().add("note", None, True)
    stream = _stream_of(seen)
    real_cas, raced = kv.cas, []

    def racing_cas(s, version, record):
        if not raced:
            raced.append(version)
            r = httpx.post(f"{VAULT_ADDR}/v1/{ctl.mount}/data/{_env()}/{s}",
                           json={"options": {"cas": version}, "data": {"competing": "writer"}},
                           headers={"X-Vault-Token": ctl.token}, timeout=10)
            assert r.status_code == 200, r.status_code  # the competitor's CAS at this version wins
        return real_cas(s, version, record)
    monkeypatch.setattr(kv, "cas", racing_cas)
    with pytest.raises(receipts.ReceiptUnanchored, match="stored on disk, not anchored"):
        _sys().add("note", None, True)
    assert raced, "the race was not exercised"
    r = httpx.get(f"{VAULT_ADDR}/v1/{ctl.mount}/data/{_env()}/{stream}", headers={"X-Vault-Token": VAULT_ROOT},
                  timeout=10).json()["data"]
    assert r["data"] == {"competing": "writer"} and r["metadata"]["version"] == raced[0] + 1
    _consistent(path, hp, 2)  # stored on disk, the line is not cut back (581-H4)


def _env():
    from app import key_authority as ka
    return ka.env_name()
