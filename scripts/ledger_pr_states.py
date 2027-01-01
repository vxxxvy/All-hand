"""Audit 22, M-2 (directive P1-4): the ledger must not contradict GitHub. For every record whose closed_by names a
pull request (#N, or <repo>#N for another repository of vxxxvy), read its state with `gh pr view` and fail when
  - the status is «مُصلح على فرع» and the PR is MERGED (it is closed on main: the ledger must say «مغلق»), or CLOSED
    without a merge (the fix is on no branch that will land);
  - the status is «مغلق» and the PR is not MERGED.
A closed_by without a PR number (older records: «هذا الطلب») and a PR this token cannot read are listed as
unverifiable and do not fail the check (they are not proved either way).
Usage: python scripts/ledger_pr_states.py [--jsonl ledger/defects.jsonl]   (needs gh and GH_TOKEN)"""
import argparse
import json
import pathlib
import re
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
OWNER, DEFAULT_REPO = "vxxxvy", "All-hand"
FIXED, CLOSED = "مُصلح على فرع", "مغلق"
REF = re.compile(r"(?:\b([A-Za-z0-9_.-]+)#|(?<![\w#])#)(\d+)\b")


def prs(closed_by) -> list[tuple[str, int]]:
    out = []
    for m in REF.finditer(str(closed_by or "")):
        out.append((m.group(1) or DEFAULT_REPO, int(m.group(2))))
    return out


def gh_state(repo: str, number: int) -> str | None:
    """MERGED, OPEN or CLOSED; None when this token cannot read it."""
    r = subprocess.run(["gh", "pr", "view", str(number), "-R", f"{OWNER}/{repo}", "--json", "state"],
                       capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        return None
    try:
        return str(json.loads(r.stdout).get("state") or "") or None
    except ValueError:
        return None


def check(rows: list[dict], state=gh_state) -> tuple[list[str], list[str]]:
    """(contradictions, unverifiable)."""
    bad, unknown, seen = [], [], {}
    for r in rows:
        st = r.get("status")
        if st not in (FIXED, CLOSED):
            continue
        refs = prs(r.get("closed_by"))
        if not refs:
            unknown.append(f"{r['id']}: {st} closed_by {r.get('closed_by')!r} names no pull request")
            continue
        for repo, n in refs:
            if (repo, n) not in seen:
                seen[(repo, n)] = state(repo, n)
            s = seen[(repo, n)]
            where = f"{r['id']}: {st} closed_by {repo}#{n}"
            if s is None:
                unknown.append(f"{where}: state not readable with this token")
            elif st == FIXED and s == "MERGED":
                bad.append(f"{where} is MERGED: the ledger must say «{CLOSED}» with the merge commit")
            elif st == FIXED and s == "CLOSED":
                bad.append(f"{where} was CLOSED without a merge: the fix is on no branch that will land")
            elif st == CLOSED and s != "MERGED":
                bad.append(f"{where} is {s}: «{CLOSED}» is written only after the merge")
    return bad, unknown


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--jsonl", default=str(ROOT / "ledger" / "defects.jsonl"))
    a = ap.parse_args(argv)
    rows = [json.loads(x) for x in pathlib.Path(a.jsonl).read_text(encoding="utf-8").splitlines() if x.strip()]
    bad, unknown = check(rows)
    for u in unknown:
        print(f"unverifiable: {u}")
    for b in bad:
        print(f"::error::{b}")
    print(f"ledger PR states: {len(rows)} records, {len(bad)} contradictions, {len(unknown)} unverifiable")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
