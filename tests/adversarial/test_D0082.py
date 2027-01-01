"""D-0082 (F-3): ledger/sha_map.tsv, written from one filter-repo pass, pointed 654 of 2043 rows at commits that do
not exist, the main head among them (2352d9e4 -> 03142b28; the real one is 7af4686d). Rebuilt from the objects by
scripts/rebuild_sha_map.py. Every new id must exist, and the ledger's own locations must resolve.
Location: ledger/sha_map.tsv@74d3bda7."""
import json
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _full_history():
    return subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--is-shallow-repository"],
                          capture_output=True, text=True).stdout.strip() == "false"


def _missing(ids):
    p = subprocess.run(["git", "-C", str(ROOT), "cat-file", "--batch-check"], input="\n".join(ids) + "\n",
                       capture_output=True, text=True).stdout
    return [l.split()[0] for l in p.splitlines() if l.endswith(" missing")]


def test_every_new_id_in_sha_map_exists():
    if not _full_history():
        pytest.skip("no full git history")
    rows = [l.split("\t") for l in (ROOT / "ledger" / "sha_map.tsv").read_text().splitlines()[1:]]
    assert len(rows) == 2043
    assert _missing([n for _, n in rows]) == []
    assert dict(rows)["2352d9e4e2655a864997aa0ad458836df2bab82b"] == "7af4686dbc17a2d46d6b40d18159f77ed90bbcad"


def test_every_public_ledger_location_names_an_existing_commit():
    if not _full_history():
        pytest.skip("no full git history")
    ids = []
    for line in (ROOT / "ledger" / "defects.jsonl").read_text(encoding="utf-8").splitlines():
        loc = json.loads(line)["location"]
        if "(All-hand-private)" not in loc:
            ids += [f"{m}^{{commit}}" for m in re.findall(r"@([0-9a-f]{7,40})", loc)]
    assert ids and _missing(ids) == []
