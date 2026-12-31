"""Regenerate the «العدد حسب الخطورة» table of ledger/defects.md from ledger/defects.jsonl.

«مُصلح على فرع» has its own column: it is not «مغلق» until the merge to main (review of #641, all-us 2026-12-31).
Usage: python scripts/ledger_tally.py [--check]"""
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
SEV = ["حرج", "عالٍ", "متوسط", "منخفض"]
STATUS = ["مفتوح", "مُصلح على فرع", "مغلق"]
HEAD = "## العدد حسب الخطورة"


def table(rows: list[dict]) -> str:
    other = sorted({r["status"] for r in rows} - set(STATUS))
    cols = STATUS + other
    n = {(s, c): 0 for s in SEV for c in cols}
    for r in rows:
        n[(r["severity"], r["status"])] += 1
    out = [HEAD, "", "| الخطورة | " + " | ".join(cols) + " |", "|---|" + "---|" * len(cols)]
    for s in SEV:
        out.append(f"| {s} | " + " | ".join(str(n[(s, c)]) for c in cols) + " |")
    out.append("| المجموع | " + " | ".join(str(sum(n[(s, c)] for s in SEV)) for c in cols) + " |")
    return "\n".join(out) + "\n"


def render(md: str, rows: list[dict]) -> str:
    return md.split(HEAD)[0] + table(rows)


def main() -> int:
    rows = [json.loads(x) for x in (ROOT / "ledger/defects.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
    p = ROOT / "ledger/defects.md"
    md = p.read_text(encoding="utf-8")
    new = render(md, rows)
    if "--check" in sys.argv:
        return 0 if new == md else 1
    p.write_text(new, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
