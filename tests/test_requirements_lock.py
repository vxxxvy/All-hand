"""Report 7, M-9: the image installs requirements.lock with --require-hashes; it must match requirements.txt."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _pins(text: str) -> dict[str, str]:
    out = {}
    for line in text.splitlines():
        m = re.match(r"^([A-Za-z0-9_.\-]+)(?:\[[^\]]*\])?==([^\s;\\]+)", line.strip())
        if m:
            out[m.group(1).lower().replace("_", "-")] = m.group(2)
    return out


def test_every_top_level_pin_is_in_the_lock_at_the_same_version():
    top = _pins((ROOT / "requirements.txt").read_text(encoding="utf-8"))
    lock = _pins((ROOT / "requirements.lock").read_text(encoding="utf-8"))
    assert top, "no pins in requirements.txt"
    assert {k: v for k, v in top.items() if lock.get(k) != v} == {}


def test_every_locked_package_has_a_hash():
    blocks = re.split(r"\n(?=[A-Za-z0-9])", (ROOT / "requirements.lock").read_text(encoding="utf-8"))
    pkgs = [b for b in blocks if re.match(r"^[A-Za-z0-9_.\-]+==", b)]
    assert len(pkgs) > 20
    assert [b.split()[0] for b in pkgs if "--hash=sha256:" not in b] == []


def test_the_image_installs_the_lock_with_hashes():
    d = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "--require-hashes" in d and "requirements.lock" in d
    assert "pip install --no-cache-dir -r requirements.txt" not in d
