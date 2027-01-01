"""D-0083 (F-5): OT-16 told the owner "4 commits" carry the leak in refs/pull/*. Counted by hash on 2026-12-30
(ledger/p0_2026-12-30.md): 161 refs/pull heads (PR 476 onward) carry the SSH host, 179 (PR 458 onward) carry any of
the access strings, 753 of the 2236 commits reachable only through refs/pull carry them, and the old main head is
fetchable by id. GitHub Support needs the real numbers. Location: ledger/owner_tasks.md:20@74d3bda7."""
from pathlib import Path

OT = (Path(__file__).resolve().parents[2] / "ledger" / "owner_tasks.md").read_text(encoding="utf-8")


def test_ot16_states_the_counted_numbers():
    line = next(l for l in OT.splitlines() if l.startswith("| OT-16 |"))
    assert "4 commits" not in line
    for n in ("161", "179", "753", "2236", "2352d9e4"):
        assert n in line, n
