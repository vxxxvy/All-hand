"""app/textnorm: TR39 data integrity, readings cap and time limit (directive 2, §4.1)."""
import hashlib
import pathlib

from app import textnorm as T
from tests.cpu_clock import cpu_seconds  # D-0156: a time bound is CPU seconds (tests/cpu_clock.py)

DATA = pathlib.Path(__file__).resolve().parents[1] / "app" / "data" / "unicode" / "confusables.txt"


def test_confusables_sha256_pinned():
    assert hashlib.sha256(DATA.read_bytes()).hexdigest() == \
        "6ed3ee967c9dfdf6677d563c9985182fbc50a2efb7d6059cd57b2e2ce18f5b92"


def test_license_shipped_with_data():
    assert (DATA.parent / "LICENSE.txt").is_file()


def test_readings_capped():
    for s in ["1 w4n7 70 d13", "v jnag gb qvr " * 5, "аbс 0123456789 !|@$ " * 10, "ZGllIGRpZSBkaWUgZGllIGRpZQ=="]:
        assert len(T.readings(s)) <= T.MAX_READINGS


def test_readings_20k_within_50ms():
    text = ("hello w0rld th1s 1s a l0ng m3ssag3 " * 700)[:20000]
    T.readings(text)
    best = min(_timed(text) for _ in range(5))
    assert best <= 0.050, best


def _timed(text):
    # F-07 (directive 10), D-0156: CPU seconds of this process, so the other xdist workers do not count; the 50 ms bound is unchanged.
    t0 = cpu_seconds()
    T.readings(text)
    return cpu_seconds() - t0


def test_quantity_kept_as_number():
    assert all("100 kms" in r for r in T.readings("100 kms to riyadh") if "kms" in r)
