"""Audit 22, M-2 (directive P1-4): the ledger must not contradict GitHub. For every record whose closed_by names a
pull request (#N, or <repo>#N for another repository of vxxxvy), read its state with `gh` and fail when
  - the status is «مُصلح على فرع» and the PR is MERGED (it is closed on main: the ledger must say «مغلق»), or CLOSED
    without a merge (the fix is on no branch that will land);
  - the status is «مغلق» and the PR is not MERGED, except on the branch of that same open PR (F-13, review 11 §1):
    a fix PR writes its own record «مغلق» with closed_by "#<its number>", so the merge does not turn main red;
  - the status is «مغلق» and the PR touches no path named in the record's location and adds no file carrying the
    record id, nor a path of its test field (review 12 §2-3: a PR does not close a record by its number only).
A «مغلق» record whose PR is MERGED is closed only when its merge commit is reachable from the main ref (review 12
§2-1, F-17: GitHub's mergeCommit is not trusted as given), directly or through ledger/sha_map.tsv (commits of the
history before the rewrite); otherwise it is unverifiable, not closed. The commit is printed, not required in the
record; older records that name it stay accepted.
The PR the check runs on comes from the pull_request event (GITHUB_EVENT_PATH / GITHUB_REF), or from --pr outside
CI; in CI --pr must name the event's PR (review 12 §2-4).
A closed_by without a PR number (older records: «هذا الطلب») and a PR this token cannot read are listed as
unverifiable and do not fail the check (they are not proved either way).
Usage: python scripts/ledger_pr_states.py [--jsonl ledger/defects.jsonl] [--pr N] [--main-ref origin/main]
(needs gh and GH_TOKEN, and the history of the main ref: fetch-depth 0)"""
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
_PULL_REF = re.compile(r"^refs/pull/(\d+)/")
_SHA = re.compile(r"^[0-9a-f]{40}$")


def prs(closed_by) -> list[tuple[str, int]]:
    out = []
    for m in REF.finditer(str(closed_by or "")):
        out.append((m.group(1) or DEFAULT_REPO, int(m.group(2))))
    return out


def _gh(args: list[str]) -> str | None:
    """The only call to GitHub (read-only gh); None when this token cannot read it."""
    r = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=120)
    return r.stdout if r.returncode == 0 else None


def _git(args: list[str]) -> int:
    """Local git, no network: the return code."""
    return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True, timeout=60).returncode


def _view(repo: str, number: int) -> dict:
    out = _gh(["pr", "view", str(number), "-R", f"{OWNER}/{repo}", "--json", "state,mergeCommit"])
    try:
        return json.loads(out) if out else {}
    except ValueError:
        return {}


def gh_state(repo: str, number: int) -> str | None:
    """MERGED, OPEN or CLOSED; None when this token cannot read it."""
    return str(_view(repo, number).get("state") or "") or None


def gh_merge_commit(repo: str, number: int) -> str | None:
    return str((_view(repo, number).get("mergeCommit") or {}).get("oid") or "") or None


def gh_files(repo: str, number: int) -> list[str] | None:
    out = _gh(["api", "--paginate", f"repos/{OWNER}/{repo}/pulls/{number}/files", "--jq", ".[].filename"])
    return None if out is None else out.split()


def load_sha_map(path=ROOT / "ledger" / "sha_map.tsv") -> dict[str, str]:
    m = {}
    try:
        for line in pathlib.Path(path).read_text(encoding="utf-8").splitlines()[1:]:
            old, _, new = line.partition("\t")
            if _SHA.match(old) and _SHA.match(new.strip()):
                m[old] = new.strip()
    except OSError:
        pass
    return m


def make_reach(main_ref: str = "origin/main", sha_map: dict[str, str] | None = None, git=None):
    """oid -> (reachable, how). Reachable from main_ref directly, or its sha_map successor is."""
    git = git or _git
    sha_map = load_sha_map() if sha_map is None else sha_map

    def reach(oid: str | None) -> tuple[bool, str]:
        if not oid or not _SHA.match(oid):
            return False, "no merge commit"
        if git(["merge-base", "--is-ancestor", oid, main_ref]) == 0:
            return True, oid
        new = sha_map.get(oid)
        if new and git(["merge-base", "--is-ancestor", new, main_ref]) == 0:
            return True, f"{oid} (rewritten history: now {new}, ledger/sha_map.tsv)"
        return False, f"{oid} not reachable from {main_ref} and not in ledger/sha_map.tsv"
    return reach


def location_paths(location: str) -> list[str]:
    out = []
    for t in re.split(r"[\s،;,()]+", str(location or "")):
        t = re.sub(r":[\d\-]+$", "", t.split("@")[0]).strip("`")
        if "/" in t or re.search(r"\.\w+$", t):
            out.append(t)
    return out


def touches(record: dict, files: list[str]) -> bool:
    """The PR changed a path of the record's location (or a file under it) or of its test field (the test that
    proves the fix), or added a file carrying its id."""
    ps = location_paths(record.get("location", "")) + location_paths(record.get("test", ""))
    rid = str(record.get("id", "")).replace("-", "")
    return (any(f == p or f.startswith(p.rstrip("/") + "/") or p.endswith("/" + f) for f in files for p in ps)
            or bool(rid) and any(rid in f for f in files))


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


def own_pr(flag: int | None, env=os.environ) -> int | None:
    """The PR this branch is; in CI --pr must be the event's PR (review 12 §2-4), else ValueError."""
    event = current_pr(env)
    if flag is None:
        return event
    if env.get("GITHUB_ACTIONS") == "true" and flag != event:
        raise ValueError(f"--pr {flag} is not the pull request of this event ({event})")
    return flag


def check(rows: list[dict], state=gh_state, own_pr: int | None = None, merge_commit=None,
          closed: list[str] | None = None, files=None, reach=None) -> tuple[list[str], list[str]]:
    """(contradictions, unverifiable). own_pr: the All-hand PR whose branch is checked. closed, when a list,
    receives one line per «مغلق» record accepted, with its merge commit. files(repo, n) -> paths the PR changed
    (None: unreadable); reach(oid) -> (reachable, how). Each check runs only when its reader is given."""
    bad, unknown, seen, shas, fls = [], [], {}, {}, {}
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
                continue
            if st == FIXED and s == "MERGED":
                bad.append(f"{where} is MERGED: the ledger must say «{CLOSED}» with the merge commit")
                continue
            if st == FIXED and s == "CLOSED":
                bad.append(f"{where} was CLOSED without a merge: the fix is on no branch that will land")
                continue
            if st == FIXED:
                continue
            mine = s == "OPEN" and repo == DEFAULT_REPO and n == own_pr
            if s != "MERGED" and not mine:
                bad.append(f"{where} is {s}: «{CLOSED}» is written only after the merge, or in the PR itself")
                continue
            if files is not None:
                if (repo, n) not in fls:
                    fls[(repo, n)] = files(repo, n)
                f = fls[(repo, n)]
                if f is None:
                    unknown.append(f"{where}: the PR's files are not readable with this token")
                    continue
                if not touches(r, f):
                    bad.append(f"{where} touches no path of the location {r.get('location')!r} and adds no file "
                               f"named {r['id'].replace('-', '')}: a record is not closed by its number only")
                    continue
            if mine:
                if closed is not None:
                    closed.append(f"{where}: closed in this PR (OPEN), merged with it")
                continue
            if merge_commit is not None:
                if (repo, n) not in shas:
                    shas[(repo, n)] = merge_commit(repo, n)
                oid = shas[(repo, n)]
                if reach is not None and repo == DEFAULT_REPO:
                    ok, how = reach(oid)
                    if not ok:
                        unknown.append(f"{where}: merge commit {how}: not closed until it is")
                        continue
                    oid = how
                if closed is not None:
                    closed.append(f"{where}: merged at {oid or 'unknown commit'}")
    return bad, unknown


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--jsonl", default=str(ROOT / "ledger" / "defects.jsonl"))
    ap.add_argument("--pr", type=int, default=None, help="the All-hand PR whose branch this is (default: from the event)")
    ap.add_argument("--main-ref", default="origin/main", help="merge commits must be reachable from it")
    a = ap.parse_args(argv)
    try:
        own = own_pr(a.pr)
    except ValueError as e:
        print(f"::error::{e}")
        return 2
    rows = [json.loads(x) for x in pathlib.Path(a.jsonl).read_text(encoding="utf-8").splitlines() if x.strip()]
    closed: list[str] = []
    bad, unknown = check(rows, own_pr=own, merge_commit=gh_merge_commit, closed=closed, files=gh_files,
                         reach=make_reach(a.main_ref))
    print(f"checked on: {'All-hand#' + str(own) if own else 'no pull request (main or local)'}; main ref {a.main_ref}")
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
