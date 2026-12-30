"""D-0075 (audit report 3, M-3): the PUBLIC repository named the SSH host, user and key file of the shared server
and the path of the access guide on it."""
import pathlib
import subprocess

ROOT = pathlib.Path(__file__).resolve().parents[2]
LEAKS = ("[مضيف SSH محجوب]", "[مفتاح محجوب]", "[دليل الوصول]", "بالمستخدم `[محجوب]`")


def test_public_tree_names_no_ssh_access_detail():
    files = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True).stdout.split()
    hits = []
    for f in files:
        if f.startswith("tests/adversarial/test_D0075"):
            continue
        p = ROOT / f
        try:
            text = p.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        hits += [f"{f}: {leak}" for leak in LEAKS if leak in text]
    assert hits == []
