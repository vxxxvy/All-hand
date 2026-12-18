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
import socket
import threading
from urllib.parse import urlsplit

import httpx
import pytest

from app import anchor, receipts
from tests.test_anchor import VAULT_ADDR, VAULT_ROOT, VaultCtl
from tests.test_receipts_integrity import _consistent, _fresh, _lines, _sys, data  # noqa: F401  (fixture)

pytestmark = pytest.mark.skipif(not (VAULT_ADDR and VAULT_ROOT) and os.environ.get("AGOS_REQUIRE_KMS_IT") != "1",
                                reason="needs the sandbox Vault (AGOS_TEST_VAULT_ADDR/ROOT_TOKEN)")


class PortOutage:
    """A real TCP forwarder between AGOS and the sandbox Vault (review 581-LOW: no monkeypatched outage). stop()
    closes the listening socket and every open connection, so the anchor's next request gets a real connection
    refusal from the kernel; start() listens on the same port again."""

    def __init__(self, target: str):
        u = urlsplit(target)
        self.target = (u.hostname, u.port or 80)
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.port = s.getsockname()[1]
        s.close()
        self.addr = f"http://127.0.0.1:{self.port}"
        self.lsock, self.conns, self.refused_seen = None, [], 0

    def start(self):
        ls = socket.socket()
        ls.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        ls.bind(("127.0.0.1", self.port))
        ls.listen(16)
        self.lsock = ls
        threading.Thread(target=self._accept, args=(ls,), daemon=True).start()
        return self

    def _accept(self, ls):
        while True:
            try:
                c, _ = ls.accept()
            except OSError:
                return
            try:
                u = socket.create_connection(self.target, timeout=10)
            except OSError:
                c.close()
                continue
            self.conns += [c, u]
            for a, b in ((c, u), (u, c)):
                threading.Thread(target=self._pipe, args=(a, b), daemon=True).start()

    @staticmethod
    def _pipe(a, b):
        try:
            while True:
                d = a.recv(65536)
                if not d:
                    break
                b.sendall(d)
        except OSError:
            pass
        finally:
            for x in (a, b):
                try:
                    x.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def stop(self):
        try:
            self.lsock.shutdown(socket.SHUT_RDWR)  # wakes the accept() thread (Linux), then the port is released
        except OSError:
            pass
        self.lsock.close()
        for c in self.conns:
            try:
                c.shutdown(socket.SHUT_RDWR)
                c.close()
            except OSError:
                pass
        self.conns = []

    def down(self) -> bool:
        try:
            socket.create_connection(("127.0.0.1", self.port), timeout=2).close()
            return False
        except ConnectionRefusedError:
            return True


def _broken_reason(L) -> str:
    """Why the ledger is refused, as the ledger states it (verify() itself returns only the position)."""
    sg = receipts.signer()
    try:
        head, seq, _n, pending = L._anchor(use_cache=False, repair=False, sg=sg)
        active = [] if pending else receipts._read_chain(L.path, prev=head, seq0=seq + 1, signer=sg)
        receipts.reconcile(L.stream, L.head_path, receipts.read_head(L.stream, L.head_path),
                           receipts._tail(active, head, seq), repair=False)
    except receipts.LedgerBroken as e:
        return str(e)
    return ""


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


def _through(fwd, monkeypatch, kv):
    monkeypatch.setenv("AGOS_KMS_ADDR", fwd.addr)
    kv.addr = fwd.addr


def test_2_vault_port_closed_during_the_cas_is_repaired_exactly_once(real, monkeypatch):
    """The anchor read succeeds, then the Vault port really closes before the check-and-set (kernel refusal, no
    monkeypatched error): the receipt is stored, the anchor is one step behind, and the next check repairs it."""
    _, kv = real
    fwd = PortOutage(VAULT_ADDR).start()
    _through(fwd, monkeypatch, kv)
    seen = _spy(monkeypatch, kv)
    _sys().add("note", None, True)
    stream = _stream_of(seen)
    ver1, rec1 = _vault_rec(kv, stream)
    spied = kv.cas

    def cas_after_outage(stream_, version, record):
        fwd.stop()  # the port closes now: the CAS below meets a real connection refusal
        assert fwd.down()
        return spied(stream_, version, record)
    monkeypatch.setattr(kv, "cas", cas_after_outage)
    out = _sys().add("note", None, True)  # transient (anchor_unavailable): stored, the anchor one step behind
    assert out["seq"] == 2
    monkeypatch.setattr(kv, "cas", spied)
    fwd.start()
    assert not fwd.down()
    assert _vault_rec(kv, stream)[1]["seq"] == rec1["seq"]  # Vault did not move
    _fresh()
    anchor.clear_cache()
    assert _sys().verify() == (True, None)  # the check repairs the single missing step on the real anchor
    ver2, rec2 = _vault_rec(kv, stream)
    assert rec2["seq"] == rec1["seq"] + 1 and ver2 == ver1 + 1


def test_2b_vault_port_closed_for_the_whole_write_refuses_it_and_nothing_is_stored(real, monkeypatch):
    """The port is closed before the write starts: the ledger cannot check its anchor, so the receipt is refused
    (fail closed, ReceiptNotPersisted) and the ledger does not grow; once the port is back, writing resumes."""
    _, kv = real
    fwd = PortOutage(VAULT_ADDR).start()
    _through(fwd, monkeypatch, kv)
    _sys().add("note", None, True)
    n = len(_lines(receipts.system_path()))
    fwd.stop()
    assert fwd.down()
    _fresh()
    anchor.clear_cache()
    with pytest.raises(receipts.ReceiptNotPersisted, match="anchor_unavailable"):
        _sys().add("note", None, True)
    assert len(_lines(receipts.system_path())) == n  # nothing was appended
    fwd.start()
    _fresh()
    anchor.clear_cache()
    assert _sys().add("note", None, True)["seq"] == 2
    assert _sys().verify() == (True, None)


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
    assert "refused by the anchor: rollback" in _broken_reason(_sys())  # this refusal, not any failure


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
