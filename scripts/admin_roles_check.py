#!/usr/bin/env python3
"""R15-1 (REVIEW_15 §3): only the owner holds the admin role on a repository.

GitHub lets any admin edit or disable the rulesets and branch protection that require a reviewer's approval
(GitHub Docs, "Repository roles for an organization"). On 2026-12-30 the executor account disabled ruleset 29704624
three times (docs/security/DECISIONS.md, G7). This check reads `GET /repos/<repo>/collaborators` (which includes
organization owners) and `GET /repos/<repo>/collaborators/<login>/permission` for each account, and fails when:

1. the executor account or the replaced reviewer account holds `admin` (NOT_ADMIN), or
2. more than one account holds `admin` (the owner alone keeps it, REVIEW_15 §5-1).

    admin_roles_check.py [owner/repo ...]        (default: vxxxvy/All-hand)

Exit 0 with one line per repository, or 1 with the reason. Fails closed on any API error or a possibly truncated
page. Reads only; changes no permission (the executor does not change roles, R15-2)."""
from __future__ import annotations

import json
import re
import subprocess
import sys

PAGE = 100
NOT_ADMIN = frozenset({"reeveero-tech", "xuuux-voox"})  # the executor (R15-1) and the account G6 replaced (R15-2)
MAX_ADMINS = 1
_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


class Refused(Exception):
    pass


class NotFound(Refused):
    pass


def gh_api(path: str):
    r = subprocess.run(["gh", "api", "-H", "Accept: application/vnd.github+json", path],
                       capture_output=True, text=True)
    if r.returncode != 0:
        if "HTTP 404" in (r.stderr or ""):
            raise NotFound(f"gh api {path.split('?')[0]}: 404")
        raise Refused(f"gh api {path.split('?')[0]} failed ({r.returncode}: {(r.stderr or '').strip()[:200]})")
    try:
        return json.loads(r.stdout)
    except json.JSONDecodeError:
        raise Refused(f"gh api {path.split('?')[0]}: not JSON") from None


def _is_admin(row: dict) -> bool:
    return ((row.get("role_name") or "").lower() == "admin" or (row.get("permission") or "").lower() == "admin"
            or bool((row.get("permissions") or {}).get("admin")))


def admins(repo: str, api=gh_api) -> list[str]:
    """An account is admin when either source says so: the collaborators list, or
    `GET /repos/<repo>/collaborators/<login>/permission` for every listed account and for every NOT_ADMIN account.
    The second source exists because the list read with the CI token (run 53248084240) did not mark xuuux-voox as
    admin while the same list read by an admin did (role_name admin on all four repositories, 2027-01-02)."""
    if not _REPO.match(repo or ""):
        raise Refused(f"bad repository {repo!r}")
    data = api(f"repos/{repo}/collaborators?affiliation=all&per_page={PAGE}")
    if not isinstance(data, list):
        raise Refused(f"{repo}: collaborators is not a list")
    if len(data) >= PAGE:
        raise Refused(f"{repo}: {len(data)} collaborators on one page, the list may be truncated")
    out, logins = set(), {}
    for c in data:
        login = (c or {}).get("login")
        if not login:
            raise Refused(f"{repo}: a collaborator without a login")
        logins[login.lower()] = login
        if _is_admin(c):
            out.add(login)
    for key in sorted(set(logins) | NOT_ADMIN):
        login = logins.get(key, key)
        try:
            perm = api(f"repos/{repo}/collaborators/{login}/permission")
        except NotFound:
            if key in logins:   # listed but unreadable: fail closed
                raise Refused(f"{repo}: permission of {login} not found although it is a collaborator") from None
            continue            # not a collaborator (removed): not admin
        if not isinstance(perm, dict):
            raise Refused(f"{repo}: permission of {login} is not an object")
        if _is_admin(perm) or _is_admin(perm.get("user") or {}):
            out.add(login)
    return sorted(out, key=str.lower)


def check(repo: str, api=gh_api) -> str:
    found = admins(repo, api)
    bad = [a for a in found if a.lower() in NOT_ADMIN]
    if bad:
        raise Refused(f"{repo}: admin role held by {', '.join(bad)} (must be Write or lower; REVIEW_15 §5-1)"
                      f"; all admins: {', '.join(found)}")
    if len(found) > MAX_ADMINS:
        raise Refused(f"{repo}: {len(found)} accounts hold admin ({', '.join(found)}); the owner alone keeps it")
    if not found:
        raise Refused(f"{repo}: no admin found (the token may not see the owner)")
    return f"{repo}: admin role held only by {found[0]}"


def main(argv: list[str]) -> int:
    repos = argv or ["vxxxvy/All-hand"]
    rc = 0
    for repo in repos:
        try:
            print(check(repo))
        except Refused as e:
            print(f"::error::admin roles: {e}")
            rc = 1
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
