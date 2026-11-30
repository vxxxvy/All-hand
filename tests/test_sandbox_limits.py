"""Sandbox-side per-request limits sent by the exec guard: clamped to the sandbox maximums, and absent fields keep the
historic values (1 GB, 64 processes, 100 MB files, no workspace quota)."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "sandbox_worker"))
import jail  # noqa: E402


def test_defaults_are_the_historic_limits():
    assert jail.run_limits({}) == {"mem_mb": 1024, "nproc": 64, "fsize_mb": 100, "disk_mb": 0, "min_free_mb": 0}


def test_requested_limits_are_clamped():
    lim = jail.run_limits({"mem_mb": 99999, "nproc": 1, "disk_mb": 50, "min_free_mb": 2048})
    assert lim == {"mem_mb": 1024, "nproc": 8, "fsize_mb": 50, "disk_mb": 50, "min_free_mb": 2048}
    assert jail.run_limits({"mem_mb": "x", "nproc": None})["mem_mb"] == 1024
    assert jail.run_limits({}, env_disk_mb=300)["disk_mb"] == 300 and jail.run_limits({"mem_mb": 10})["mem_mb"] == 64


def test_dir_size_counts_blocks_and_stops_early(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "f").write_bytes(b"x" * 300_000)
    with open(tmp_path / "sparse", "wb") as f:  # a sparse file uses no blocks: not charged
        f.truncate(50 * 2**20)
    n = jail.dir_size(str(tmp_path))
    assert 300_000 <= n < 2_000_000
    assert jail.dir_size(str(tmp_path), cap=1) > 1
    many = tmp_path / "many"
    many.mkdir()
    for i in range(100):
        (many / f"e{i}").touch()
    assert jail.dir_size(str(many)) == 100 * jail.ENTRY_BYTES  # empty files still cost inodes


def test_reset_workspace_keeps_the_directory(tmp_path, monkeypatch):
    monkeypatch.setattr(jail, "WORK_ROOT", str(tmp_path))
    ws = tmp_path / "run-x"
    (ws / "d").mkdir(parents=True)
    (ws / "d" / "f").write_text("x")
    (ws / "g").write_text("y")
    jail.reset_workspace("run-x")
    assert ws.is_dir() and list(ws.iterdir()) == []
    assert jail.free_mb(str(tmp_path)) > 0
