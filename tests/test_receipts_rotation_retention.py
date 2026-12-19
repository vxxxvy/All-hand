"""F2, bounded growth: the system ledger in sealed segments, and the retention of run journals.

- Rotation: the active segment is sealed at AGOS_RECEIPTS_SEGMENT_RECORDS receipts; the chain continues across
  segments (one chain, verified as one).
- Cross-segment tampering: an edited record in a sealed segment (even with its size and mtime restored), an edited
  or recomputed seal, a deleted segment, all stop the next append and the tool does not run.
- Bounded cost: the work of one append (records and bytes verified) does not grow with the total history; a fresh
  process verifies every segment once ("at open").
- Retention: deletes only old journals of finished runs whose stored copy holds the same chain, never a live,
  resumable, young or unknown run, and only after a `retention` receipt is persisted.
"""
from __future__ import annotations

import asyncio
import json
import os
import time

import pytest

from app import approvals, effects, receipts, store, tool_contract as tc, tool_registry as reg

SEND = reg.ToolSpec("mcp:mail.send", "send", {"type": "object", "required": ["to"], "properties": {
    "to": {"type": "string"}}}, "mcp:mail", "auto", "message", server="mail", remote_name="send")


@pytest.fixture
def data(tmp_path, monkeypatch):
    d = tmp_path / "data"
    d.mkdir()
    monkeypatch.setenv("AGOS_VAULT_PATH", str(d / "vault.json"))
    monkeypatch.setenv("AGOS_EFFECTS_PATH", str(d / "run_effects.sqlite3"))
    monkeypatch.setenv(receipts.SEGMENT_ENV, "5")
    monkeypatch.setattr(store, "URL", "")
    monkeypatch.setattr(store, "KEY", "")
    monkeypatch.delenv(receipts.TEST_AUTO_LEDGER_ENV, raising=False)
    effects.reset()
    receipts._VERIFIED.clear()
    receipts._SYS_MEM.clear()
    yield d
    effects.reset()
    receipts._VERIFIED.clear()


def sysled():
    return receipts.SystemLedger(receipts.system_path())


def fill(n):
    led = sysled()
    for i in range(n):
        led.add("note", None, True, f"in {i}", f"out {i}")
    return led


def send_adhoc(chain="c1"):
    sent = []

    async def runner(spec, args):
        sent.append(args)
        return "sent"

    async def go():
        effects.start(chain)
        approvals.RUN_ID.set("")
        receipts.LEDGER.set(None)
        return await tc.run(SEND, {"to": "x@y"}, runner)
    return asyncio.run(go()), sent


def edit_line(path, idx, field, value, keep_size_and_mtime=False):
    st = os.stat(path)
    with open(path, encoding="utf-8") as f:
        lines = f.read().splitlines()
    rec = json.loads(lines[idx])
    rec[field] = value
    lines[idx] = json.dumps(rec, ensure_ascii=False)
    data = ("\n".join(lines) + "\n").encode("utf-8")
    if keep_size_and_mtime:
        assert len(data) == st.st_size
    with open(path, "wb") as f:
        f.write(data)
    if keep_size_and_mtime:
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
        assert os.stat(path).st_size == st.st_size and os.stat(path).st_mtime_ns == st.st_mtime_ns


# ------------------------------------------------------------------ rotation
def test_rotation_seals_segments_and_keeps_one_chain(data):
    led = fill(12)
    assert [os.path.exists(led.segment_path(k)) for k in (1, 2, 3)] == [True, True, False]
    assert all(os.path.exists(led.seal_path(k)) for k in (1, 2))
    items = led.all()
    assert [r["seq"] for r in items] == list(range(1, 13))
    assert receipts.Ledger(receipts.SYSTEM_RUN_ID, items).verify() == (True, None)  # one chain across segments
    seal2 = json.load(open(led.seal_path(2)))
    seal1 = json.load(open(led.seal_path(1)))
    assert (seal1["first_seq"], seal1["last_seq"], seal2["first_seq"], seal2["last_seq"]) == (1, 5, 6, 10)
    assert seal2["prev_head"] == seal1["head"] == items[4]["hash"]
    with open(led.path, encoding="utf-8") as f:
        first_active = json.loads(f.readline())
    assert first_active["prev"] == seal2["head"] and first_active["seq"] == 11
    assert led.verify() == (True, None)


def test_a_sealed_segment_whose_seal_is_missing_is_refused_not_resealed(data):
    """Review 581-H2: the seal is written BEFORE the rename (tests/test_receipts_integrity.py covers that crash), so
    a segment without its seal is never a crash state: it is refused, and the seal is never re-created."""
    led = fill(5)
    os.unlink(led.seal_path(1))
    receipts._VERIFIED.clear()
    with pytest.raises(receipts.ReceiptNotPersisted, match="segment 1 has no seal"):
        led.add("note", None, True)
    assert not os.path.exists(led.seal_path(1)) and led.verify()[0] is False and len(led.all()) == 5


# ------------------------------------------------------------------ cross-segment tampering
@pytest.mark.parametrize("how", ["record", "record_same_size_and_mtime", "seal_head", "seal_recomputed",
                                 "segment_deleted", "segment_swapped"])
def test_tampering_with_a_sealed_segment_stops_the_next_tool(data, monkeypatch, how):
    led = fill(12)  # segments 1 and 2 sealed, 2 receipts active
    settle(monkeypatch)
    assert send_adhoc("c0")[0] == "sent"  # the cache is warm and trusted: segments verified once by this process
    assert receipts.VERIFY_STATS["records_last_append"] <= 2 * receipts.segment_records()
    seg1, seal1 = led.segment_path(1), led.seal_path(1)
    if how == "record":
        edit_line(seg1, 1, "output_sha256", "f" * 64)
    elif how == "record_same_size_and_mtime":  # the edit hides its size and mtime: the ctime still changes
        edit_line(seg1, 1, "output_sha256", "f" * 64, keep_size_and_mtime=True)
    elif how == "seal_head":
        s = json.load(open(seal1))
        s["head"] = "0" * 64
        open(seal1, "w").write(json.dumps(s))
    elif how == "seal_recomputed":  # a coherent forged seal: its hash recomputed over an edited segment
        edit_line(seg1, 1, "output_sha256", "f" * 64)
        items, raw = receipts._parse_lines(seg1)
        open(seal1, "w").write(json.dumps(led._seal_of(1, items, raw, receipts.GENESIS)))
    elif how == "segment_deleted":
        os.unlink(led.segment_path(2))
        os.unlink(led.seal_path(2))
    elif how == "segment_swapped":  # the active file replaced by a valid-looking chain from scratch
        os.unlink(led.path)
        other = receipts.Ledger(receipts.SYSTEM_RUN_ID)
        other.add("note", None, True)
        open(led.path, "w").write(json.dumps(other.export()[0]) + "\n")
    n_before = len(open(led.path).read().splitlines()) if os.path.exists(led.path) else 0
    out, sent = send_adhoc("c1")
    assert out.startswith(tc.ERROR_MARK) and sent == []  # the tool did not run
    assert sysled().verify()[0] is False
    with pytest.raises(receipts.ReceiptNotPersisted):
        sysled().add("note", None, True)
    n_after = len(open(led.path).read().splitlines()) if os.path.exists(led.path) else 0
    assert n_after == n_before  # nothing appended after the corruption


# ------------------------------------------------------------------ bounded cost per append
def settle(monkeypatch):
    """Let the files written so far leave the 'racy' window (a shorter window, then a real wait past it)."""
    monkeypatch.setattr(receipts, "RACY_NS", 50_000_000)
    time.sleep(0.12)


def test_the_cost_of_an_append_does_not_grow_with_history(data, monkeypatch):
    led = fill(3)
    small = receipts.VERIFY_STATS["records_last_append"]
    fill(200)  # 40 sealed segments
    assert len(led._sealed()) == 40
    # Let every segment written by fill() leave the racy window BEFORE the first check. Otherwise how many segments
    # are still "racily clean" (and so re-verified by the next append, by design) depends on the runner's speed
    # (CI run 50239295511: 14 records). The bound under test is then exact: active segment + the one just sealed.
    settle(monkeypatch)
    led.add("note", None, True)  # a fresh check of every segment
    settle(monkeypatch)
    led.add("note", None, True)
    large = dict(receipts.VERIFY_STATS)
    # the active segment, plus at most one just-sealed segment still in its racy window: not the 200 receipts
    assert large["records_last_append"] <= 2 * receipts.segment_records() and small <= receipts.segment_records()
    one_segment = os.path.getsize(led.segment_path(1))
    assert large["bytes_last_append"] <= 3 * one_segment
    receipts._VERIFIED.clear()  # a fresh process: every segment is verified once, at open
    led.add("note", None, True)
    assert receipts.VERIFY_STATS["records_last_append"] >= 200
    led.add("note", None, True)  # then the cost is bounded again
    assert receipts.VERIFY_STATS["records_last_append"] <= 2 * receipts.segment_records()
    assert led.verify() == (True, None) and len(led.all()) == 207


def test_the_run_journal_is_verified_in_full_on_every_append(data):
    """A run journal is bounded by its run; every append re-verifies all of it (no checkpoint to trust)."""
    rl = receipts.run_ledger("runL")
    for i in range(50):
        rl.add("note", None, True, f"{i}")
    assert receipts.VERIFY_STATS["records_last_append"] == 49
    edit_line(rl.journal.path, 3, "output_sha256", "d" * 64, keep_size_and_mtime=True)
    with pytest.raises(receipts.ReceiptNotPersisted):
        rl.add("note", None, True)
    assert len(rl) == 50


# ------------------------------------------------------------------ retention of run journals
def journal(rid, n=2, age_days=0.0):
    rl = receipts.run_ledger(rid)
    for i in range(n):
        rl.add("note", None, True, f"{i}")
    if age_days:
        t = time.time() - age_days * 86400
        os.utime(rl.journal.path, (t, t))
    return rl


def status_table(table):
    async def status_of(rid):
        return table.get(rid)
    return status_of


def test_retention_deletes_only_old_finished_runs_with_a_matching_stored_copy_and_receipts_it(data):
    done = journal("rDone", age_days=400)
    young = journal("rYoung", age_days=10)
    live = journal("rLive", age_days=400)
    resumable = {s: journal(f"r_{s}", age_days=400) for s in ("failed", "partial", "cancelled", "interrupted",
                                                               "paused_quota", "running", "needs_input")}
    unknown = journal("rUnknown", age_days=400)
    differs = journal("rDiffers", age_days=400)
    table = {"rDone": ("done", done.export()), "rYoung": ("done", young.export()), "rLive": ("done", live.export()),
             "rDiffers": ("done", differs.export()[:1])}
    table.update({f"r_{s}": (s, led.export()) for s, led in resumable.items()})
    r = asyncio.run(receipts.prune_run_journals(status_table(table), live={"rLive"}))
    assert r["deleted"] == ["rDone"] and r["errors"] == []
    assert not os.path.exists(done.journal.path)
    for led in [young, live, unknown, differs, *resumable.values()]:
        assert os.path.exists(led.journal.path) and receipts.RunJournal(led.run_id).load() == led.export()
    assert r["kept"]["rYoung"] == "young" and r["kept"]["rLive"] == "live" and r["kept"]["rUnknown"] == "unknown"
    assert r["kept"]["rDiffers"] == "stored_copy_differs" and r["kept"]["r_failed"] == "status:failed"
    rec = [x for x in sysled().all() if x["kind"] == "retention"]
    assert len(rec) == 1 and rec[0]["facts"]["run_id"] == "rDone" and rec[0]["facts"]["count"] == 2
    assert rec[0]["facts"]["head"] == done.export()[-1]["hash"] and len(rec[0]["facts"]["sha256"]) == 64
    assert sysled().verify() == (True, None)


def test_retention_disabled_or_unreceipted_deletes_nothing(data, monkeypatch):
    done = journal("rD2", age_days=400)
    table = {"rD2": ("done", done.export())}
    r = asyncio.run(receipts.prune_run_journals(status_table(table), days=0))
    assert r["deleted"] == [] and os.path.exists(done.journal.path)

    def no_receipt(*a, **k):
        raise receipts.ReceiptNotPersisted("disk full")
    monkeypatch.setattr(receipts.SystemLedger, "add", no_receipt)
    r = asyncio.run(receipts.prune_run_journals(status_table(table)))
    assert r["deleted"] == [] and os.path.exists(done.journal.path)  # no receipt, no deletion
    assert r["kept"]["rD2"] == "error:ReceiptNotPersisted"


def test_retention_keeps_a_tampered_journal(data):
    done = journal("rT", n=3, age_days=400)
    stored = done.export()
    edit_line(done.journal.path, 0, "ok", False)
    t = time.time() - 400 * 86400
    os.utime(done.journal.path, (t, t))
    r = asyncio.run(receipts.prune_run_journals(status_table({"rT": ("done", stored)})))
    assert r["deleted"] == [] and os.path.exists(done.journal.path) and r["kept"]["rT"] == "error:LedgerBroken"


def test_the_default_policy_is_conservative(monkeypatch):
    monkeypatch.delenv(receipts.RETENTION_ENV, raising=False)
    assert receipts.retention_days() == 365 and receipts.DELETABLE_STATUSES == frozenset({"done"})


def test_a_racy_checkpoint_is_not_trusted(data, monkeypatch):
    """A signature recorded within RACY_NS of the file's ctime is not trusted (a same-tick edit could hide in it)."""
    p = str(data / "f.jsonl")
    open(p, "w").write("x\n")
    sig = receipts._sig(p)
    receipts._VERIFIED[p] = (sig, {"ok": 1}, sig[4] + receipts.RACY_NS - 1)
    assert receipts._trusted(p, sig) is None
    receipts._VERIFIED[p] = (sig, {"ok": 1}, sig[4] + receipts.RACY_NS)
    assert receipts._trusted(p, sig) == {"ok": 1}
    assert receipts._trusted(p, sig[:4] + (sig[4] + 1,)) is None  # any change of the signature: verified again
