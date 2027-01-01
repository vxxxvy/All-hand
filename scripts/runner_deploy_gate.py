#!/usr/bin/env python3
"""The review gate scripts/deploy_runner.sh applies before it deploys a commit of the private runner (AUDIT_24 G-M6).

All-hand-private has no branch protection (GitHub Free), so this script is the control: a commit is deployed only if

1. it is the head or the merge commit of a merged pull request;
2. that pull request carries an APPROVED review, on its final head, from an account other than its author, and that
   reviewer's latest decisive review (APPROVED, CHANGES_REQUESTED or DISMISSED) is still that approval;
3. the latest `test` check run on the commit (by start time, over every suite and re-run) completed with success.

    runner_deploy_gate.py <owner/repo> <commit>

Exit 0 and one line "runner <commit>: PR #n approved by <login> (not the author <login>), CI test success"; otherwise
exit 1 with the reason. It reads GitHub through `gh api` and fails closed on any error or on a page that may be
truncated (100 items). Prints no secret."""
from __future__ import annotations

import json
import re
import subprocess
import sys

PAGE = 100
DECISIVE = ("APPROVED", "CHANGES_REQUESTED", "DISMISSED")
_SHA = re.compile(r"^[0-9a-f]{40}$")
_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


class Refused(Exception):
    pass


def gh_api(path: str):
    r = subprocess.run(["gh", "api", "-H", "Accept: application/vnd.github+json", path],
                       capture_output=True, text=True)
    if r.returncode != 0:
        why = (r.stderr or "").strip().splitlines()[-1:] or [""]
        raise Refused(f"gh api {path.split('?')[0]} failed ({r.returncode}: {why[0][:200]})")
    try:
        return json.loads(r.stdout)
    except ValueError:
        raise Refused(f"gh api {path.split('?')[0]}: not JSON") from None


def _full(items, what: str):
    if not isinstance(items, list):
        raise Refused(f"{what}: unexpected answer")
    if len(items) >= PAGE:
        raise Refused(f"{what}: {len(items)} items, the page may be truncated")
    return items


def approver(pr: dict, reviews: list) -> str | None:
    """The login of a non-author whose latest decisive review approves the PR's final head, or None."""
    author = ((pr.get("user") or {}).get("login") or "").lower()
    head = (pr.get("head") or {}).get("sha")
    latest: dict[str, dict] = {}
    for rv in reviews:  # GitHub lists reviews in submission order; submitted_at breaks no tie it does not already
        login = ((rv.get("user") or {}).get("login") or "")
        if not login or rv.get("state") not in DECISIVE:
            continue
        prev = latest.get(login.lower())
        if prev is None or (rv.get("submitted_at") or "") >= (prev.get("submitted_at") or ""):
            latest[login.lower()] = rv
    for key, rv in sorted(latest.items()):
        if key != author and rv.get("state") == "APPROVED" and head and rv.get("commit_id") == head:
            return rv["user"]["login"]
    return None


def latest_test(runs: list) -> dict | None:
    tests = [r for r in runs if r.get("name") == "test"]
    if not tests:
        return None
    return max(tests, key=lambda r: (r.get("started_at") or "", r.get("id") or 0))


def check(repo: str, commit: str, api=gh_api) -> str:
    if not _REPO.match(repo or ""):
        raise Refused(f"bad repository {repo!r}")
    if not _SHA.match(commit or ""):
        raise Refused(f"bad commit {commit!r} (a full 40-hex sha is needed)")
    pulls = _full(api(f"repos/{repo}/commits/{commit}/pulls?per_page={PAGE}"), "pulls")
    merged = [p for p in pulls if p.get("merged_at")
              and commit in ((p.get("head") or {}).get("sha"), p.get("merge_commit_sha"))]
    if not merged:
        raise Refused(f"runner {commit} is not the head or merge commit of a merged pull request")
    found = None
    for pr in merged:
        who = approver(pr, _full(api(f"repos/{repo}/pulls/{pr['number']}/reviews?per_page={PAGE}"),
                                 f"reviews of #{pr['number']}"))
        if who:
            found = (pr, who)
            break
    if not found:
        nums = ", ".join(f"#{p['number']}" for p in merged)
        raise Refused(f"runner {commit}: no APPROVED review on the final head from an account other than the "
                      f"author ({nums})")
    data = api(f"repos/{repo}/commits/{commit}/check-runs?check_name=test&filter=all&per_page={PAGE}")
    runs = _full((data or {}).get("check_runs") if isinstance(data, dict) else None, "check runs")
    last = latest_test(runs)
    state = "missing" if last is None else (last.get("conclusion") or last.get("status") or "missing")
    if state != "success":
        raise Refused(f"runner CI (test) on {commit}: latest run is '{state}', not success")
    pr, who = found
    return (f"runner {commit}: PR #{pr['number']} approved by {who} (not the author "
            f"{pr['user']['login']}), CI test success (latest of {len(runs)} run(s))")


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print(__doc__.split("\n\n")[2].strip(), file=sys.stderr)
        return 2
    try:
        print(check(argv[1], argv[2]))
        return 0
    except Refused as e:
        print(f"{e}: refusing to deploy", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
