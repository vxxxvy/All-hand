"""Operations receipts are keyed (HMAC-SHA256, key from AGOS_BYOK_KEK, not stored in the operations DB) and every row
is sealed. An attacker who can rewrite the SQLite file and recompute the plain SHA-256 chain is still detected."""
import json
import sqlite3

import pytest

from app import operations, receipts
from ops_env import setup


@pytest.fixture
def env(tmp_path, monkeypatch):
    return setup(tmp_path, monkeypatch)


def _registration():
    op = operations.create("registration", "shop.example", {"service": "shop.example"})
    operations.transition(op["id"], "awaiting_owner", reason="hand-off opened")
    operations.transition(op["id"], "owner_reported", reason="owner says done")
    return op["id"]


def _raw(op_id):
    c = sqlite3.connect(operations.path())
    status, data, recs = c.execute("select status, data, receipts from ops where id = ?", (op_id,)).fetchone()
    c.close()
    return status, json.loads(data), json.loads(recs)


def _write(op_id, **cols):
    c = sqlite3.connect(operations.path())
    for k, v in cols.items():
        c.execute(f"update ops set {k} = ? where id = ?", (v if isinstance(v, str) else json.dumps(v), op_id))
    c.commit()
    c.close()
    operations.reset()


def _forge_chain(op_id, recs, extra=None):
    """What an attacker without the key can do: rebuild a valid unkeyed SHA-256 chain over edited receipts."""
    led = receipts.Ledger(op_id)
    for r in recs:
        led.add(r["kind"], r["tool"], r["ok"], input=r["input"], output=r["output"], facts=r["facts"],
                task=r["task"], agent=r["agent"])
    if extra:
        led.add(*extra["args"], facts=extra["facts"])
    out = led.export()
    assert receipts.Ledger(op_id, out).verify() == (True, None)  # the plain chain is perfectly valid
    return out


def test_every_operation_receipt_is_keyed(env):
    oid = _registration()
    _, _, recs = _raw(oid)
    assert recs and all(len(r.get("mac", "")) == 64 for r in recs)
    assert operations.verify(oid) == (True, None)
    assert operations.public(operations.get(oid))["receipts"]["keyed"] is True
    # the key is not in the database file
    key = operations._rkey()
    with open(operations.path(), "rb") as f:
        assert key not in f.read() and key.hex().encode() not in open(operations.path(), "rb").read()


def test_rebuilt_unkeyed_chain_with_forged_active_is_detected(env):
    oid = _registration()
    status, data, recs = _raw(oid)
    forged = _forge_chain(oid, recs, {"args": ("op.transition", "registration", True),
                                      "facts": {"from": "owner_reported", "to": "active",
                                                "evidence": "account_page_shows_identity"}})
    _write(oid, status="active", receipts=forged)
    assert operations.get(oid)["status"] == "active"  # the row says active ...
    ok, at = operations.verify(oid)
    assert ok is False and at == 1  # ... but the first receipt's MAC does not match: detected
    assert operations.public(operations.get(oid))["receipts"]["chain_ok"] is False
    with pytest.raises(operations.OpError, match="tampered|chain broken"):
        operations.receipt(oid, "x", True)


def test_status_edit_alone_is_detected_and_blocks_writes(env):
    oid = _registration()
    _write(oid, status="active")  # receipts untouched, only the status column
    assert operations.verify(oid) == (False, 0)
    with pytest.raises(operations.OpError, match="tampered"):
        operations.transition(oid, "revoked", reason="x")


def test_receipt_edit_with_recomputed_hashes_is_detected(env):
    oid = _registration()
    _, _, recs = _raw(oid)
    recs[1]["input"] = recs[1]["input"].replace("hand-off opened", "verified by service")
    forged = _forge_chain(oid, recs)
    # keep the original MACs to make the forgery as good as possible
    for f, r in zip(forged, _raw(oid)[2]):
        f["mac"] = r["mac"]
    _write(oid, receipts=forged)
    ok, at = operations.verify(oid)
    assert ok is False and at is not None and at >= 1  # the rebuilt hashes no longer match the keyed MACs


def test_dropping_trailing_receipts_is_detected(env):
    oid = _registration()
    _, _, recs = _raw(oid)
    _write(oid, receipts=recs[:-1], status="awaiting_owner")  # a valid keyed prefix, an older status
    assert operations.verify(oid) == (False, 0)


def test_no_kek_means_no_unprotected_receipts(env, monkeypatch):
    monkeypatch.delenv("AGOS_BYOK_KEK")
    with pytest.raises(operations.OpError, match="no_receipt_key"):
        operations.create("registration", "shop.example", {})


def test_run_ledger_stays_unkeyed_and_says_so(env):
    led = receipts.Ledger("run_1")
    led.add("tool", "web_search", True, input="q", output="r")
    assert "mac" not in led.export()[0] and led.summary()["keyed"] is False
    keyed = receipts.Ledger("run_1", mac_key=b"k" * 32)
    keyed.add("tool", "web_search", True, input="q", output="r")
    with pytest.raises(receipts.LedgerBroken):
        receipts.Ledger("run_1", [{**keyed.export()[0], "mac": "0" * 64}], mac_key=b"k" * 32)
    with pytest.raises(receipts.LedgerBroken):
        receipts.Ledger("run_1", keyed.export(), mac_key=b"x" * 32)
