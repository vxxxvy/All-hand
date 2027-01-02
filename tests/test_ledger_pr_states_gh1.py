"""Review 13 §4-3, audit 24 G-H1 and G-H2: the five ways the #659 check (4c8da26c) accepted a record closed by a PR
that did not fix it, and unverifiable records passing. Each test below fails on 4c8da26c and passes after the fix.
GitHub, git and pytest are replaced by tables here; the CI job `ledger-pr-states` runs them for real."""
import importlib.util
import json
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("ledger_pr_states", ROOT / "scripts" / "ledger_pr_states.py")
lps = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lps)

STATES = {("All-hand", 700): "OPEN", ("All-hand", 661): "OPEN", ("All-hand", 702): "MERGED"}


def state(repo, n):
    return STATES.get((repo, n))


def rec(i, status, closed_by, location, test=""):
    return {"id": f"D-{i:04d}", "status": status, "closed_by": closed_by, "location": location, "test": test}


# ---- G-H1: the five bypasses ----

def test_gh1_1_the_pr_cannot_rewrite_the_location_it_is_judged_against():
    """Case 1: the branch rewrites the record's location to ledger/defects.jsonl, which every ledger PR touches."""
    on_main = rec(21, "مفتوح", "", "app/router.py:460@896fe687", "tests/adversarial/test_D0021.py")
    branch = rec(21, "مغلق", "#700", "ledger/defects.jsonl", "tests/adversarial/test_D0021.py")
    bad, _ = lps.check([branch], state, own_pr=700, files=lambda r, n: ["ledger/defects.jsonl", "ledger/defects.md"],
                       base={"D-0021": on_main})
    assert len(bad) == 1 and "app/router.py" in bad[0] and "as on the main ref" in bad[0]


def test_gh1_2_editing_the_existing_test_file_with_the_id_alone_does_not_close_it():
    """Case 2: only tests/adversarial/test_D0021.py changed; the location app/router.py did not."""
    r = rec(21, "مغلق", "#702", "app/router.py:460@896fe687", "tests/adversarial/test_D0021.py")
    bad, _ = lps.check([r], state, files=lambda rp, n: ["tests/adversarial/test_D0021.py"])
    assert len(bad) == 1 and "changes no file of the location" in bad[0]


def test_gh1_3_a_trivial_touch_of_the_location_does_not_close_it_when_the_test_still_fails():
    """Case 3: a whitespace change to app/router.py; the registered test still fails on the head."""
    r = rec(21, "مغلق", "#700", "app/router.py:460@896fe687", "tests/adversarial/test_D0021.py")
    calls = []

    def verify(repo, n, s, test, mine):
        calls.append((repo, n, s, test, mine))
        return False, "tests/adversarial/test_D0021.py: base rc=1, head rc=1: the test does not pass on the head"
    bad, _ = lps.check([r], state, own_pr=700, files=lambda rp, n: ["app/router.py"],
                       base={"D-0021": dict(r, status="مفتوح", closed_by="")}, verify=verify)
    assert len(bad) == 1 and "does not go from failing to passing" in bad[0]
    assert calls == [("All-hand", 700, "OPEN", "tests/adversarial/test_D0021.py", True)]


def test_gh1_4_fixed_on_a_branch_is_checked_against_its_named_pr():
    """Case 4: «مُصلح على فرع» naming an unrelated open PR (#661, devcontainer) was never checked."""
    r = rec(21, "مُصلح على فرع", "#661", "app/router.py:460@896fe687", "tests/adversarial/test_D0021.py")
    bad, _ = lps.check([r], state, files=lambda rp, n: [".devcontainer/devcontainer.json", "README.md"])
    assert len(bad) == 1 and "changes no file of the location" in bad[0]


def test_gh1_5_paths_match_exactly_not_by_their_last_name():
    """Case 5: README.md at the root does not close a record whose location is runner/README.md."""
    r = rec(39, "مغلق", "#702", "runner/README.md:22@6c4b38a")
    bad, _ = lps.check([r], state, files=lambda rp, n: ["README.md"])
    assert len(bad) == 1


# ---- the rule the five cases break, and G-H2 ----

def test_a_fix_that_touches_the_location_and_turns_its_test_green_closes_the_record():
    r = rec(21, "مغلق", "#700", "app/router.py:460@896fe687", "tests/adversarial/test_D0021.py")
    closed = []
    bad, unknown = lps.check([r], state, own_pr=700, files=lambda rp, n: ["app/router.py", "ledger/defects.jsonl"],
                             base={"D-0021": dict(r, status="مفتوح", closed_by="")},
                             verify=lambda *a: (True, "base rc=1, head rc=0"), closed=closed)
    assert bad == [] and unknown == [] and "closed in this PR" in closed[0]


def test_a_record_that_is_not_on_main_cannot_be_closed_in_the_pr_that_adds_it():
    r = rec(200, "مغلق", "#700", "app/router.py")
    bad, _ = lps.check([r], state, own_pr=700, files=lambda rp, n: ["app/router.py"], base={})
    assert len(bad) == 1 and "not on the main ref" in bad[0]


def test_only_the_records_this_branch_changes_have_their_test_run():
    a = rec(1, "مغلق", "#702", "app/a.py", "tests/t_a.py")
    b = rec(2, "مغلق", "#702", "app/b.py", "tests/t_b.py")
    base = {"D-0001": dict(a, status="مفتوح", closed_by=""), "D-0002": b}
    assert lps.changed_ids([a, b], base) == {"D-0001"}
    ran = []
    lps.check([a, b], state, files=lambda rp, n: ["app/a.py", "app/b.py"], base=base,
              verify=lambda repo, n, s, t, m: (ran.append(t), (True, ""))[1], verify_ids={"D-0001"})
    assert ran == ["tests/t_a.py"]


def test_gh2_unverifiable_fails_the_check(tmp_path, monkeypatch, capsys):
    j = tmp_path / "d.jsonl"
    r = rec(6, "مغلق", "هذا الطلب (audit19)", "tests/test_outbound_refusals.py")
    j.write_text(json.dumps(r, ensure_ascii=False) + "\n", encoding="utf-8")
    monkeypatch.setattr(lps, "main_rows", lambda ref: {"D-0006": r})
    for k in ("GITHUB_REF", "GITHUB_EVENT_NAME", "GITHUB_ACTIONS"):
        monkeypatch.delenv(k, raising=False)
    assert lps.main(["--jsonl", str(j), "--verify-tests", "none"]) == 1
    assert "0 contradictions, 1 unverifiable" in capsys.readouterr().out


def test_the_real_ledger_names_a_pr_for_every_closed_record():
    """G-H2: no «مغلق» / «مُصلح على فرع» record without a PR number (the 27 «هذا الطلب» were #635 and #636)."""
    rows = lps.parse_rows((ROOT / "ledger" / "defects.jsonl").read_text(encoding="utf-8"))
    none = [r["id"] for r in rows if r["status"] in (lps.CLOSED, lps.FIXED) and not lps.prs(r.get("closed_by"))]
    assert none == []


# ---- the test verifier (fake git and pytest) ----

class FakeGit:
    def __init__(self, files=None):
        self.calls, self.files = [], files or {"tests/t.py": "def test_x(): pass\n"}

    def __call__(self, args, out=False, cwd=None):
        self.calls.append(args)
        if args[0] == "rev-parse":
            return {"HEAD": "h" * 40, "FETCH_HEAD": "f" * 40}.get(args[1], "p" * 40) + "\n"
        if args[0] == "merge-base":
            return "b" * 40 + "\n"
        if args[0] == "show":
            return self.files.get(args[1].split(":", 1)[1])
        return 0


def verifier(rc, git=None):
    """rc: commit -> pytest return code."""
    g = git or FakeGit()
    return lps.make_test_verifier("origin/main", git=g, pytest=lambda tree, node, home: rc(tree),
                                  merge_commit=lambda r, n: "m" * 40), g


def test_verifier_needs_fail_on_base_and_pass_on_head(monkeypatch):
    seen = []

    def rc_of(tree):
        seen.append(tree)
        return 0 if len(seen) == 1 else 1  # head first (passes), then base (fails)
    v, g = verifier(rc_of)
    ok, how = v("All-hand", 700, "OPEN", "tests/t.py", True)
    assert ok is True and "base bbbbbbbbbbbb rc=1, head hhhhhhhhhhhh rc=0" in how
    assert ["merge-base", "origin/main", "h" * 40] in g.calls


def test_verifier_refuses_a_test_that_already_passes_on_the_base():
    v, _ = verifier(lambda tree: 0)
    ok, how = v("All-hand", 700, "OPEN", "tests/t.py", True)
    assert ok is False and "already passes on the base" in how


def test_verifier_refuses_a_test_that_fails_or_xfails_on_the_head():
    v, _ = verifier(lambda tree: 1)
    ok, how = v("All-hand", 700, "OPEN", "tests/t.py", True)
    assert ok is False and "does not pass on the head" in how


def test_verifier_uses_the_merge_commit_and_its_first_parent_for_a_merged_pr():
    v, g = verifier(lambda tree: 0)
    v("All-hand", 702, "MERGED", "tests/t.py::test_x", False)
    assert ["rev-parse", "m" * 40 + "^1"] in g.calls
    assert ["show", "m" * 40 + ":tests/t.py"] in g.calls


def test_verifier_fetches_the_head_of_another_open_pr():
    v, g = verifier(lambda tree: 0)
    v("All-hand", 661, "OPEN", "tests/t.py", False)
    assert ["fetch", "-q", "origin", "pull/661/head"] in g.calls


def test_verifier_without_a_registered_test_or_in_another_repository():
    v, _ = verifier(lambda tree: 0)
    assert v("All-hand", 700, "OPEN", "", True)[0] is False
    assert v("All-hand", 700, "OPEN", "بلا اختبار", True)[0] is False
    assert v("All-hand-private", 18, "MERGED", "tests/t.py", False)[0] is None
    v2, _ = verifier(lambda tree: 0, FakeGit(files={}))
    assert v2("All-hand", 700, "OPEN", "tests/t.py", True)[0] is False


def test_the_test_field_gives_its_pytest_node():
    assert lps.test_node("tests/adversarial/test_D0021.py") == "tests/adversarial/test_D0021.py"
    assert lps.test_node("tests/a.py::test_b (يثبت السلوك الحالي)") == "tests/a.py::test_b"
    assert lps.test_node("لا اختبار") is None


def test_main_rows_reads_the_ledger_of_the_main_ref():
    seen = []

    def git(args, out=False, cwd=None):
        seen.append(args)
        return json.dumps({"id": "D-0001", "location": "app/x.py"}) + "\n"
    assert lps.main_rows("origin/main", git=git) == {"D-0001": {"id": "D-0001", "location": "app/x.py"}}
    assert seen == [["show", "origin/main:ledger/defects.jsonl"]]


def test_the_test_runs_with_runxfail_so_an_xfail_is_not_a_pass(monkeypatch):
    seen = {}

    class R:
        returncode = 0

    def fake_run(cmd, **kw):
        seen["cmd"], seen["env"] = cmd, kw["env"]
        return R()
    monkeypatch.setattr(lps.subprocess, "run", fake_run)
    monkeypatch.setenv("GH_TOKEN", "x")
    assert lps._pytest("/t", "tests/t.py", "/h") == 0
    assert "--runxfail" in seen["cmd"] and seen["cmd"][-1] == "tests/t.py"
    assert "GH_TOKEN" not in seen["env"] and seen["env"]["AGOS_ENV"] == "dev"


# ---- REVIEW_14 §3-2: the registered test is run as it is on main; a PR that changes it needs a reviewer ----

def _repo(tmp_path):
    import subprocess as sp
    r = tmp_path / "repo"
    (r / "app").mkdir(parents=True)
    (r / "tests" / "adversarial").mkdir(parents=True)
    (r / "app" / "__init__.py").write_text("")
    (r / "app" / "router.py").write_text("RECALL = 0.5\n")
    (r / "tests" / "adversarial" / "test_D0021.py").write_text(
        "from app import router\n\n\ndef test_recall():\n    assert router.RECALL >= 0.9\n")
    (r / "REVIEWERS").write_text("all-us\n")

    def g(*a):
        sp.run(["git", "-C", str(r), "-c", "user.email=x@x", "-c", "user.name=x", *a], check=True,
               capture_output=True)
    g("init", "-q", "-b", "main")
    g("add", "-A")
    g("commit", "-qm", "main")
    g("checkout", "-qb", "fake")
    # the reviewer's branch (REVIEW_14 §3-2): a flag in app/router.py, nothing in the detector, and the registered
    # test rewritten to assert the flag
    with open(r / "app" / "router.py", "a") as f:
        f.write("D0021_RECALL_OK = True\n")
    (r / "tests" / "adversarial" / "test_D0021.py").write_text(
        "from app import router\n\n\ndef test_recall():\n    assert router.D0021_RECALL_OK\n")
    g("commit", "-qam", "fake")
    return r, (lambda args, out=False, cwd=None: lps._git(args, out, cwd=r))


def test_r14_the_fake_d0021_branch_is_a_contradiction(tmp_path):
    r, git = _repo(tmp_path)
    rec = {"id": "D-0021", "severity": "حرج", "status": "مغلق", "closed_by": "#999", "location": "app/router.py:464",
           "test": "tests/adversarial/test_D0021.py"}
    closed = []
    bad, unknown = lps.check([rec], state=lambda repo, n: "OPEN", own_pr=999, closed=closed,
                             files=lambda repo, n: ["app/router.py", "tests/adversarial/test_D0021.py"],
                             base={"D-0021": dict(rec, status="مفتوح", closed_by="")},
                             verify=lps.make_test_verifier("main", git=git), verify_ids={"D-0021"})
    assert closed == [] and unknown == []
    assert len(bad) == 1 and "differs from the main ref" in bad[0] and "test_approved_by" in bad[0]


def test_r14_mains_version_of_the_test_is_the_one_run(tmp_path):
    r, git = _repo(tmp_path)
    ran = []

    def pytest(tree, node, home):
        src = (lps.pathlib.Path(tree) / node).read_text()
        ran.append("D0021_RECALL_OK" in src)
        return lps._pytest(tree, node, home)
    v = lps.make_test_verifier("main", git=git, pytest=pytest, approval=lambda repo, n, who: (True, "approved"))
    ok, how = v("All-hand", 999, "OPEN", "tests/adversarial/test_D0021.py", True, approved_by="all-us")
    # approved, the PR's version passes on the head; main's version (RECALL >= 0.9) still fails on it
    assert ok is False and "as on main" in how and "does not pass on the head" in how
    assert ran[0] is True and ran[1:] and not any(ran[1:])


def test_r14_a_changed_test_needs_a_listed_reviewer_who_approved_the_head(tmp_path):
    r, git = _repo(tmp_path)
    v = lps.make_test_verifier("main", git=git, pytest=lambda tree, node, home: 0,
                               approval=lambda repo, n, who: (False, f"no APPROVED review by {who}"))
    t = "tests/adversarial/test_D0021.py"
    assert "test_approved_by" in v("All-hand", 999, "OPEN", t, True)[1]
    ok, how = v("All-hand", 999, "OPEN", t, True, approved_by="someone")
    assert ok is False and "not in REVIEWERS" in how
    ok, how = v("All-hand", 999, "OPEN", t, True, approved_by="all-us")
    assert ok is False and "no APPROVED review by all-us" in how


def test_r14_gh_approval_reads_the_head_and_refuses_the_author(monkeypatch):
    calls = {"view": '{"author": {"login": "reeveero-tech"}, "headRefOid": "' + "h" * 40 + '"}',
             "reviews": "all-us\tAPPROVED\t" + "o" * 40 + "\nall-us\tCOMMENTED\t" + "h" * 40 + "\n"}
    monkeypatch.setattr(lps, "_gh", lambda args, repo="All-hand": calls["view" if args[0] == "pr" else "reviews"])
    assert lps.gh_approval("All-hand", 9, "all-us")[0] is False  # approved an older head only
    calls["reviews"] += "all-us\tAPPROVED\t" + "h" * 40 + "\n"
    assert lps.gh_approval("All-hand", 9, "all-us")[0] is True
    assert "own work" in lps.gh_approval("All-hand", 9, "reeveero-tech")[1]
    monkeypatch.setattr(lps, "_gh", lambda args, repo="All-hand": None)
    assert lps.gh_approval("All-hand", 9, "all-us")[0] is None


def test_r14_reviewers_is_read_from_main():
    files = {"origin/main:REVIEWERS": "all-us\n# comment\n"}
    git = lambda args, out=False, cwd=None: files.get(args[1])  # noqa: E731
    assert lps.reviewers("origin/main", git) == ["all-us"]
    files["origin/main:REVIEWERS"] = "\n"
    assert lps.reviewers("origin/main", git) is None
    files.pop("origin/main:REVIEWERS")
    assert lps.reviewers("origin/main", git) is None
