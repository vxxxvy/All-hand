"""Review 581 (H1, H2, H3, M1): keyed receipts, truncation detection, external anchor, torn-write quarantine.

T1  the system ledger with its last receipts deleted does not verify, and no further receipt (no tool) follows.
T2  a forged chain (every sha256 recomputed, no key) does not verify, in the system ledger and in a run journal.
T3  a run journal truncated from 4 to 2 receipts is refused on load, by run_ledger, and before the next tool.
T4  a sealed segment whose seal was deleted is refused; the seal is NOT re-created.
Plus: forged/removed head record; one-step roll-forward only; torn final line quarantined with a keyed incident
file and an incident receipt; short write cut back; no key -> nothing durable; legacy unkeyed stored copy signed
once, with a receipt; a coordinated rollback (ledger + head put back) is caught by the external anchor, and is NOT
caught with the anchor off (the declared limit, asserted so it cannot silently change).

Real files on a temporary data directory; the anchor is the KV double with Vault KV v2's contract (tests/test_anchor.py).
"""
from __future__ import annotations

import asyncio
import base64
import glob
import hashlib
import json
import os
import shutil

import pytest

from app import anchor, approvals, effects, key_authority as ka, receipts, store, tool_contract as tc, tool_registry as reg
from tests.test_anchor import KVDouble

SEND = reg.ToolSpec("mcp:mail.send", "send", {"type": "object", "required": ["to"], "properties": {
    "to": {"type": "string"}}}, "mcp:mail", "auto", "message", server="mail", remote_name="send")


@pytest.fixture
def data(tmp_path, monkeypatch):
    d = tmp_path / "data"
    d.mkdir()
    monkeypatch.setenv("AGOS_VAULT_PATH", str(d / "vault.json"))
    monkeypatch.setenv("AGOS_EFFECTS_PATH", str(d / "run_effects.sqlite3"))
    monkeypatch.setenv("AGOS_BYOK_KEK", "k" * 48)
    monkeypatch.delenv("AGOS_ANCHOR", raising=False)
    monkeypatch.setattr(store, "URL", "")
    monkeypatch.setattr(store, "KEY", "")
    monkeypatch.delenv(receipts.TEST_AUTO_LEDGER_ENV, raising=False)
    for k in ("torn_quarantined", "incident_not_recorded", "head_rolled_forward", "legacy_signed"):
        receipts.STATE.pop(k, None)
    effects.reset()
    receipts._SYS_MEM.clear()
    receipts._MAC_OK.clear()
    receipts._VERIFIED.clear()
    yield d
    effects.reset()
    receipts._SYS_MEM.clear()
    receipts._MAC_OK.clear()
    receipts._VERIFIED.clear()


@pytest.fixture
def kv(data, monkeypatch):
    monkeypatch.setenv("AGOS_ANCHOR", anchor.VAULT_KV)
    d = KVDouble()
    monkeypatch.setattr(anchor, "store", lambda: d)
    return d


class Remote:
    def __init__(self):
        self.sent = []

    async def __call__(self, spec, args):
        self.sent.append(dict(args))
        return f"sent #{len(self.sent)}"


def _launch(led, calls, runner, chain="c1"):
    async def go():
        effects.start(chain)
        approvals.RUN_ID.set(led.run_id if led is not None else "")
        receipts.LEDGER.set(led)
        receipts.TASK.set("t1")
        return [await tc.run(spec, args, runner) for spec, args in calls]
    return asyncio.run(go())


def _lines(path):
    with open(path, encoding="utf-8") as f:
        return [x for x in f.read().splitlines() if x.strip()]


def _write_lines(path, lines):
    with open(path, "w", encoding="utf-8") as f:
        f.write("".join(x + "\n" for x in lines))


def _sys():
    return receipts.SystemLedger(receipts.system_path())


def _fresh():
    """A restarted process: nothing verified is remembered."""
    receipts._MAC_OK.clear()
    receipts._VERIFIED.clear()


def _resign_unkeyed(lines):
    """The attacker without the key: every record rebuilt with a valid sha256 chain (as before #581 this verified)."""
    out, prev = [], receipts.GENESIS
    for x in lines:
        r = json.loads(x)
        r["prev"] = prev
        r["output_sha256"] = "f" * 64 if r["seq"] == 1 else r["output_sha256"]
        r["hash"] = receipts.digest(r)
        r["mac"] = hashlib.sha256(r["hash"].encode()).hexdigest()  # a plausible-looking tag, without the key
        prev = r["hash"]
        out.append(json.dumps(r, ensure_ascii=False))
    return out


# ------------------------------------------------------------------ T1: system ledger tail truncation
def test_t1_system_ledger_with_its_last_receipts_deleted_does_not_verify(data):
    remote = Remote()
    assert _launch(None, [(SEND, {"to": "a@y"}), (SEND, {"to": "b@y"})], remote, chain="t1") == ["sent #1", "sent #2"]
    path = receipts.system_path()
    lines = _lines(path)
    assert len(lines) == 4 and _sys().verify() == (True, None)
    _write_lines(path, lines[:-2])  # the last two receipts removed; what remains is a valid keyed chain
    _fresh()
    assert _sys().verify() == (False, 3)
    with pytest.raises(receipts.ReceiptNotPersisted, match="truncated"):
        _sys().add("note", None, True)
    out = _launch(None, [(SEND, {"to": "c@y"})], remote, chain="t1b")
    assert out[0].startswith(tc.ERROR_MARK) and len(remote.sent) == 2  # no tool after the truncation
    assert len(_lines(path)) == 2


def test_t1_removing_the_head_record_of_a_non_empty_ledger_is_refused(data):
    _sys().add("note", None, True)
    os.unlink(receipts.head_path(receipts.system_path()))
    _fresh()
    assert _sys().verify()[0] is False
    with pytest.raises(receipts.ReceiptNotPersisted, match="head record .* missing"):
        _sys().add("note", None, True)


def test_t1_a_forged_head_record_is_refused(data):
    for _ in range(3):
        _sys().add("note", None, True)
    hp = receipts.head_path(receipts.system_path())
    lines = _lines(receipts.system_path())
    _write_lines(receipts.system_path(), lines[:1])
    h = json.load(open(hp))
    h["count"], h["last"] = 1, json.loads(lines[0])["hash"]  # the head edited to match the truncation, no key
    json.dump(h, open(hp, "w"))
    _fresh()
    assert _sys().verify()[0] is False
    with pytest.raises(receipts.ReceiptNotPersisted, match="does not verify"):
        _sys().add("note", None, True)


# ------------------------------------------------------------------ T2: forged chains
def test_t2_a_forged_system_chain_with_recomputed_hashes_does_not_verify(data):
    for _ in range(3):
        _sys().add("note", None, True, "x")
    path = receipts.system_path()
    forged = _resign_unkeyed(_lines(path))
    _write_lines(path, forged)
    for k, x in enumerate(forged):  # the sha256 chain itself is intact: only the key can tell
        assert receipts.digest(json.loads(x)) == json.loads(x)["hash"]
    _fresh()
    assert _sys().verify() == (False, 1)
    with pytest.raises(receipts.ReceiptNotPersisted, match="mac does not verify"):
        _sys().add("note", None, True)


def test_t2_a_forged_run_journal_does_not_load_and_no_tool_runs(data):
    led = receipts.run_ledger("runF")
    remote = Remote()
    _launch(led, [(SEND, {"to": "a@y"})], remote, chain="t2")
    path = led.journal.path
    _write_lines(path, _resign_unkeyed(_lines(path)))
    _fresh()
    with pytest.raises(receipts.LedgerBroken, match="mac does not verify"):
        receipts.RunJournal("runF").load()
    with pytest.raises(receipts.LedgerBroken):
        receipts.run_ledger("runF")
    out = _launch(led, [(SEND, {"to": "b@y"})], remote, chain="t2b")
    assert out[0].startswith(tc.ERROR_MARK) and len(remote.sent) == 1


def test_t2_a_receipt_without_a_mac_is_not_accepted_into_a_journal(data):
    led = receipts.run_ledger("runM")
    rec = receipts.build(1, "runM", receipts.GENESIS, "note", None, True)  # unsigned
    with pytest.raises(receipts.ReceiptNotPersisted, match="not signed"):
        led.journal.append(rec)
    assert receipts.RunJournal("runM").load() == []


# ------------------------------------------------------------------ T3: run journal truncation
def test_t3_a_run_journal_truncated_from_4_to_2_is_refused(data):
    led = receipts.run_ledger("runT3")
    remote = Remote()
    assert _launch(led, [(SEND, {"to": "a@y"}), (SEND, {"to": "b@y"})], remote, chain="t3") == ["sent #1", "sent #2"]
    path = led.journal.path
    lines = _lines(path)
    assert len(lines) == 4
    _write_lines(path, lines[:2])
    _fresh()
    with pytest.raises(receipts.LedgerBroken, match="truncated: its head record names 4 receipts, 2 are on disk"):
        receipts.RunJournal("runT3").load()
    with pytest.raises(receipts.LedgerBroken):
        receipts.run_ledger("runT3", led.export()[:2])
    out = _launch(led, [(SEND, {"to": "c@y"})], remote, chain="t3b")
    assert out[0].startswith(tc.ERROR_MARK) and len(remote.sent) == 2
    assert len(_lines(path)) == 2


def test_t3_a_run_journal_deleted_with_its_head_left_is_refused(data):
    led = receipts.run_ledger("runD")
    led.add("note", None, True)
    os.unlink(led.journal.path)
    _fresh()
    with pytest.raises(receipts.LedgerBroken, match="truncated"):
        receipts.RunJournal("runD").load()


# ------------------------------------------------------------------ T4: missing seal is refused, never re-created
def test_t4_a_sealed_segment_without_its_seal_is_refused_and_not_resealed(data, monkeypatch):
    monkeypatch.setenv(receipts.SEGMENT_ENV, "2")
    led = _sys()
    for _ in range(5):
        led.add("note", None, True)
    assert led._sealed() == [1, 2] and led.verify() == (True, None)
    seal1 = led.seal_path(1)
    os.unlink(seal1)
    _fresh()
    assert led.verify() == (False, 1)
    with pytest.raises(receipts.ReceiptNotPersisted, match="segment 1 has no seal"):
        led.add("note", None, True)
    assert not os.path.exists(seal1)  # never re-created


def test_t4_a_forged_seal_is_refused(data, monkeypatch):
    monkeypatch.setenv(receipts.SEGMENT_ENV, "2")
    led = _sys()
    for _ in range(3):
        led.add("note", None, True)
    seal = json.load(open(led.seal_path(1)))
    seal["mac"] = "0" * 64
    json.dump(seal, open(led.seal_path(1), "w"))
    _fresh()
    assert led.verify()[0] is False
    with pytest.raises(receipts.ReceiptNotPersisted):
        led.add("note", None, True)


def test_a_crash_between_the_seal_and_the_rename_is_completed_from_the_seal(data, monkeypatch):
    monkeypatch.setenv(receipts.SEGMENT_ENV, "2")
    led = _sys()
    real = os.rename
    calls = []

    def crash(a, b):
        calls.append(b)
        raise OSError("killed before the rename")
    monkeypatch.setattr(os, "rename", crash)
    led.add("note", None, True)
    led.add("note", None, True)  # rotation: seal written, rename fails (counted, the receipt stays committed)
    monkeypatch.setattr(os, "rename", real)
    assert calls and os.path.exists(led.seal_path(1)) and not os.path.exists(led.segment_path(1))
    assert led.verify() == (True, None)  # read-only: the active file is checked as the sealed segment
    led.add("note", None, True)  # completes the rename after checking it against the seal
    assert led._sealed() == [1] and led.verify() == (True, None) and len(led.all()) == 3


# ------------------------------------------------------------------ M1: torn final line
def test_a_torn_final_line_is_quarantined_with_an_incident_not_a_permanent_stop(data):
    led = receipts.run_ledger("runTorn")
    led.add("note", None, True, "a")
    path = led.journal.path
    with open(path, "ab") as f:
        f.write(b'{"seq": 2, "run_id": "runTorn", "ki')  # a kill -9 in the middle of the next append
    _fresh()
    rec = led.add("note", None, True, "b")  # the next append proceeds (before #581 fix: LedgerBroken forever)
    assert rec["seq"] == 2 and [r["seq"] for r in receipts.RunJournal("runTorn").load()] == [1, 2]
    q = glob.glob(path + ".torn.*.json")
    assert len(q) == 1
    inc = json.load(open(q[0]))
    assert base64.b64decode(inc["bytes_b64"]) == b'{"seq": 2, "run_id": "runTorn", "ki'
    body = {k: v for k, v in inc.items() if k != "mac"}
    assert receipts.signer().verify(b"agos-receipts-torn|" + ka.canon(body), inc["mac"])  # keyed incident record
    sys_items = _sys().all()
    assert any(r["kind"] == "incident" and r["facts"]["action"] == "torn_write_quarantined"
               and r["facts"]["quarantine"] == os.path.basename(q[0]) for r in sys_items)
    assert receipts.STATE["torn_quarantined"] == 1 and _sys().verify() == (True, None)


def test_a_torn_tail_is_quarantined_on_load_too(data):
    led = receipts.run_ledger("runTornL")
    led.add("note", None, True)
    with open(led.journal.path, "ab") as f:
        f.write(b'{"partial')
    _fresh()
    assert len(receipts.RunJournal("runTornL").load()) == 1
    assert glob.glob(led.journal.path + ".torn.*.json")


def test_a_torn_system_ledger_line_is_quarantined_and_receipted_in_it(data):
    _sys().add("note", None, True)
    with open(receipts.system_path(), "ab") as f:
        f.write(b'{"seq": 2')
    _fresh()
    _sys().add("note", None, True)
    kinds = [(r["seq"], r["kind"]) for r in _sys().all()]
    assert kinds == [(1, "note"), (2, "note"), (3, "incident")] and _sys().verify() == (True, None)


def test_a_short_write_is_cut_back_and_the_next_append_works(data, monkeypatch):
    led = receipts.run_ledger("runShort")
    led.add("note", None, True)
    path = led.journal.path
    before = open(path, "rb").read()
    real = os.write

    def half(fd, b):
        return real(fd, b[: len(b) // 2])
    monkeypatch.setattr(os, "write", half)
    with pytest.raises(receipts.ReceiptNotPersisted, match="short write"):
        led.add("note", None, True)
    monkeypatch.setattr(os, "write", real)
    assert open(path, "rb").read() == before  # nothing half-written stays
    assert led.add("note", None, True)["seq"] == 2 and not glob.glob(path + ".torn.*")


def test_a_failed_head_write_removes_the_line_again(data, monkeypatch):
    led = receipts.run_ledger("runHead")
    led.add("note", None, True)
    before = open(led.journal.path, "rb").read()
    real = receipts._write_atomic

    def fail(p, b, *a):
        if p.endswith(".head.json"):
            raise OSError("disk full")  # before the replace: the old head stays, so the line is cut back
        return real(p, b, *a)
    monkeypatch.setattr(receipts, "_write_atomic", fail)
    with pytest.raises(receipts.ReceiptNotPersisted):
        led.add("note", None, True)
    monkeypatch.setattr(receipts, "_write_atomic", real)
    assert open(led.journal.path, "rb").read() == before and len(led) == 1


def test_a_crash_after_the_line_and_before_its_head_rolls_forward_once_only(data):
    led = receipts.run_ledger("runRF")
    led.add("note", None, True)
    hp = led.journal.head_path
    old_head = open(hp, "rb").read()
    led.add("note", None, True)
    open(hp, "wb").write(old_head)  # as if killed after the line's fsync, before its head record
    _fresh()
    assert len(receipts.RunJournal("runRF").load()) == 2 and receipts.STATE["head_rolled_forward"] == 1
    led.add("note", None, True)
    led.add("note", None, True)
    open(hp, "wb").write(old_head)  # two receipts beyond the head: not a crash, refused
    _fresh()
    with pytest.raises(receipts.LedgerBroken, match="does not match its head record"):
        receipts.RunJournal("runRF").load()


# ------------------------------------------------------------------ keys
def test_without_an_integrity_key_nothing_durable_is_written_and_no_tool_runs(data, monkeypatch):
    monkeypatch.delenv("AGOS_BYOK_KEK")
    monkeypatch.delenv(receipts.TEST_KEY_ENV)  # the suite's test key off too: no key at all
    with pytest.raises(receipts.ReceiptNotPersisted, match="integrity key unavailable"):
        _sys().add("note", None, True)
    led = receipts.run_ledger("runNoKey")
    assert not led.durable
    remote = Remote()
    out = _launch(led, [(SEND, {"to": "a@y"})], remote, chain="nk")
    assert out[0].startswith(tc.ERROR_MARK) and remote.sent == []
    assert not os.path.exists(receipts.system_path()) and not os.path.exists(receipts.run_journal_path("runNoKey"))


def test_a_ledger_signed_with_another_key_does_not_verify(data, monkeypatch):
    _sys().add("note", None, True)
    monkeypatch.setenv("AGOS_BYOK_KEK", "z" * 48)
    _fresh()
    assert _sys().verify()[0] is False


def test_a_legacy_unkeyed_stored_copy_is_signed_once_with_a_receipt(data):
    old = receipts.Ledger("runLegacy")  # runs.data.receipts as main wrote them (unkeyed)
    old.add("note", None, True, "a")
    old.add("note", None, True, "b")
    stored = old.export()
    assert all("mac" not in r for r in stored)
    led = receipts.run_ledger("runLegacy", stored)
    assert led.keyed and len(led) == 2 and led.verify() == (True, None)
    assert all(r.get("mac") for r in receipts.RunJournal("runLegacy").load())
    mig = [r for r in _sys().all() if r["kind"] == "migration"]
    assert len(mig) == 1 and mig[0]["facts"]["count"] == 2 and mig[0]["facts"]["run_id"] == "runLegacy"


def test_a_stored_copy_ahead_of_an_existing_journal_is_refused(data):
    led = receipts.run_ledger("runAhead")
    led.add("note", None, True)
    longer = led.export()
    other = receipts.Ledger("runAhead", longer)
    other.add("note", None, True)
    with pytest.raises(receipts.LedgerBroken, match="ahead of the run's receipt journal"):
        receipts.run_ledger("runAhead", other.export())


# ------------------------------------------------------------------ the external anchor: coordinated rollback
def _snapshot(paths):
    return {p: open(p, "rb").read() for p in paths if os.path.exists(p)}


def _restore(snap):
    for p, b in snap.items():
        open(p, "wb").write(b)


def test_a_rollback_of_ledger_and_head_together_is_refused_by_the_anchor(kv):
    path, hp = receipts.system_path(), receipts.head_path(receipts.system_path())
    _sys().add("note", None, True)
    snap = _snapshot([path, hp])  # a consistent, validly keyed older copy (a backup)
    _sys().add("note", None, True)
    _sys().add("note", None, True)
    _restore(snap)
    _fresh()
    assert _sys().verify()[0] is False
    with pytest.raises(receipts.ReceiptNotPersisted, match="rollback"):
        _sys().add("note", None, True)


def test_a_run_journal_rollback_is_refused_by_the_anchor(kv):
    led = receipts.run_ledger("runRB")
    led.add("note", None, True)
    snap = _snapshot([led.journal.path, led.journal.head_path])
    led.add("note", None, True)
    _restore(snap)
    _fresh()
    with pytest.raises(receipts.LedgerBroken, match="rollback"):
        receipts.RunJournal("runRB").load()


def test_a_journal_and_head_both_deleted_is_refused_by_the_anchor(kv):
    led = receipts.run_ledger("runDel")
    led.add("note", None, True)
    os.unlink(led.journal.path)
    os.unlink(led.journal.head_path)
    _fresh()
    with pytest.raises(receipts.LedgerBroken, match="unsealed"):
        receipts.RunJournal("runDel").load()


def test_the_anchor_unavailable_fails_closed(kv):
    _sys().add("note", None, True)
    kv.down = True
    with pytest.raises(receipts.ReceiptNotPersisted, match="anchor_unavailable"):
        _sys().add("note", None, True)
    kv.down = False
    assert _sys().add("note", None, True)["seq"] == 2


def test_declared_limit_without_the_anchor_a_coordinated_rollback_is_not_detected(data):
    """AGOS_ANCHOR=off (the default): putting back an older, validly keyed copy of BOTH the ledger and its head
    record verifies. Asserted here so the documented limit (RECEIPTS_STORAGE.md) cannot change silently."""
    path, hp = receipts.system_path(), receipts.head_path(receipts.system_path())
    _sys().add("note", None, True)
    snap = _snapshot([path, hp])
    _sys().add("note", None, True)
    _restore(snap)
    _fresh()
    assert anchor.mode() == anchor.OFF and _sys().verify() == (True, None)


def test_copying_a_journal_with_its_head_to_another_run_is_refused(data):
    a = receipts.run_ledger("runA")
    a.add("note", None, True)
    b = receipts.run_journal_path("runB")
    shutil.copy(a.journal.path, b)
    shutil.copy(a.journal.head_path, receipts.head_path(b))
    _fresh()
    with pytest.raises(receipts.LedgerBroken, match="head record of rr-"):
        receipts.RunJournal("runB").load()  # the head is sealed for runA's stream


# ------------------------------------------------------------------ 581-H4: a failure AFTER the head record is in place
# The head file has replaced the old one, so it names the new receipt: the line must never be cut back, or every
# later append and load is refused (head n+1, file n) and an enabled anchor is advanced to a receipt that is gone.
def _consistent(path, hp, n):
    assert len(_lines(path)) == n and json.load(open(hp))["count"] == n


def _anchor_down_during_advance(monkeypatch, kv, times=1):
    real, left = anchor.advance, [times]

    def adv(*a):
        if left[0] > 0:
            left[0] -= 1
            kv.down = True
            try:
                return real(*a)
            finally:
                kv.down = False
        return real(*a)
    monkeypatch.setattr(anchor, "advance", adv)


def test_system_ledger_anchor_outage_after_the_head_write_commits_and_recovers(kv, monkeypatch):
    path, hp = receipts.system_path(), receipts.head_path(receipts.system_path())
    _sys().add("note", None, True)
    _anchor_down_during_advance(monkeypatch, kv)
    assert _sys().add("note", None, True)["seq"] == 2  # committed: the head names it and the line is kept
    _consistent(path, hp, 2)
    assert receipts.STATE.get("anchor_advance_failed", 0) >= 1
    _fresh()
    assert _sys().add("note", None, True)["seq"] == 3  # the outage is over: the next check repairs the one step
    assert _sys().verify() == (True, None)
    _consistent(path, hp, 3)
    seal = json.load(open(hp))["seal"]
    assert anchor.check(receipts.SYSTEM_STREAM, seal, seal["digest"]) == "fresh"  # anchor = head, never ahead


def test_run_journal_anchor_outage_after_the_head_write_commits_and_recovers(kv, monkeypatch):
    led = receipts.run_ledger("runH4")
    led.add("note", None, True)
    _anchor_down_during_advance(monkeypatch, kv)
    led.add("note", None, True)
    _consistent(led.journal.path, led.journal.head_path, 2)
    _fresh()
    assert [r["seq"] for r in receipts.RunJournal("runH4").load()] == [1, 2]
    led2 = receipts.run_ledger("runH4")
    led2.add("note", None, True)
    _consistent(led.journal.path, led.journal.head_path, 3)
    seal = json.load(open(led.journal.head_path))["seal"]
    assert anchor.check(receipts.run_stream("runH4"), seal, seal["digest"]) == "fresh"


def test_anchor_off_a_failed_directory_fsync_after_the_head_replace_commits(data, monkeypatch):
    path, hp = receipts.system_path(), receipts.head_path(receipts.system_path())
    _sys().add("note", None, True)
    real = receipts._fsync_dir

    def fail(p):
        if p.endswith(".head.json"):
            raise OSError("EIO")
        return real(p)
    monkeypatch.setattr(receipts, "_fsync_dir", fail)
    assert _sys().add("note", None, True)["seq"] == 2
    _consistent(path, hp, 2)
    assert receipts.STATE.get("head_dir_fsync_failed", 0) >= 1
    monkeypatch.setattr(receipts, "_fsync_dir", real)
    _fresh()
    assert _sys().add("note", None, True)["seq"] == 3 and _sys().verify() == (True, None)


def test_a_crash_that_loses_the_replaced_head_rolls_forward_once(data):
    """The directory fsync failed and the machine crashed: the OLD head is back, one behind the fsync'd line."""
    path, hp = receipts.system_path(), receipts.head_path(receipts.system_path())
    _sys().add("note", None, True)
    old = open(hp, "rb").read()
    _sys().add("note", None, True)
    open(hp, "wb").write(old)
    _fresh()
    assert _sys().add("note", None, True)["seq"] == 3 and _sys().verify() == (True, None)


def test_a_non_transient_anchor_refusal_after_the_head_write_fails_closed_without_cutting_back(kv, monkeypatch):
    path, hp = receipts.system_path(), receipts.head_path(receipts.system_path())
    _sys().add("note", None, True)

    def refuse(*a):
        raise anchor.AnchorError("conflict")
    monkeypatch.setattr(anchor, "advance", refuse)
    with pytest.raises(receipts.ReceiptUnanchored, match="stored on disk, not anchored.*conflict"):
        _sys().add("note", None, True)
    _consistent(path, hp, 2)  # head and file agree: not bricked by the agent; the anchor decides next


def test_a_failure_before_the_head_replace_is_not_reported_as_unanchored(data, monkeypatch):
    """Only a receipt the head already names is "stored, not anchored"; a failed head write is "not saved"."""
    _sys().add("note", None, True)
    monkeypatch.setattr(receipts, "_write_head", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(receipts.ReceiptNotPersisted) as ei:
        _sys().add("note", None, True)
    assert not isinstance(ei.value, receipts.ReceiptUnanchored)


def test_the_tool_message_says_stored_not_anchored(monkeypatch):
    from app import tool_contract
    t = tool_contract.NO_RECEIPT_TEXT.format(err="x", tool="t", why="w", effect="",
                                             what=tool_contract.UNANCHORED_WHAT)
    assert "حُفظ إيصال" in t and "لم يُحفظ" not in t
