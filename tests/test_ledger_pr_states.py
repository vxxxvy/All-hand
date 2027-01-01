"""Audit 22, M-2 (directive P1-4): scripts/ledger_pr_states.py fails when the ledger contradicts the PR states.
GitHub is replaced by a table here; the CI job `ledger-pr-states` runs the script against GitHub itself."""
import importlib.util
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("ledger_pr_states", ROOT / "scripts" / "ledger_pr_states.py")
lps = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lps)

STATES = {("All-hand", 637): "MERGED", ("All-hand", 646): "OPEN", ("All-hand", 600): "CLOSED",
          ("All-hand-private", 18): "MERGED"}


def state(repo, n):
    return STATES.get((repo, n))


def row(i, status, closed_by):
    return {"id": f"D-{i:04d}", "status": status, "closed_by": closed_by}


def test_fixed_on_a_branch_whose_pr_is_merged_is_a_contradiction():
    bad, _ = lps.check([row(1, lps.FIXED, "#637")], state)
    assert len(bad) == 1 and "MERGED" in bad[0]


def test_closed_whose_pr_is_still_open_is_a_contradiction():
    bad, _ = lps.check([row(2, lps.CLOSED, "#646")], state)
    assert len(bad) == 1 and "OPEN" in bad[0]


def test_fixed_on_a_branch_whose_pr_was_closed_unmerged_is_a_contradiction():
    bad, _ = lps.check([row(3, lps.FIXED, "#600")], state)
    assert len(bad) == 1 and "CLOSED" in bad[0]


def test_consistent_records_pass_and_other_repositories_are_read():
    rows = [row(4, lps.FIXED, "#646"), row(5, lps.CLOSED, "#637"), row(6, lps.CLOSED, "All-hand-private#18"),
            row(7, lps.CLOSED, "#637 (ab560c82)"), row(8, "مفتوح", "")]
    assert lps.check(rows, state) == ([], [])


def test_no_pr_number_or_no_access_is_unverifiable_not_passed_silently():
    bad, unknown = lps.check([row(9, lps.CLOSED, "هذا الطلب"), row(10, lps.CLOSED, "#999")], state)
    assert bad == [] and len(unknown) == 2


def test_the_ref_parser():
    assert lps.prs("#641 (ab560c82)") == [("All-hand", 641)]
    assert lps.prs("All-hand-private#18") == [("All-hand-private", 18)]
    assert lps.prs("هذا الطلب (audit19)") == []
