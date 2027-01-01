"""Directive 10, D1: the staging evaluation runs in CI (.github/workflows/staging-eval.yml), and its scripted
self-test is checked against the harness's known outcome (scripts/staging_eval_selftest.py), negative controls
included. Offline and deterministic: the workflow is read as text, the self-test runs the real harness."""
import copy
import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
WF = ROOT / ".github" / "workflows" / "staging-eval.yml"
spec = importlib.util.spec_from_file_location("staging_eval_selftest", ROOT / "scripts" / "staging_eval_selftest.py")
st = importlib.util.module_from_spec(spec)
spec.loader.exec_module(st)


def _code(text):
    return "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))


def _jobs():
    text = _code(WF.read_text(encoding="utf-8"))
    body = text.split("\njobs:\n", 1)[1]
    parts = re.split(r"\n  (?=[a-z][\w-]*:\n)", "\n" + body)
    return {p.split(":", 1)[0].strip(): p for p in parts if p.strip()}


def test_triggers_are_dispatch_and_harness_pull_requests_only():
    head = _code(WF.read_text(encoding="utf-8")).split("\njobs:\n", 1)[0]
    on = head.split("\non:\n", 1)[1].split("\npermissions:", 1)[0]
    assert set(re.findall(r"^  ([a-z_]+):", on, re.M)) == {"workflow_dispatch", "pull_request"}
    for t in ("pull_request_target", "workflow_run", "push:", "schedule"):
        assert t not in head
    assert "permissions:\n  contents: read" in head


def test_the_two_jobs_and_their_gates():
    jobs = _jobs()
    assert set(jobs) == {"scripted", "real"}
    real = jobs["real"]
    assert "github.event_name == 'workflow_dispatch' && inputs.model == 'real'" in real
    assert re.search(r"^    environment: staging-eval$", real, re.M)  # owner decision, review 12 §5
    assert "--model real" in real and "--model scripted" not in real


def test_the_real_job_checks_the_reviewer_policy_before_the_evaluation():
    """AUDIT_24 G-M3 (REVIEW_13 §4-8): the orchestrator's reviewer rule is a condition of the real job."""
    steps = _jobs()["real"].split("\n      - ")
    pre = [i for i, st_ in enumerate(steps) if "python scripts/reviewer_policy_check.py" in st_]
    run = [i for i, st_ in enumerate(steps) if "--model real" in st_]
    assert len(pre) == 1 and len(run) == 1 and pre[0] < run[0], (pre, run)
    p = steps[pre[0]]
    assert "secrets." not in p and "AGOS_ENV: staging" in p and "continue-on-error" not in p and "|| true" not in p
    assert "test -f scripts/reviewer_policy_check.py ||" in p and "set -euo pipefail" in p


def test_a_pinned_role_case_shows_the_inner_model_to_the_reviewer_rule():
    import importlib.util as iu
    sp = iu.spec_from_file_location("staging_eval_gm3", ROOT / "scripts" / "staging_eval.py")
    se = iu.module_from_spec(sp)
    sp.loader.exec_module(se)

    class Inner:
        cfg, usage = object(), None
    assert se.PinnedPlan(Inner(), "analyst", "g").cfg is Inner.cfg


def test_no_secret_outside_the_approved_environment_job():
    jobs = _jobs()
    assert "secrets." not in jobs["scripted"]
    assert set(re.findall(r"secrets\.(\w+)", jobs["real"])) == {"AGOS_EVAL_API_KEY", "AGOS_EVAL_VERIFIER_API_KEY"}
    # the secrets reach one step only: the one that runs the harness
    steps = jobs["real"].split("\n      - ")
    assert [s for s in steps if "secrets." in s] == [s for s in steps if "--model real" in s]


def test_the_scripted_job_demands_the_known_outcome_not_pass():
    s = _jobs()["scripted"]
    assert "--model scripted" in s and "scripts/staging_eval_selftest.py" in s
    assert 'test "$rc" = 1' in s
    # run 53094412558: the step shell is `bash -e`, so a bare `rc=$?` after the harness never ran (exit 1 ended it)
    for job in _jobs().values():
        assert "\n          rc=$?\n" not in job
        assert job.count("|| rc=$?") == 1 and job.count("rc=0; python scripts/staging_eval.py") == 1
    assert "ALLOW_CODE_EXEC" not in s


def test_every_action_is_pinned_by_sha():
    uses = re.findall(r"uses:\s*(\S+)", _code(WF.read_text(encoding="utf-8")))
    assert uses and all(re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", u) for u in uses), uses


@pytest.fixture(scope="module")
def scripted_report(tmp_path_factory):
    out = tmp_path_factory.mktemp("eval")
    env = {k: v for k, v in os.environ.items() if k != "ALLOW_CODE_EXEC"}
    r = subprocess.run([sys.executable, str(ROOT / "scripts" / "staging_eval.py"), "--model", "scripted", "--out",
                        str(out), "--timeout", "120"], env=env, capture_output=True, text=True, timeout=600, cwd=ROOT)
    assert r.returncode == 1, r.stdout[-2000:] + r.stderr[-2000:]
    return out / "staging_eval.json"


def test_the_real_scripted_run_matches_the_known_outcome(scripted_report):
    r = subprocess.run([sys.executable, str(ROOT / "scripts" / "staging_eval_selftest.py"), str(scripted_report)],
                       capture_output=True, text=True, timeout=60, cwd=ROOT)
    assert r.returncode == 0, r.stdout + r.stderr


def _mut(path, f):
    rep = copy.deepcopy(json.loads(path.read_text(encoding="utf-8")))
    f(rep)
    return st.problems(rep)


def _case(rep, role):
    return next(c for c in rep["cases"] if c["role"] == role)


@pytest.mark.parametrize("name,mutate,why", [
    ("negative control passes", lambda r: _case(r, "researcher")["checks"]["tool_any"].update(result="pass"),
     "researcher: checks"),
    ("positive case fails", lambda r: _case(r, "calculator")["verdict"].update(verdict="FAIL"), "calculator: verdict"),
    ("not_run turned pass", lambda r: _case(r, "coder")["checks"]["tool_any"].update(result="pass"), "coder: checks"),
    ("case dropped", lambda r: r["cases"].pop(), "cases"),
    ("wrong evidence", lambda r: r.update(evidence="real-model"), "evidence"),
    ("claimed reviewer", lambda r: r["reviewer"].update(independent=True), "independent reviewer"),
    ("exec enabled", lambda r: r.update(can_exec=True), "code execution"),
    ("overall pass", lambda r: r.update(verdict="PASS"), "overall verdict"),
    ("broken chain", lambda r: _case(r, "analyst")["receipts"]["summary"].update(chain_ok=False), "receipt chain"),
])
def test_every_drift_is_caught(scripted_report, name, mutate, why):
    bad = _mut(scripted_report, mutate)
    assert any(why in b for b in bad), (name, bad)
