"""R15-1 / R15-2 (REVIEW_15 §3): scripts/admin_roles_check.py, with a fake API (no network).

The live check is the CI job `admin-roles`; it stays red while the executor or a second account holds admin.
The ledger record for R15-1 stays «مفتوح» until the owner changes the roles (REVIEW_15 §5-1)."""
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("admin_roles_check", ROOT / "scripts" / "admin_roles_check.py")
arc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(arc)

REPO = "vxxxvy/All-hand"


def c(login, role):
    return {"login": login, "role_name": role, "permissions": {"admin": role == "admin"}}


def api_of(rows):
    def api(path):
        assert path.startswith(f"repos/{REPO}/collaborators?"), path
        return rows
    return api


def refused(rows) -> str:
    with pytest.raises(arc.Refused) as e:
        arc.check(REPO, api_of(rows))
    return str(e.value)


def test_r15_the_roles_of_2027_01_02_are_refused():
    """`gh api repos/vxxxvy/All-hand/collaborators` on 2027-01-02 (REVIEW_15 §3, R15-1)."""
    rows = [c("reeveero-tech", "admin"), c("xuuux-voox", "admin"), c("all-us", "admin")]
    msg = refused(rows)
    assert "reeveero-tech" in msg and "xuuux-voox" in msg


@pytest.mark.parametrize("login", ["reeveero-tech", "Reeveero-Tech", "xuuux-voox"])
def test_the_executor_or_the_replaced_reviewer_as_sole_admin_is_refused(login):
    assert "must be Write or lower" in refused([c(login, "admin"), c("all-us", "write")])


def test_two_other_admins_are_refused():
    assert "2 accounts hold admin" in refused([c("owner", "admin"), c("all-us", "admin"), c("reeveero-tech", "write")])


def test_admin_through_the_permissions_hash_counts_too():
    assert "reeveero-tech" in refused([c("owner", "admin"), {"login": "reeveero-tech", "role_name": "custom",
                                                             "permissions": {"admin": True}}])


def test_the_owner_alone_as_admin_passes():
    rows = [c("owner", "admin"), c("reeveero-tech", "write"), c("all-us", "read"), c("xuuux-voox", "read")]
    assert arc.check(REPO, api_of(rows)) == f"{REPO}: admin role held only by owner"


@pytest.mark.parametrize("rows", [[], {"message": "x"}, [c("x", "write")] * 100, [{"role_name": "admin"}]])
def test_no_admin_a_non_list_a_full_page_or_a_missing_login_fails_closed(rows):
    refused(rows)


def test_main_prints_an_error_line_and_exits_1(monkeypatch, capsys):
    monkeypatch.setattr(arc, "gh_api", api_of([c("reeveero-tech", "admin")]))
    assert arc.main([REPO]) == 1
    assert capsys.readouterr().out.startswith("::error::admin roles: ")


def test_the_ci_job_runs_the_check_on_this_repository_without_continue_on_error():
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    job = ci.split("\n  admin-roles:\n", 1)[1].split("\n  # ", 1)[0]
    assert "python3 scripts/admin_roles_check.py vxxxvy/All-hand" in job
    assert "continue-on-error" not in job and "|| true" not in job
