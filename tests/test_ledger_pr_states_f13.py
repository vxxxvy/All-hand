"""F-13 (review 11 §1): a fix PR writes its record «مغلق» with closed_by "#<its number>", so merging it does not
turn ledger-pr-states red on main. GitHub is replaced by tables here."""
import importlib.util
import json
import pathlib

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


def test_main_reads_the_pr_from_the_flag(tmp_path, monkeypatch, capsys):
    j = tmp_path / "d.jsonl"
    j.write_text(json.dumps(row("مغلق", "#700"), ensure_ascii=False) + "\n", encoding="utf-8")
    monkeypatch.setattr(lps, "gh_state", state)
    monkeypatch.setattr(lps, "gh_merge_commit", sha)
    monkeypatch.setattr(lps.check, "__defaults__", (state, None, None, None))
    monkeypatch.delenv("GITHUB_REF", raising=False)
    monkeypatch.delenv("GITHUB_EVENT_NAME", raising=False)
    assert lps.main(["--jsonl", str(j), "--pr", "700"]) == 0
    assert lps.main(["--jsonl", str(j)]) == 1
    assert "checked on: no pull request" in capsys.readouterr().out
