"""D-0033 (audit 2026-12-29, M-6, drift D-9): docs/PRIVATE_RUNNER.md said seccomp «allows only AF_UNIX sockets»,
while the runner contract denies socket/bind/listen/connect/accept for every family, AF_UNIX included (report 7)."""
from pathlib import Path

DOC = (Path(__file__).resolve().parents[2] / "docs" / "PRIVATE_RUNNER.md").read_text(encoding="utf-8")


def _row(name):
    return next(line for line in DOC.splitlines() if line.startswith(f"| {name} |"))


def test_network_row_matches_the_contract():
    net = _row("Network")
    assert "allows only AF_UNIX" not in net
    assert "`AF_UNIX` included" in net and "socketpair" in net


def test_identity_row_states_the_guard_the_locked_tmp_and_the_residual_channels():
    ident = _row("Identity")
    assert "private `/tmp` directory" not in ident            # the shared 1777 /tmp the audit found (H-3)
    assert "guard directory" in ident and "0711" in ident
    assert "cmdline" in ident and "timing" in ident              # D-0041 stated where the reader looks
