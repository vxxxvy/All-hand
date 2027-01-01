"""A forged receipt is rejected (review of #647 by all-us, round 2, item 5.3): written before receipts.py stopped
importing app.key_authority and kept unchanged after, so it proves the injected signer does the same job.

Forgeries: a receipt whose output was changed (hash mismatch), a chain rebuilt with the right hashes but no key, a
chain signed with another key, and a receipt moved to another run (the mac binds run id and hash)."""
import hashlib

import pytest

from app import receipts

KEY = hashlib.sha256(b"forgery-test-key").digest()
OTHER = hashlib.sha256(b"not-the-key").digest()


def _ledger(key=KEY, run="run-1"):
    lg = receipts.Ledger(run, mac_key=key)
    lg.add("tool", "web_search", True, {"q": "price"}, {"result": "100 SAR"})
    lg.add("tool", "fetch", True, {"url": "https://example.invalid"}, {"status": 200})
    return lg


def test_an_honest_chain_verifies():
    lg = _ledger()
    assert lg.verify() == (True, None)
    assert receipts.Ledger("run-1", lg.export(), mac_key=KEY).verify() == (True, None)


def test_a_changed_receipt_is_rejected():
    stored = _ledger().export()
    stored[0]["output"] = {"result": "1 SAR"}
    with pytest.raises(receipts.LedgerBroken):
        receipts.Ledger("run-1", stored, mac_key=KEY)


def test_a_chain_rebuilt_without_the_key_is_rejected():
    forged = _ledger(key=None).export()  # right hashes and links, no mac
    with pytest.raises(receipts.LedgerBroken):
        receipts.Ledger("run-1", forged, mac_key=KEY)


def test_a_chain_signed_with_another_key_is_rejected():
    forged = _ledger(key=OTHER).export()
    with pytest.raises(receipts.LedgerBroken):
        receipts.Ledger("run-1", forged, mac_key=KEY)


def test_a_receipt_moved_to_another_run_is_rejected():
    stored = _ledger(run="run-1").export()
    with pytest.raises(receipts.LedgerBroken):
        receipts.Ledger("run-2", [{**r, "run_id": "run-2"} for r in stored], mac_key=KEY)


def test_the_durable_signer_rejects_a_forged_mac():
    sg = receipts.signer()  # the test signer of tests/conftest.py (no KEK configured)
    msg = b"agos-receipts-head|" + b"{}"
    tag = sg.mac(msg)
    assert sg.verify(msg, tag)
    assert not sg.verify(msg, "0" * len(tag)) and not sg.verify(msg + b"x", tag) and not sg.verify(msg, "")
