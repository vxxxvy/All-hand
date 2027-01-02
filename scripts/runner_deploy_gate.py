#!/usr/bin/env python3
"""The review gate scripts/deploy_runner.sh applies before it deploys a commit of the private runner (AUDIT_24 G-M6).

All-hand-private has no branch protection (GitHub Free), so this script is the control: a commit is deployed only if

1. it is the head or the merge commit of a merged pull request;
2. that pull request carries an APPROVED review, on its final head, from an account listed in `REVIEWERS` on the
   main branch of vxxxvy/All-hand (read through the API, never from a local checkout) and other than its author, and
   that reviewer's latest decisive review (APPROVED, CHANGES_REQUESTED or DISMISSED) is still that approval. Any
   other account with write access does not count (REVIEW_14 §3-4). The approval's text must also name the head:
   a hex run of at least 8 characters that is a prefix of the head sha. `commit_id` alone is not enough, because
   GitHub moved an approval on #668 to a commit made an hour after it (REVIEW_15 §2, #667 item 2);
3. the latest `test` check run on the commit (by start time, over every suite and re-run) completed with success.

    runner_deploy_gate.py <owner/repo> <commit>

Exit 0 and one line "runner <commit>: PR #n approved by <login> (not the author <login>), CI test success"; otherwise
exit 1 with the reason. It reads GitHub through `gh api` and fails closed on any error or on a page that may be
truncated (100 items), and when REVIEWERS is missing, empty or malformed. Prints no secret."""
from __future__ import annotations

import base64
import json
import re
import subprocess
import sys

PAGE = 100
DECISIVE = ("APPROVED", "CHANGES_REQUESTED", "DISMISSED")
_SHA = re.compile(r"^[0-9a-f]{40}$")
_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_HEX = re.compile(r"(?<![0-9A-Fa-f])[0-9A-Fa-f]{8,40}(?![0-9A-Fa-f])")
_LOGIN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}$")
REVIEWERS_REPO = "vxxxvy/All-hand"  # a constant: the list is not chosen by whoever runs the deploy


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


def parse_reviewers(text: str) -> frozenset[str]:
    """Logins of a REVIEWERS file: one per line, '#' comments and blank lines ignored. Refused if malformed or empty."""
    out = set()
    for n, line in enumerate(text.splitlines(), 1):
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        if not _LOGIN.match(line):
            raise Refused(f"REVIEWERS line {n}: {line[:40]!r} is not a GitHub login")
        out.add(line.lower())
    if not out:
        raise Refused("REVIEWERS lists no reviewer")
    return frozenset(out)


def reviewers(api=None) -> frozenset[str]:
    """REVIEWERS as it is on the main branch of vxxxvy/All-hand."""
    data = (api or gh_api)(f"repos/{REVIEWERS_REPO}/contents/REVIEWERS?ref=main")
    if not isinstance(data, dict) or data.get("encoding") != "base64" or data.get("type") != "file":
        raise Refused(f"REVIEWERS on {REVIEWERS_REPO} main: unexpected answer")
    try:
        text = base64.b64decode(data.get("content") or "", validate=False).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        raise Refused("REVIEWERS: not UTF-8 base64") from None
    return parse_reviewers(text)


def names_head(body: str | None, head: str) -> bool:
    """True if the review text names `head`: a run of 8..40 hex characters that is a prefix of it."""
    return any(head.startswith(m.lower()) for m in _HEX.findall(body or ""))


def approver(pr: dict, reviews: list, allowed: frozenset[str]) -> str | None:
    """The login of a listed non-author whose latest decisive review approves the PR's final head, with that head's
    sha (at least 8 characters) in its text, or None."""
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
        if key != author and key in allowed and rv.get("state") == "APPROVED" and head and rv.get("commit_id") == head \
                and names_head(rv.get("body"), head):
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
    allowed = reviewers(api)
    found = None
    for pr in merged:
        who = approver(pr, _full(api(f"repos/{repo}/pulls/{pr['number']}/reviews?per_page={PAGE}"),
                                 f"reviews of #{pr['number']}"), allowed)
        if who:
            found = (pr, who)
            break
    if not found:
        nums = ", ".join(f"#{p['number']}" for p in merged)
        raise Refused(f"runner {commit}: no APPROVED review on the final head, naming it, from a reviewer listed in "
                      f"REVIEWERS ({', '.join(sorted(allowed))}) other than the author ({nums})")
    data = api(f"repos/{repo}/commits/{commit}/check-runs?check_name=test&filter=all&per_page={PAGE}")
    runs = _full((data or {}).get("check_runs") if isinstance(data, dict) else None, "check runs")
    last = latest_test(runs)
    state = "missing" if last is None else (last.get("conclusion") or last.get("status") or "missing")
    if state != "success":
        raise Refused(f"runner CI (test) on {commit}: latest run is '{state}', not success")
    pr, who = found
    return (f"runner {commit}: PR #{pr['number']} approved by {who} (REVIEWERS, not the author "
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
