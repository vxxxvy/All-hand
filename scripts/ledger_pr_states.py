"""Audit 22, M-2 (directive P1-4): the ledger must not contradict GitHub. For every record whose closed_by names a
pull request (#N, or <repo>#N for another repository of vxxxvy), read its state with `gh` and fail when
  - the status is «مُصلح على فرع» and the PR is MERGED (it is closed on main: the ledger must say «مغلق»), or CLOSED
    without a merge (the fix is on no branch that will land);
  - the status is «مغلق» and the PR is not MERGED, except on the branch of that same open PR (F-13, review 11 §1);
  - the status is «مغلق» or «مُصلح على فرع» and the PR does not change a file of the record's location, where the
    location is read from the main ref, not from the branch (review 13 §3/§4-3, G-H1): a PR cannot rewrite the
    location it is judged against, and neither the ledger, nor the test file, nor a file that carries the record id
    counts. Paths match exactly (a directory location ends with "/"); no suffix matching.
A record whose status or closed_by differs from the main ref (it is being closed or fixed in this PR) must also have
its registered test (field `test`, read from the main ref) go from failing to passing: the test file as it is on the
main ref (REVIEW_14 §3-2) is run with --runxfail against the PR's base and against its head; it must not pass on the
base and must pass on the head. A PR that changes (or adds) that file closes the record only with the field
test_approved_by: a reviewer of REVIEWERS on the main ref, not the PR's author, who approved the PR's head. --verify-tests all runs this for every record, not only the changed ones.
A «مغلق» record whose PR is MERGED is closed only when its merge commit is reachable from the main ref (review 12
§2-1, F-17), directly or through ledger/sha_map.tsv (commits of the history before the rewrite).
The PR the check runs on comes from the pull_request event (GITHUB_EVENT_PATH / GITHUB_REF), or from --pr outside
CI; in CI --pr must name the event's PR (review 12 §2-4).
Unverifiable records (closed_by without a PR number, a PR this token cannot read, a merge commit not on main) FAIL
the check (review 13 §4-3, G-H2; K3 is «0 unverifiable»). Other repositories of vxxxvy are read with
LEDGER_READ_TOKEN when it is set (read-only), else with GH_TOKEN.
Usage: python scripts/ledger_pr_states.py [--jsonl ledger/defects.jsonl] [--pr N] [--main-ref origin/main]
       [--verify-tests changed|all|none]
(needs gh and GH_TOKEN, the history of the main ref (fetch-depth 0), and the test dependencies to run tests)"""
import argparse
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
OWNER, DEFAULT_REPO = "vxxxvy", "All-hand"
FIXED, CLOSED = "مُصلح على فرع", "مغلق"
LEDGER = "ledger/defects.jsonl"
REF = re.compile(r"(?:\b([A-Za-z0-9_.-]+)#|(?<![\w#])#)(\d+)\b")
_PULL_REF = re.compile(r"^refs/pull/(\d+)/")
_SHA = re.compile(r"^[0-9a-f]{40}$")


def prs(closed_by) -> list[tuple[str, int]]:
    out = []
    for m in REF.finditer(str(closed_by or "")):
        out.append((m.group(1) or DEFAULT_REPO, int(m.group(2))))
    return out


def _gh(args: list[str], repo: str = DEFAULT_REPO) -> str | None:
    """The only call to GitHub through gh (read-only); None when this token cannot read it."""
    env = dict(os.environ)
    if repo != DEFAULT_REPO and env.get("LEDGER_READ_TOKEN"):
        env["GH_TOKEN"] = env["LEDGER_READ_TOKEN"]
    r = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=120, env=env)
    return r.stdout if r.returncode == 0 else None


def _git(args: list[str], out: bool = False, cwd=None):
    """Local git (fetch of pull/N/head is its only network use): the return code, or stdout (None on failure)."""
    r = subprocess.run(["git", "-C", str(cwd or ROOT), *args], capture_output=True, text=True, timeout=600)
    if out:
        return r.stdout if r.returncode == 0 else None
    return r.returncode


def _pytest(tree: str, node: str, home: str) -> int:
    """One registered test, run locally in a worktree (no network: GH_TOKEN and LEDGER_READ_TOKEN removed)."""
    env = {k: v for k, v in os.environ.items() if k not in ("GH_TOKEN", "LEDGER_READ_TOKEN", "GITHUB_TOKEN")}
    env.update(HOME=home, AGOS_ENV="dev", PYTHONPATH=tree)
    return subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--runxfail", "-o",
                           "addopts=", node], cwd=tree, env=env, capture_output=True, text=True,
                          timeout=900).returncode


def _view(repo: str, number: int) -> dict:
    out = _gh(["pr", "view", str(number), "-R", f"{OWNER}/{repo}", "--json", "state,mergeCommit,headRefOid"], repo)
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
    out = _gh(["api", "--paginate", f"repos/{OWNER}/{repo}/pulls/{number}/files", "--jq", ".[].filename"], repo)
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


def parse_rows(text: str) -> list[dict]:
    return [json.loads(x) for x in str(text or "").splitlines() if x.strip()]


def main_rows(main_ref: str = "origin/main", git=None) -> dict[str, dict] | None:
    """id -> record as it is on the main ref (review 13 §4-3): the location and the test a PR is judged against."""
    txt = (git or _git)(["show", f"{main_ref}:{LEDGER}"], True)
    return None if txt is None else {r["id"]: r for r in parse_rows(txt)}


def location_paths(location: str) -> list[str]:
    out = []
    for t in re.split(r"[\s،;,()]+", str(location or "")):
        t = re.sub(r":[\d\-]+$", "", t.split("@")[0]).strip("`")
        if "/" in t or re.search(r"\.\w+$", t):
            out.append(t)
    return out


def touches(record: dict, files: list[str]) -> bool:
    """The PR changed a file of the record's location: the same path, or a file under a location that is a directory
    (ends with "/"). Nothing else counts: not the test field, not a file carrying the id (review 13 §4-3)."""
    ps = location_paths(record.get("location", ""))
    return any(f == p or (p.endswith("/") and f.startswith(p)) for f in files for p in ps)


def test_node(test: str) -> str | None:
    """The pytest node of the test field: its first token ("path.py" or "path.py::name"), else None."""
    t = str(test or "").split()
    return t[0] if t and t[0].split("::")[0].endswith(".py") else None


def reviewers(main_ref: str = "origin/main", git=None) -> list[str] | None:
    """The approved reviewers: REVIEWERS on the main ref (REVIEW_14 §3-4), one login per line, "#" comments. None when
    it is missing or empty (nobody can approve a changed test then)."""
    txt = (git or _git)(["show", f"{main_ref}:REVIEWERS"], True)
    if txt is None:
        return None
    out = [x.split("#")[0].strip() for x in txt.splitlines()]
    out = [x for x in out if x]
    return out if out and all(re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})", x) for x in out) else None


def gh_approval(repo: str, n: int, login: str) -> tuple[bool | None, str]:
    """Did `login` approve the PR's current head (review state APPROVED, commit_id = headRefOid), and is it not the
    PR's author? None when GitHub is not readable."""
    out = _gh(["pr", "view", str(n), "-R", f"{OWNER}/{repo}", "--json", "author,headRefOid"], repo)
    revs = _gh(["api", "--paginate", f"repos/{OWNER}/{repo}/pulls/{n}/reviews", "--jq",
                '.[] | [.user.login, .state, .commit_id] | @tsv'], repo)
    try:
        pr = json.loads(out) if out else None
    except ValueError:
        pr = None
    if pr is None or revs is None:
        return None, f"the reviews of {repo}#{n} are not readable with this token"
    head, author = pr.get("headRefOid", ""), (pr.get("author") or {}).get("login", "")
    if login == author:
        return False, f"{login} is the author of {repo}#{n}: no account approves its own work"
    for line in revs.splitlines():
        who, state, commit = (line.split("\t") + ["", "", ""])[:3]
        if who == login and state == "APPROVED" and commit == head:
            return True, f"approved by {login} at the head {head[:12]}"
    return False, f"no APPROVED review by {login} on the head {head[:12]} of {repo}#{n}"


def make_test_verifier(main_ref: str = "origin/main", git=None, pytest=None, merge_commit=None, approval=None):
    """(repo, n, state, test, mine[, approved_by]) -> (True | False | None, how). None: it cannot be run here.
    True: the registered test file as it is on the main ref (REVIEW_14 §3-2: a PR cannot rewrite the test that judges
    it) fails on the PR's base and passes on its head, with --runxfail. When the PR's head changes that file (or adds
    it: not on main), its own version must pass on the head too, and the close needs the record's field
    test_approved_by: a login of REVIEWERS on the main ref, not the PR's author, with an APPROVED review on the
    PR's head (approval(repo, n, login) -> (ok | None, how))."""
    git, pytest, merge_commit = git or _git, pytest or _pytest, merge_commit or gh_merge_commit
    approval = approval or gh_approval

    def commits(repo: str, n: int, state: str, mine: bool) -> tuple[str, str] | None:
        if mine:
            head = git(["rev-parse", "HEAD"], True)
        elif state == "OPEN":
            if git(["fetch", "-q", "origin", f"pull/{n}/head"]) != 0:
                return None
            head = git(["rev-parse", "FETCH_HEAD"], True)
        else:
            head = merge_commit(repo, n) or ""
            if head and git(["cat-file", "-e", head + "^{commit}"]) != 0:
                head = load_sha_map().get(head, "")
        head = (head or "").strip()
        if not head:
            return None
        if state == "MERGED" and not mine:
            base = git(["rev-parse", head + "^1"], True)
        else:
            base = git(["merge-base", main_ref, head], True)
        base = (base or "").strip()
        return (base, head) if base else None

    def run(commit: str, node: str, src: str) -> int:
        with tempfile.TemporaryDirectory() as d:
            tree = os.path.join(d, "t")
            if git(["worktree", "add", "-q", "--detach", tree, commit]) != 0:
                return -1
            try:
                p = pathlib.Path(tree) / node.split("::")[0]
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(src, encoding="utf-8")
                os.makedirs(os.path.join(d, "home"), exist_ok=True)
                return pytest(tree, node, os.path.join(d, "home"))
            finally:
                git(["worktree", "remove", "--force", tree])
                shutil.rmtree(tree, ignore_errors=True)

    def verify(repo: str, n: int, state: str, test: str, mine: bool,
               approved_by: str | None = None) -> tuple[bool | None, str]:
        if repo != DEFAULT_REPO:
            return None, f"the test of {repo}#{n} is not run from this repository"
        node = test_node(test)
        if not node:
            return False, f"no registered test (field test {test!r})"
        c = commits(repo, n, state, mine)
        if c is None:
            return None, f"the base and head of {repo}#{n} are not readable here"
        base, head = c
        path = node.split("::")[0]
        src = git(["show", f"{head}:{path}"], True)
        if src is None:
            return False, f"{node} is not in the head {head[:12]}"
        main_src = git(["show", f"{main_ref}:{path}"], True)
        changed = main_src != src
        note = ""
        if changed:
            who = (approved_by or "").strip()
            what = "is not on the main ref" if main_src is None else "differs from the main ref"
            if not who:
                return False, (f"{path} {what}: this PR changes the registered test, so the close needs the field "
                               f"test_approved_by and that reviewer's approval on the head (REVIEW_14 §3-2)")
            listed = reviewers(main_ref, git)
            if listed is None:
                return None, "REVIEWERS is not readable on the main ref: a changed test cannot be approved"
            if who not in listed:
                return False, f"test_approved_by {who!r} is not in REVIEWERS on the main ref ({', '.join(listed)})"
            ok, why = approval(repo, n, who)
            if ok is not True:
                return ok, f"{path} {what}: {why}"
            rhc = run(head, node, src)
            if rhc != 0:
                return False, f"{node} (the PR's version): head {head[:12]} rc={rhc}: it does not pass on the head"
            note = f"; the PR's version of the test passes on the head, {why}"
        if main_src is None:
            return True, f"{node}: new test, head {head[:12]} rc=0" + note
        rh, rb = run(head, node, main_src), run(base, node, main_src)
        how = f"{node} (as on {main_ref}): base {base[:12]} rc={rb}, head {head[:12]} rc={rh}"
        if rh != 0:
            return False, how + ": the test does not pass on the head"
        if rb == 0:
            return False, how + ": the test already passes on the base, so this PR did not fix it"
        return True, how + note
    return verify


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


def changed_ids(rows: list[dict], base: dict[str, dict]) -> set[str]:
    """Records whose status or closed_by is not what the main ref says: the ones this branch closes or fixes."""
    return {r["id"] for r in rows if r.get("id") not in base
            or (base[r["id"]].get("status"), base[r["id"]].get("closed_by")) != (r.get("status"), r.get("closed_by"))}


def check(rows: list[dict], state=gh_state, own_pr: int | None = None, merge_commit=None,
          closed: list[str] | None = None, files=None, reach=None, base: dict[str, dict] | None = None,
          verify=None, verify_ids: set[str] | None = None) -> tuple[list[str], list[str]]:
    """(contradictions, unverifiable). own_pr: the All-hand PR whose branch is checked. closed, when a list,
    receives one line per «مغلق» record accepted. files(repo, n) -> paths the PR changed (None: unreadable);
    reach(oid) -> (reachable, how); base: id -> record on the main ref (its location and test are used, not the
    branch's); verify(repo, n, state, test, mine) -> (ok | None, how), run for the ids in verify_ids (all: None)."""
    bad, unknown, seen, shas, fls = [], [], {}, {}, {}
    for r in rows:
        st = r.get("status")
        if st not in (FIXED, CLOSED):
            continue
        if base is not None and r.get("id") not in base:
            bad.append(f"{r['id']}: {st} but the record is not on the main ref: a record is opened on main before a PR "
                       f"closes or fixes it (its location is read from main)")
            continue
        judged = base[r["id"]] if base is not None else r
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
            mine = s == "OPEN" and repo == DEFAULT_REPO and n == own_pr
            if st == CLOSED and s != "MERGED" and not mine:
                bad.append(f"{where} is {s}: «{CLOSED}» is written only after the merge, or in the PR itself")
                continue
            if files is not None:
                if (repo, n) not in fls:
                    fls[(repo, n)] = files(repo, n)
                f = fls[(repo, n)]
                if f is None:
                    unknown.append(f"{where}: the PR's files are not readable with this token")
                    continue
                if not touches(judged, f):
                    bad.append(f"{where} changes no file of the location {judged.get('location')!r} (as on the main "
                               f"ref): a record is not closed by its number, its ledger line or its test alone")
                    continue
            if verify is not None and (verify_ids is None or r["id"] in verify_ids):
                kw = {"approved_by": r["test_approved_by"]} if r.get("test_approved_by") else {}
                ok, how = verify(repo, n, s, judged.get("test", ""), mine, **kw)
                if ok is None:
                    unknown.append(f"{where}: registered test not verified: {how}")
                    continue
                if not ok:
                    bad.append(f"{where}: registered test does not go from failing to passing: {how}")
                    continue
            if st == FIXED:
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
    ap.add_argument("--jsonl", default=str(ROOT / LEDGER))
    ap.add_argument("--pr", type=int, default=None, help="the All-hand PR whose branch this is (default: from the event)")
    ap.add_argument("--main-ref", default="origin/main", help="locations and tests are read from it; merge commits "
                                                              "must be reachable from it")
    ap.add_argument("--verify-tests", choices=("changed", "all", "none"), default="changed")
    a = ap.parse_args(argv)
    try:
        own = own_pr(a.pr)
    except ValueError as e:
        print(f"::error::{e}")
        return 2
    rows = parse_rows(pathlib.Path(a.jsonl).read_text(encoding="utf-8"))
    base = main_rows(a.main_ref)
    if base is None:
        print(f"::error::{LEDGER} is not readable at {a.main_ref}: fetch the main ref (fetch-depth 0)")
        return 2
    ids = None if a.verify_tests == "all" else changed_ids(rows, base)
    verify = None if a.verify_tests == "none" else make_test_verifier(a.main_ref)
    closed: list[str] = []
    bad, unknown = check(rows, own_pr=own, merge_commit=gh_merge_commit, closed=closed, files=gh_files,
                         reach=make_reach(a.main_ref), base=base, verify=verify, verify_ids=ids)
    print(f"checked on: {'All-hand#' + str(own) if own else 'no pull request (main or local)'}; main ref {a.main_ref}; "
          f"tests verified: {a.verify_tests} ({'all' if ids is None else len(ids)} records)")
    for c in closed:
        print(f"closed: {c}")
    for u in unknown:
        print(f"::error::unverifiable: {u}")
    for b in bad:
        print(f"::error::{b}")
    print(f"ledger PR states: {len(rows)} records, {len(bad)} contradictions, {len(unknown)} unverifiable")
    return 1 if bad or unknown else 0


if __name__ == "__main__":
    sys.exit(main())
