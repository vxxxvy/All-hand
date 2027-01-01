"""Audit 22, M-2 (directive P1-4): the ledger must not contradict GitHub. For every record whose closed_by names a
pull request (#N, or <repo>#N for another repository of vxxxvy), read its state with `gh pr view` and fail when
  - the status is «مُصلح على فرع» and the PR is MERGED (it is closed on main: the ledger must say «مغلق»), or CLOSED
    without a merge (the fix is on no branch that will land);
  - the status is «مغلق» and the PR is not MERGED, except on the branch of that same open PR (F-13, review 11 §1):
    a fix PR writes its own record «مغلق» with closed_by "#<its number>", so the merge does not turn main red.
    On main a «مغلق» record whose PR is MERGED passes, and the merge commit is read from GitHub and printed
    (it need not be written in the record; older records that name it stay accepted).
The PR the check runs on comes from --pr, or from the pull_request event (GITHUB_EVENT_PATH / GITHUB_REF).
A closed_by without a PR number (older records: «هذا الطلب») and a PR this token cannot read are listed as
unverifiable and do not fail the check (they are not proved either way).
Usage: python scripts/ledger_pr_states.py [--jsonl ledger/defects.jsonl] [--pr N]   (needs gh and GH_TOKEN)"""
import argparse
import json
import os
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


def gh_merge_commit(repo: str, number: int) -> str | None:
    r = subprocess.run(["gh", "pr", "view", str(number), "-R", f"{OWNER}/{repo}", "--json", "mergeCommit"],
                       capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        return None
    try:
        return str((json.loads(r.stdout).get("mergeCommit") or {}).get("oid") or "") or None
    except ValueError:
        return None


_PULL_REF = re.compile(r"^refs/pull/(\d+)/")


def current_pr(env=os.environ) -> int | None:
    """Number of the All-hand PR this check runs on (pull_request event), else None (push to main, local run)."""
    if env.get("GITHUB_EVENT_NAME", "").startswith("pull_request"):
        try:
            n = json.loads(pathlib.Path(env["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))["pull_request"]["number"]
            return int(n)
        except (KeyError, OSError, ValueError, TypeError):
            pass
    m = _PULL_REF.match(env.get("GITHUB_REF", ""))
    return int(m.group(1)) if m else None


def check(rows: list[dict], state=gh_state, own_pr: int | None = None, merge_commit=None,
          closed: list[str] | None = None) -> tuple[list[str], list[str]]:
    """(contradictions, unverifiable). own_pr: the All-hand PR whose branch is checked. closed, when a list,
    receives one line per «مغلق» record whose PR is MERGED, with the merge commit read from GitHub."""
    bad, unknown, seen, shas = [], [], {}, {}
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
            elif st == CLOSED and s == "MERGED":
                if closed is not None and merge_commit is not None:
                    if (repo, n) not in shas:
                        shas[(repo, n)] = merge_commit(repo, n)
                    closed.append(f"{where}: merged at {shas[(repo, n)] or 'unknown commit'}")
            elif st == CLOSED and s == "OPEN" and repo == DEFAULT_REPO and n == own_pr:
                if closed is not None:
                    closed.append(f"{where}: closed in this PR (OPEN), merged with it")
            elif st == CLOSED:
                bad.append(f"{where} is {s}: «{CLOSED}» is written only after the merge, or in the PR itself")
    return bad, unknown


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--jsonl", default=str(ROOT / "ledger" / "defects.jsonl"))
    ap.add_argument("--pr", type=int, default=None, help="the All-hand PR whose branch this is (default: from the event)")
    a = ap.parse_args(argv)
    rows = [json.loads(x) for x in pathlib.Path(a.jsonl).read_text(encoding="utf-8").splitlines() if x.strip()]
    own = a.pr if a.pr is not None else current_pr()
    closed: list[str] = []
    bad, unknown = check(rows, own_pr=own, merge_commit=gh_merge_commit, closed=closed)
    print(f"checked on: {'All-hand#' + str(own) if own else 'no pull request (main or local)'}")
    for c in closed:
        print(f"closed: {c}")
    for u in unknown:
        print(f"unverifiable: {u}")
    for b in bad:
        print(f"::error::{b}")
    print(f"ledger PR states: {len(rows)} records, {len(bad)} contradictions, {len(unknown)} unverifiable")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
