"""Directive 10, E3 (F-12): sandbox_worker/fetch_pinned.py keeps only bytes matching the pinned SHA-256, tries the
next source on a failure or on other bytes, and fails with every reason when none matches. Offline (fake opener)."""
import hashlib
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("fetch_pinned", ROOT / "sandbox_worker" / "fetch_pinned.py")
fp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fp)

GOOD = b"the release bytes"
PIN = hashlib.sha256(GOOD).hexdigest()
A, B, C = "https://a.example/x.tar.xz", "https://b.example/x.tar.xz", "https://c.example/x.tar.xz"


def opener(table):
    def op(u):
        v = table[u]
        if isinstance(v, Exception):
            raise v
        return v
    return op


def test_the_first_matching_source_wins():
    data, used, reasons = fp.fetch(PIN, [A, B], opener({A: GOOD, B: GOOD}))
    assert (data, used, reasons) == (GOOD, A, [])


def test_a_failing_source_falls_through_to_the_second():
    data, used, reasons = fp.fetch(PIN, [A, B], opener({A: OSError("502 Bad Gateway"), B: GOOD}))
    assert data == GOOD and used == B and "502" in reasons[0]


def test_other_bytes_are_never_kept_and_are_reported():
    data, used, reasons = fp.fetch(PIN, [A, B, C], opener({A: b"tampered", B: OSError("x"), C: GOOD}))
    assert data == GOOD and used == C
    assert f"!= {PIN}" in reasons[0] and A in reasons[0]


def test_no_match_fails_with_every_reason():
    with pytest.raises(SystemExit) as e:
        fp.fetch(PIN, [A, B], opener({A: b"tampered", B: OSError("down")}))
    msg = str(e.value)
    assert "no source served the pinned bytes" in msg and A in msg and B in msg


@pytest.mark.parametrize("pin", ["", "abc", "g" * 64, PIN[:-1]])
def test_a_bad_pin_is_refused(pin):
    with pytest.raises(SystemExit, match="not a SHA-256"):
        fp.fetch(pin, [A], opener({A: GOOD}))


@pytest.mark.parametrize("urls", [[], ["http://a.example/x"], [A, "ftp://b.example/x"]])
def test_sources_must_be_https(urls):
    with pytest.raises(SystemExit, match="https"):
        fp.fetch(PIN, urls, opener({}))


def test_main_writes_only_the_matching_bytes(tmp_path, monkeypatch):
    monkeypatch.setattr(fp.urllib.request, "urlopen", lambda u, timeout: type("R", (), {"read": lambda s: GOOD})())
    out = tmp_path / "x.tar.xz"
    assert fp.main([PIN, str(out), A]) == 0 and out.read_bytes() == GOOD
    monkeypatch.setattr(fp.urllib.request, "urlopen", lambda u, timeout: type("R", (), {"read": lambda s: b"no"})())
    out2 = tmp_path / "y.tar.xz"
    with pytest.raises(SystemExit):
        fp.main([PIN, str(out2), A])
    assert not out2.exists()
