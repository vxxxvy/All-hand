"""AUDIT_24 G-M6: scripts/deploy_runner.sh deployed any commit of a merged pull request, reviewed or not, and took the
first `test` check run instead of the latest. The gate (scripts/runner_deploy_gate.py) now needs an APPROVED review on
the final head from an account other than the author, and the latest `test` run by start time.

Reproduction on the real private repository (read only, before this change): All-hand-private#15 and #16 were merged
by their author with no review at all; the old checks answered "merged: 1, test: success" for both."""
from __future__ import annotations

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


def rv(login, state, commit=C, at="2027-01-01T01:00:00Z"):
    return {"user": {"login": login}, "state": state, "commit_id": commit, "submitted_at": at}


def run(name="test", conclusion="success", at="2027-01-01T02:00:00Z", rid=1, status="completed"):
    return {"name": name, "conclusion": conclusion, "status": status, "started_at": at, "id": rid}


def api_for(pulls, reviews, runs):
    def api(path):
        if path.startswith(f"repos/{REPO}/commits/{C}/pulls"):
            return pulls
        if "/reviews" in path:
            return reviews[int(path.split("/pulls/")[1].split("/")[0])]
        if "/check-runs" in path:
            return {"total_count": len(runs), "check_runs": runs}
        raise AssertionError(path)
    return api


def ok(pulls, reviews, runs):
    return gate.check(REPO, C, api_for(pulls, reviews, runs))


def refused(pulls, reviews, runs) -> str:
    with pytest.raises(gate.Refused) as e:
        ok(pulls, reviews, runs)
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
    assert out.startswith(f"runner {C}: PR #7 approved by all-us (not the author dev), CI test success")


def test_the_merge_commit_of_an_approved_pull_request_passes():
    assert "PR #7" in ok([pr(head=HEAD, merge=C)], {7: [rv("all-us", "APPROVED", commit=HEAD)]}, [run()])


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


# --- end to end: deploy_runner.sh with stub gh / git / ssh -----------------------------------------------------------

STUB_GH = r'''#!/usr/bin/env python3
import json, os, sys
a = sys.argv[1:]
fx = json.load(open(os.environ["GH_FIXTURE"]))
path = [x for x in a if x.startswith("repos/")][0]
key = "pulls" if path.split("?")[0].endswith("/pulls") else "reviews" if "/reviews" in path else "checks"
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


def deploy(tmp_path, fixture):
    b = tmp_path / "bin"
    b.mkdir()
    (b / "gh").write_text(STUB_GH)
    (b / "git").write_text(f"#!/bin/sh\ncase \"$*\" in *rev-parse*) echo {C};; *archive*) printf x;; *show*) echo '{{}}';; esac\n")
    (b / "ssh").write_text("#!/bin/sh\necho ssh >> \"$SSH_LOG\"; cat >/dev/null\n")
    for f in b.iterdir():
        f.chmod(0o755)
    fx = tmp_path / "fx.json"
    fx.write_text(json.dumps(fixture))
    log = tmp_path / "ssh.log"
    env = {**os.environ, "PATH": f"{b}:{os.environ['PATH']}", "GH_FIXTURE": str(fx), "SSH_LOG": str(log)}
    env.pop("AGOS_DEPLOY_UNREVIEWED", None)
    env.pop("BASH_ENV", None)  # a shell profile may put another gh before the stubs
    r = subprocess.run(["bash", str(ROOT / "scripts" / "deploy_runner.sh"), str(tmp_path)], env=env,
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
    assert "approved by all-us (not the author dev)" in r.stdout, (r.stdout, r.stderr)
    assert ssh == 2  # the archive, then the remote script (both stubbed)


def test_deploy_runner_calls_the_gate_and_no_longer_uses_the_old_filters():
    src = (ROOT / "scripts" / "deploy_runner.sh").read_text(encoding="utf-8")
    assert "runner_deploy_gate.py" in src and "| first" not in src and "select(.merged_at != null)" not in src
    assert subprocess.run([sys.executable, str(ROOT / "scripts" / "runner_deploy_gate.py")],
                          capture_output=True).returncode == 2
