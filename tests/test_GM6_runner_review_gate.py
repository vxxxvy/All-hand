"""AUDIT_24 G-M6: scripts/deploy_runner.sh deployed any commit of a merged pull request, reviewed or not, and took the
first `test` check run instead of the latest. The gate (scripts/runner_deploy_gate.py) now needs an APPROVED review on
the final head from an account other than the author, and the latest `test` run by start time. REVIEW_14 §3-4: that
account must be listed in REVIEWERS on All-hand main, and skipping the gate takes AGOS_DEPLOY_UNREVIEWED=1 with
--owner-override and leaves a line in the server's backups/.

Reproduction on the real private repository (read only, before this change): All-hand-private#15 and #16 were merged
by their author with no review at all; the old checks answered "merged: 1, test: success" for both."""
from __future__ import annotations

import base64
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("runner_deploy_gate", ROOT / "scripts" / "runner_deploy_gate.py")
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)

REPO = "vxxxvy/All-hand-private"
C = "a" * 40
HEAD = "b" * 40


def pr(n=7, author="dev", head=C, merged=True, merge=None):
    return {"number": n, "user": {"login": author}, "head": {"sha": head},
            "merge_commit_sha": merge, "merged_at": "2027-01-01T00:00:00Z" if merged else None}


def rv(login, state, commit=C, at="2027-01-01T01:00:00Z", body=None):
    """A review. Its text names its commit the way all-us writes it («موافقة على <sha>») unless `body` is given."""
    text = f"موافقة على {commit[:8]}." if body is None else body
    return {"user": {"login": login}, "state": state, "commit_id": commit, "submitted_at": at, "body": text}


def run(name="test", conclusion="success", at="2027-01-01T02:00:00Z", rid=1, status="completed"):
    return {"name": name, "conclusion": conclusion, "status": status, "started_at": at, "id": rid}


def contents(text: str) -> dict:
    return {"type": "file", "encoding": "base64", "content": base64.b64encode(text.encode()).decode()}


def api_for(pulls, reviews, runs, listed="all-us\n"):
    def api(path):
        if path == "repos/vxxxvy/All-hand/contents/REVIEWERS?ref=main":
            return contents(listed)
        if path.startswith(f"repos/{REPO}/commits/{C}/pulls"):
            return pulls
        if "/reviews" in path:
            return reviews[int(path.split("/pulls/")[1].split("/")[0])]
        if "/check-runs" in path:
            return {"total_count": len(runs), "check_runs": runs}
        raise AssertionError(path)
    return api


def ok(pulls, reviews, runs, listed="all-us\n"):
    return gate.check(REPO, C, api_for(pulls, reviews, runs, listed))


def refused(pulls, reviews, runs, listed="all-us\n") -> str:
    with pytest.raises(gate.Refused) as e:
        ok(pulls, reviews, runs, listed)
    return str(e.value)


# --- the review rule -------------------------------------------------------------------------------------------------

def test_a_self_merged_pull_request_without_review_is_refused():
    assert "no APPROVED review" in refused([pr()], {7: []}, [run()])


def test_the_authors_own_approval_does_not_count():
    assert "no APPROVED review" in refused([pr(author="Dev")], {7: [rv("dev", "APPROVED")]}, [run()])


def test_a_comment_is_not_an_approval():
    assert "no APPROVED review" in refused([pr()], {7: [rv("all-us", "COMMENTED")]}, [run()])


def test_an_approval_of_an_older_head_does_not_cover_the_merged_one():
    assert "no APPROVED review" in refused([pr()], {7: [rv("all-us", "APPROVED", commit=HEAD)]}, [run()])


def test_a_later_change_request_or_dismissal_by_the_same_reviewer_overrides_the_approval():
    for later in ("CHANGES_REQUESTED", "DISMISSED"):
        r = [rv("all-us", "APPROVED"), rv("all-us", later, at="2027-01-01T01:30:00Z")]
        assert "no APPROVED review" in refused([pr()], {7: r}, [run()]), later


def test_a_later_comment_does_not_override_the_approval():
    r = [rv("all-us", "APPROVED"), rv("all-us", "COMMENTED", at="2027-01-01T01:30:00Z")]
    assert "approved by all-us" in ok([pr()], {7: r}, [run()])


def test_an_independent_approval_on_the_final_head_passes():
    out = ok([pr()], {7: [rv("dev", "APPROVED"), rv("all-us", "APPROVED")]}, [run()])
    assert out.startswith(f"runner {C}: PR #7 approved by all-us (REVIEWERS, not the author dev), CI test success")


def test_the_merge_commit_of_an_approved_pull_request_passes():
    assert "PR #7" in ok([pr(head=HEAD, merge=C)], {7: [rv("all-us", "APPROVED", commit=HEAD)]}, [run()])


# --- REVIEW_15 §2, #667 item 2: the approval's text names the head -----------------------------------------------

def test_r15_an_approval_whose_commit_id_is_the_head_but_whose_text_names_another_sha_is_refused():
    """The #668 case: written as «موافقة على 595b35de», later shown by the API on d7cc40a1."""
    moved = rv("all-us", "APPROVED", commit=C, body=f"موافقة على {HEAD[:8]}.")
    assert "no APPROVED review on the final head, naming it" in refused([pr()], {7: [moved]}, [run()])


@pytest.mark.parametrize("body", [None, "", "LGTM", "موافقة.", f"موافقة على {C[:7]}", f"موافقة على x{C[:8]}0"])
def test_r15_an_approval_that_does_not_name_at_least_8_characters_of_the_head_is_refused(body):
    r = {"user": {"login": "all-us"}, "state": "APPROVED", "commit_id": C, "submitted_at": "2027-01-01T01:00:00Z",
         "body": body}
    if body is None:
        del r["body"]
    assert "no APPROVED review" in refused([pr()], {7: [r]}, [run()])


@pytest.mark.parametrize("body", [f"موافقة على {C[:8]}.", f"Approved {C.upper()}", f"موافقة على `{C[:12]}` (جانب All-hand)"])
def test_r15_an_approval_naming_the_head_passes(body):
    assert "approved by all-us" in ok([pr()], {7: [rv("all-us", "APPROVED", body=body)]}, [run()])


def test_r15_the_merge_commit_case_needs_the_pull_requests_head_in_the_text_not_the_merge_commit():
    assert "PR #7" in ok([pr(head=HEAD, merge=C)], {7: [rv("all-us", "APPROVED", commit=HEAD)]}, [run()])
    wrong = rv("all-us", "APPROVED", commit=HEAD, body=f"موافقة على {C[:8]}")
    assert "no APPROVED review" in refused([pr(head=HEAD, merge=C)], {7: [wrong]}, [run()])


def test_an_unmerged_pull_request_or_one_that_only_contains_the_commit_is_refused():
    assert "not the head or merge commit" in refused([pr(merged=False)], {7: []}, [run()])
    assert "not the head or merge commit" in refused([pr(head=HEAD, merge="c" * 40)], {7: []}, [run()])
    assert "not the head or merge commit" in refused([], {}, [run()])


# --- the CI rule -----------------------------------------------------------------------------------------------------

APPROVED = ([pr()], {7: [rv("all-us", "APPROVED")]})


def test_the_latest_test_run_decides_not_the_first():
    first_ok_then_fail = [run(conclusion="success", at="2027-01-01T02:00:00Z", rid=1),
                          run(conclusion="failure", at="2027-01-01T03:00:00Z", rid=2)]
    assert "latest run is 'failure'" in refused(*APPROVED, first_ok_then_fail)
    assert "CI test success" in ok(*APPROVED, list(reversed([run(conclusion="failure", rid=1),
                                                             run(conclusion="success", at="2027-01-01T04:00:00Z",
                                                                 rid=2)])))


def test_a_running_or_missing_test_is_refused_and_other_jobs_do_not_count():
    assert "latest run is 'in_progress'" in refused(*APPROVED, [run(conclusion=None, status="in_progress")])
    assert "latest run is 'missing'" in refused(*APPROVED, [run(name="validate")])
    assert "latest run is 'missing'" in refused(*APPROVED, [])


# --- failing closed --------------------------------------------------------------------------------------------------

def test_a_possibly_truncated_page_and_bad_arguments_are_refused():
    many = [rv("x%d" % i, "COMMENTED") for i in range(gate.PAGE)]
    assert "truncated" in refused([pr()], {7: many}, [run()])
    with pytest.raises(gate.Refused):
        gate.check(REPO, "origin/main", api_for([], {}, []))
    with pytest.raises(gate.Refused):
        gate.check("x; rm -rf /", C, api_for([], {}, []))


# --- REVIEW_14 §3-4: the approved reviewers list ----------------------------------------------------------------------

def test_an_approval_from_a_writer_not_in_reviewers_is_refused():
    assert "listed in REVIEWERS (all-us)" in refused([pr()], {7: [rv("reeveero-tech", "APPROVED")]}, [run()])


def test_the_reviewers_file_of_this_repository_lists_all_us_first():
    assert (ROOT / "REVIEWERS").read_text(encoding="utf-8").splitlines()[0] == "all-us"


def test_a_listed_reviewer_passes_case_insensitively():
    assert "approved by All-Us (REVIEWERS" in ok([pr()], {7: [rv("All-Us", "APPROVED")]}, [run()])


def test_a_listed_author_still_cannot_approve_their_own_pull_request():
    assert "other than the author" in refused([pr(author="all-us")], {7: [rv("all-us", "APPROVED")]}, [run()])


@pytest.mark.parametrize("listed", ["", "\n# nobody\n", "all us\n", "all-us; rm -rf /\n"])
def test_an_empty_or_malformed_reviewers_file_refuses_every_deploy(listed):
    assert "REVIEWERS" in refused([pr()], {7: [rv("all-us", "APPROVED")]}, [run()], listed)


def test_reviewers_is_read_from_all_hand_main_not_from_a_local_file():
    seen = []
    api = api_for([pr()], {7: [rv("all-us", "APPROVED")]}, [run()])
    gate.check(REPO, C, lambda p: (seen.append(p), api(p))[1])
    assert "repos/vxxxvy/All-hand/contents/REVIEWERS?ref=main" in seen
    assert gate.REVIEWERS_REPO == "vxxxvy/All-hand"


def test_a_missing_reviewers_file_refuses():
    def api(path):
        if "/contents/REVIEWERS" in path:
            raise gate.Refused("gh api repos/vxxxvy/All-hand/contents/REVIEWERS failed (1: HTTP 404)")
        return api_for([pr()], {7: [rv("all-us", "APPROVED")]}, [run()])(path)
    with pytest.raises(gate.Refused, match="REVIEWERS"):
        gate.check(REPO, C, api)


# --- end to end: deploy_runner.sh with stub gh / git / ssh -----------------------------------------------------------

STUB_GH = r'''#!/usr/bin/env python3
import json, os, sys
a = sys.argv[1:]
fx = json.load(open(os.environ["GH_FIXTURE"]))
path = [x for x in a if x.startswith("repos/")][0]
key = ("reviewers" if "/contents/REVIEWERS" in path else "pulls" if path.split("?")[0].endswith("/pulls")
       else "reviews" if "/reviews" in path else "checks")
data = fx[key]
if "-q" in a:  # the filters of the script before AUDIT_24 G-M6
    q = a[a.index("-q") + 1]
    if "merged_at" in q:
        print(len([p for p in data if p.get("merged_at")]))
    else:
        print(([r.get("conclusion") for r in data["check_runs"]] or [""])[0] or "")
else:
    print(json.dumps(data))
'''


def deploy(tmp_path, fixture, *args, unreviewed=False):
    fixture = {"reviewers": contents("all-us\n"), **fixture}
    b = tmp_path / "bin"
    b.mkdir()
    (b / "gh").write_text(STUB_GH)
    (b / "git").write_text(f"#!/bin/sh\ncase \"$*\" in *rev-parse*) echo {C};; *archive*) printf x;; *show*) echo '{{}}';; esac\n")
    (b / "ssh").write_text("#!/bin/sh\necho ssh >> \"$SSH_LOG\"; cat >> \"$SSH_LOG.in\"\n")
    for f in b.iterdir():
        f.chmod(0o755)
    fx = tmp_path / "fx.json"
    fx.write_text(json.dumps(fixture))
    log = tmp_path / "ssh.log"
    env = {**os.environ, "PATH": f"{b}:{os.environ['PATH']}", "GH_FIXTURE": str(fx), "SSH_LOG": str(log)}
    env.pop("AGOS_DEPLOY_UNREVIEWED", None)
    if unreviewed:
        env["AGOS_DEPLOY_UNREVIEWED"] = "1"
    env.pop("BASH_ENV", None)  # a shell profile may put another gh before the stubs
    r = subprocess.run(["bash", str(ROOT / "scripts" / "deploy_runner.sh"), str(tmp_path), *args], env=env,
                       capture_output=True, text=True, timeout=60)
    return r, (log.read_text().count("ssh") if log.exists() else 0)


def test_deploy_runner_refuses_a_self_merged_unreviewed_commit_before_any_ssh(tmp_path):
    r, ssh = deploy(tmp_path, {"pulls": [pr()], "reviews": [], "checks": {"check_runs": [run()]}})
    assert r.returncode == 1 and ssh == 0, (r.stdout, r.stderr)
    assert "no APPROVED review" in r.stderr and "refusing to deploy" in r.stderr


def test_deploy_runner_refuses_when_the_latest_test_failed_before_any_ssh(tmp_path):
    runs = [run(conclusion="success", rid=1), run(conclusion="failure", at="2027-01-01T03:00:00Z", rid=2)]
    r, ssh = deploy(tmp_path, {"pulls": [pr()], "reviews": [rv("all-us", "APPROVED")], "checks": {"check_runs": runs}})
    assert r.returncode == 1 and ssh == 0, (r.stdout, r.stderr)
    assert "latest run is 'failure'" in r.stderr


def test_deploy_runner_goes_on_to_the_server_for_an_approved_commit(tmp_path):
    r, ssh = deploy(tmp_path, {"pulls": [pr()], "reviews": [rv("all-us", "APPROVED")],
                               "checks": {"check_runs": [run()]}})
    assert "approved by all-us (REVIEWERS, not the author dev)" in r.stdout, (r.stdout, r.stderr)
    assert ssh == 2  # the archive, then the remote script (both stubbed)


def test_deploy_runner_calls_the_gate_and_no_longer_uses_the_old_filters():
    src = (ROOT / "scripts" / "deploy_runner.sh").read_text(encoding="utf-8")
    assert "runner_deploy_gate.py" in src and "| first" not in src and "select(.merged_at != null)" not in src
    assert subprocess.run([sys.executable, str(ROOT / "scripts" / "runner_deploy_gate.py")],
                          capture_output=True).returncode == 2


def remote_script(tmp_path) -> str:
    p = tmp_path / "ssh.log.in"
    return p.read_text() if p.exists() else ""


def test_deploy_runner_refuses_an_approval_from_outside_reviewers_before_any_ssh(tmp_path):
    r, ssh = deploy(tmp_path, {"pulls": [pr()], "reviews": [rv("reeveero-tech", "APPROVED")],
                               "checks": {"check_runs": [run()]}})
    assert r.returncode == 1 and ssh == 0, (r.stdout, r.stderr)
    assert "listed in REVIEWERS" in r.stderr


@pytest.mark.parametrize("args,unreviewed", [((), True), (("--owner-override",), False)])
def test_skipping_the_gate_needs_both_the_variable_and_the_flag(tmp_path, args, unreviewed):
    r, ssh = deploy(tmp_path, {"pulls": [pr()], "reviews": [], "checks": {"check_runs": []}}, *args,
                    unreviewed=unreviewed)
    assert r.returncode == 1 and ssh == 0, (r.stdout, r.stderr)
    assert "needs both AGOS_DEPLOY_UNREVIEWED=1 and --owner-override" in r.stderr


def test_an_owner_override_skips_the_gate_and_logs_the_operator_and_time_in_backups_first(tmp_path):
    r, ssh = deploy(tmp_path, {"pulls": [pr()], "reviews": [], "checks": {"check_runs": []}}, "--owner-override",
                    unreviewed=True)
    assert ssh == 2, (r.stdout, r.stderr)
    assert f"UNREVIEWED runner deploy of {C}" in r.stderr
    script = remote_script(tmp_path)
    line = "printf '%s unreviewed-runner-deploy commit=%s operator=%s flag=--owner-override\\n'"
    assert line in script and ">> backups/unreviewed_deploys.log" in script
    # before anything else on the server: the log line precedes the first docker command
    assert script.index("unreviewed_deploys.log") < script.index("docker compose")
    # and the values are expanded on the operator's side
    assert f'"$ts" "{C}" "' in script


def test_a_reviewed_deploy_writes_no_override_line(tmp_path):
    r, ssh = deploy(tmp_path, {"pulls": [pr()], "reviews": [rv("all-us", "APPROVED")],
                               "checks": {"check_runs": [run()]}})
    assert ssh == 2, (r.stdout, r.stderr)
    assert 'if [ "0" = 1 ]' in remote_script(tmp_path)


def test_an_unknown_option_is_refused(tmp_path):
    r, ssh = deploy(tmp_path, {"pulls": [pr()], "reviews": [], "checks": {"check_runs": []}}, "--skip-review")
    assert r.returncode == 2 and ssh == 0


def test_the_remote_script_reaches_the_server(tmp_path):
    """Before REVIEW_14 the second ssh got "< /dev/null" after the script, so the server ran an empty bash -s."""
    r, ssh = deploy(tmp_path, {"pulls": [pr()], "reviews": [rv("all-us", "APPROVED")],
                               "checks": {"check_runs": [run()]}})
    script = remote_script(tmp_path)
    assert ssh == 2 and "set -euo pipefail" in script and "runner deployed: REVISION" in script, (r.stderr, script)
