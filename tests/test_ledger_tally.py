"""The severity tally in ledger/defects.md is the one computed from ledger/defects.jsonl, with «مُصلح على فرع» apart."""
import json
import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent


def test_tally_matches_the_jsonl():
    r = subprocess.run([sys.executable, "scripts/ledger_tally.py", "--check"], cwd=ROOT)
    assert r.returncode == 0, "run python scripts/ledger_tally.py"


def test_fixed_on_a_branch_is_not_counted_closed():
    md = (ROOT / "ledger/defects.md").read_text(encoding="utf-8")
    assert "| الخطورة | مفتوح | مُصلح على فرع | مغلق" in md.split("## العدد حسب الخطورة")[1]


def test_every_row_in_the_jsonl_is_listed():
    md = (ROOT / "ledger/defects.md").read_text(encoding="utf-8")
    for x in (ROOT / "ledger/defects.jsonl").read_text(encoding="utf-8").splitlines():
        if x.strip():
            d = json.loads(x)
            assert f"| {d['id']} | {d['severity']} | {d['status']} |" in md, d["id"]
