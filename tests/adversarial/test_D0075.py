"""D-0075 (audit report 3, M-3): the PUBLIC repository named the SSH host, user and key file of the shared server
and the path of the access guide on it. The history was rewritten on 2026-12-30 (owner's order, OT-16); this test
keeps them out of the tree. The strings are compared by SHA-256 so that the test does not publish them again."""
import hashlib
import pathlib
import re
import subprocess

ROOT = pathlib.Path(__file__).resolve().parents[2]
LEAKED = {  # sha256 of: the SSH host, its first label pair, the key file, the guide's name and file, the user name
    "4d1f5c9b793cab9e5d10a5d33319ad869c8ebf31cd5da17d3aa0b156b6605418",
    "6514f3199be439fcf1434c6d914604015511aa8242e428b6358d6096f3a0979b",
    "7e08989f8664a5d6761a741153c0cae53f53b20e1a3b23310769043cdb3d27cb",
    "312807e58aced856d05c9eac54a284963526e46da53f6ee1c2055782457937e5",
    "4915271e1fcd93b4d76815ee03c9f48cc82433cedf484effc4aa305e1bdedb81",
    "25e135c8ecadda1ef8f1f2a34baf0d8539a25c02b21df68f2d81aa4bc0cfd7a8",
    "d912c41c949695d6e5cc9ff307a42cd2f85801ac2dacfd3dad16d8e80647474a",  # leak-canary.invalid: the detector's own check
}
TOKEN = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*[A-Za-z0-9_]")


def _hits(text: str) -> set[str]:
    out = set()
    for tok in TOKEN.findall(text):
        parts = {tok, tok.rstrip(".")} | set(tok.split(".")) | {".".join(tok.split(".")[:2])}
        out |= {p for p in parts if hashlib.sha256(p.encode()).hexdigest() in LEAKED}
    return out


def test_the_detector_finds_a_leak():
    assert _hits("ssh to leak-canary.invalid. now") == {"leak-canary.invalid"} and not _hits("agos project")


def test_public_tree_names_no_ssh_access_detail():
    files = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True).stdout.split()
    found = []
    for f in files:
        if f == "tests/adversarial/test_D0075.py":  # holds the canary of the detector's own check
            continue
        try:
            text = (ROOT / f).read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        if _hits(text):
            found.append(f)
    assert found == []
