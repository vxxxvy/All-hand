"""F-13 (review 11 §1): a fix PR writes its record «مغلق» with closed_by "#<its number>", so merging it does not
turn ledger-pr-states red on main. GitHub is replaced by tables here."""
import importlib.util
import json
import pathlib

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("ledger_pr_states", ROOT / "scripts" / "ledger_pr_states.py")
lps = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lps)

STATES = {("All-hand", 700): "OPEN", ("All-hand", 701): "OPEN", ("All-hand", 702): "MERGED",
          ("All-hand", 703): "CLOSED", ("All-hand-private", 700): "OPEN"}
SHAS = {("All-hand", 702): "abc1234def"}


def state(repo, n):
    return STATES.get((repo, n))


def sha(repo, n):
    return SHAS.get((repo, n))


def row(status, closed_by, i=1):
    return {"id": f"D-{i:04d}", "status": status, "closed_by": closed_by}


def test_1_closed_by_the_open_pr_itself_passes_on_its_branch():
    closed = []
    bad, unknown = lps.check([row("مغلق", "#700")], state, own_pr=700, merge_commit=sha, closed=closed)
    assert bad == [] and unknown == []
    assert "closed in this PR" in closed[0]


def test_2_closed_by_a_merged_pr_passes_on_main_and_the_merge_commit_is_printed():
    closed = []
    bad, _ = lps.check([row("مغلق", "#702")], state, own_pr=None, merge_commit=sha, closed=closed)
    assert bad == []
    assert closed == ["D-0001: مغلق closed_by All-hand#702: merged at abc1234def"]


def test_2b_older_records_that_name_the_sha_stay_accepted():
    bad, _ = lps.check([row("مغلق", "#702 (abc1234d)")], state, own_pr=None)
    assert bad == []


def test_3_closed_by_another_open_pr_fails_on_main_and_on_a_different_pr():
    for own in (None, 701):
        bad, _ = lps.check([row("مغلق", "#700")], state, own_pr=own)
        assert len(bad) == 1 and "is OPEN" in bad[0], own


def test_3b_same_number_in_another_repository_is_not_this_pr():
    bad, _ = lps.check([row("مغلق", "All-hand-private#700")], state, own_pr=700)
    assert len(bad) == 1


def test_4_closed_by_a_pr_closed_without_merge_fails_even_on_its_own_branch():
    for own in (None, 703):
        bad, _ = lps.check([row("مغلق", "#703")], state, own_pr=own)
        assert len(bad) == 1 and "is CLOSED" in bad[0], own


def test_merging_a_fix_pr_keeps_main_green():
    """The record a fix PR wrote on its branch is consistent before the merge and after it."""
    rec = [row("مغلق", "#700")]
    assert lps.check(rec, state, own_pr=700)[0] == []
    after = {**STATES, ("All-hand", 700): "MERGED"}
    assert lps.check(rec, lambda r, n: after.get((r, n)), own_pr=None)[0] == []


def test_current_pr_from_the_event_and_from_the_ref(tmp_path):
    ev = tmp_path / "event.json"
    ev.write_text(json.dumps({"pull_request": {"number": 700}}), encoding="utf-8")
    assert lps.current_pr({"GITHUB_EVENT_NAME": "pull_request", "GITHUB_EVENT_PATH": str(ev)}) == 700
    assert lps.current_pr({"GITHUB_REF": "refs/pull/701/merge"}) == 701
    assert lps.current_pr({"GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/heads/main"}) is None
    assert lps.current_pr({}) is None


def test_main_reads_the_pr_from_the_flag_outside_ci(tmp_path, monkeypatch, capsys):
    j = tmp_path / "d.jsonl"
    rec = dict(row("مغلق", "#700"), location="app/x.py", test="tests/adversarial/test_D0001.py")
    j.write_text(json.dumps(rec, ensure_ascii=False) + "\n", encoding="utf-8")
    monkeypatch.setattr(lps, "gh_state", state)
    monkeypatch.setattr(lps, "gh_merge_commit", sha)
    monkeypatch.setattr(lps, "gh_files", lambda r, n: ["app/x.py"])
    monkeypatch.setattr(lps, "main_rows", lambda ref: {"D-0001": dict(rec, status="مفتوح", closed_by="")})
    monkeypatch.setattr(lps, "make_test_verifier", lambda ref: lambda *a: (True, "fake"))
    monkeypatch.setattr(lps, "make_reach", lambda ref: lambda oid: (True, oid))
    monkeypatch.setattr(lps.check, "__defaults__", (state,) + lps.check.__defaults__[1:])
    for k in ("GITHUB_REF", "GITHUB_EVENT_NAME", "GITHUB_ACTIONS"):
        monkeypatch.delenv(k, raising=False)
    assert lps.main(["--jsonl", str(j), "--pr", "700"]) == 0
    assert lps.main(["--jsonl", str(j)]) == 1
    assert "checked on: no pull request" in capsys.readouterr().out


# ---- review 12 §2 (F-17) ----
OLD, NEW, GONE = "d1880d44c48ac6ea20f066d052c5b1ef6e189c8a", "dab6e3a86be816ccee26a2271b335cffb7cbaecd", "1" * 40
ON_MAIN = {NEW, "abc1234def" + "0" * 30}


def fake_git(args):
    assert args[:2] == ["merge-base", "--is-ancestor"] and args[3] == "origin/main"
    return 0 if args[2] in ON_MAIN else 1


def test_r12_1_unreachable_merge_commit_is_unverifiable_not_closed():
    reach = lps.make_reach(sha_map={}, git=fake_git)
    closed = []
    bad, unknown = lps.check([row("مغلق", "#702")], state, merge_commit=lambda r, n: GONE, closed=closed, reach=reach)
    assert bad == [] and closed == []
    assert len(unknown) == 1 and "not reachable" in unknown[0] and "not closed" in unknown[0]


def test_r12_1_old_commit_found_through_sha_map_is_closed():
    reach = lps.make_reach(sha_map={OLD: NEW}, git=fake_git)
    closed = []
    bad, unknown = lps.check([row("مغلق", "#702")], state, merge_commit=lambda r, n: OLD, closed=closed, reach=reach)
    assert bad == [] and unknown == []
    assert "rewritten history: now " + NEW in closed[0]


def test_r12_1_reachable_merge_commit_is_closed_and_the_real_sha_map_has_the_audit_example():
    reach = lps.make_reach(sha_map={}, git=fake_git)
    closed = []
    lps.check([row("مغلق", "#702")], state, merge_commit=lambda r, n: "abc1234def" + "0" * 30, closed=closed,
              reach=reach)
    assert closed and "merged at abc1234def" in closed[0]
    assert lps.load_sha_map().get(OLD) == NEW  # audit 23 A-H2: d1880d44 is only in ledger/sha_map.tsv


def test_r12_1_no_merge_commit_is_unverifiable():
    reach = lps.make_reach(sha_map={}, git=fake_git)
    _, unknown = lps.check([row("مغلق", "#702")], state, merge_commit=lambda r, n: None, reach=reach)
    assert unknown and "no merge commit" in unknown[0]


def _loc(status, closed_by, location, i=1):
    return {"id": f"D-{i:04d}", "status": status, "closed_by": closed_by, "location": location}


def test_r12_3_a_pr_that_touches_nothing_of_the_record_does_not_close_it():
    rec = [_loc("مغلق", "#700", "app/router.py:460@896fe687")]
    bad, _ = lps.check(rec, state, own_pr=700, files=lambda r, n: ["ledger/defects.jsonl", "ledger/defects.md"])
    assert len(bad) == 1 and "a record is not closed by its number" in bad[0]
    bad, _ = lps.check(rec, state, own_pr=None, files=lambda r, n: ["README.md"])  # #700 is OPEN: other reason
    assert len(bad) == 1


def test_r12_3_touching_the_location_closes_it_the_test_or_the_id_alone_does_not():
    """review 13 §4-3 (G-H1): only a file of the location counts, with an exact path."""
    rec = [_loc("مغلق", "#702", "app/router.py:460@896fe687")]
    assert lps.check(rec, state, files=lambda r, n: ["app/router.py"])[0] == []
    assert lps.check(rec, state, files=lambda r, n: ["tests/adversarial/test_D0001.py"])[0] != []
    d = [_loc("مغلق", "#702", "deploy/pgvector/Dockerfile:44")]
    assert lps.check(d, state, files=lambda r, n: ["deploy/pgvector/Dockerfile"])[0] == []
    assert lps.check(d, state, files=lambda r, n: ["deploy/vault/Dockerfile"])[0] != []
    t = [dict(_loc("مغلق", "#702", "app/toolbox.py:156@83950c3e"), test="tests/adversarial/test_M1_calculator_ok.py")]
    assert lps.check(t, state, files=lambda r, n: ["tests/adversarial/test_M1_calculator_ok.py"])[0] != []
    assert lps.check(t, state, files=lambda r, n: ["app/toolbox.py"])[0] == []
    under = [_loc("مغلق", "#702", "deploy/pgvector/")]
    assert lps.check(under, state, files=lambda r, n: ["deploy/pgvector/Dockerfile"])[0] == []


def test_r12_3_unreadable_files_are_unverifiable():
    bad, unknown = lps.check([_loc("مغلق", "#702", "app/x.py")], state, files=lambda r, n: None)
    assert bad == [] and "not readable" in unknown[0]


def test_r12_4_pr_flag_in_ci_must_be_the_event_pr(tmp_path):
    ev = tmp_path / "e.json"
    ev.write_text(json.dumps({"pull_request": {"number": 700}}), encoding="utf-8")
    ci = {"GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "pull_request", "GITHUB_EVENT_PATH": str(ev)}
    assert lps.own_pr(700, ci) == 700
    assert lps.own_pr(None, ci) == 700
    with pytest.raises(ValueError):
        lps.own_pr(701, ci)
    with pytest.raises(ValueError):
        lps.own_pr(700, {"GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/heads/main"})
    assert lps.own_pr(701, {}) == 701  # outside CI the operator names it


def test_r12_4_main_refuses_a_foreign_pr_flag_in_ci(tmp_path, monkeypatch, capsys):
    ev = tmp_path / "e.json"
    ev.write_text(json.dumps({"pull_request": {"number": 700}}), encoding="utf-8")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(ev))
    assert lps.main(["--jsonl", str(tmp_path / "none.jsonl"), "--pr", "701"]) == 2
    assert "is not the pull request of this event" in capsys.readouterr().out
