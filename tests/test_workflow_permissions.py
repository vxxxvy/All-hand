"""Every GitHub Actions workflow pins least-privilege GITHUB_TOKEN permissions in the file itself.

Why (docs/security/DECISIONS.md, G2): the required check `test` is bound by name + app (GitHub Actions, app 15368),
not by workflow file. A workflow whose token has `statuses: write` or `checks: write` could publish a `test` result
itself, and a workflow without a `permissions:` block inherits the repository default, which either admin can switch
to `write` without a PR. This test reads the workflow files deterministically and offline (no YAML library, no
network, no LLM), so a regression fails CI instead of depending on review.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"

# Explicit, reviewed exceptions: (workflow file, job, scope) -> reason. Write scopes outside this list fail.
WRITE_EXCEPTIONS: dict[tuple[str, str, str], str] = {
    # #568: signed provenance of the supply-chain evidence, from a separate job that checks out and runs no repository
    # code (tests/test_vuln_gate.py::test_evidence_provenance_is_signed_by_a_separate_job_that_runs_no_repository_code)
    ("ci.yml", "evidence-attest", "id-token"): "OIDC token for actions/attest-build-provenance (#568)",
    ("ci.yml", "evidence-attest", "attestations"): "writes the build-provenance attestation (#568)",
    # AUDIT_24 G-H3: production pulls the image CI built. Push to main only, after test and supply-chain; no OIDC here
    ("ci.yml", "app-image", "packages"): "pushes ghcr.io/vxxxvy/all-hand:sha-<commit> (G-H3)",
    # the digest's provenance, signed by a job that checks out and runs no repository code
    ("ci.yml", "app-image-attest", "id-token"): "OIDC token for attest-build-provenance of the app image (G-H3)",
    ("ci.yml", "app-image-attest", "attestations"): "writes the app image attestation (G-H3)",
}
# Triggers that run with a privileged token or on untrusted input in a trusted context.
FORBIDDEN_TRIGGERS = ("pull_request_target", "workflow_run", "repository_dispatch")
# Only this workflow may define a job named `test` (the required check context).
TEST_JOB_OWNER = "ci.yml"


def _workflows():
    return sorted(p for p in WORKFLOWS.iterdir() if p.suffix in (".yml", ".yaml"))


def _lines(path: Path):
    out = []
    for raw in path.read_text().splitlines():
        line = raw.split(" #", 1)[0].rstrip() if not raw.lstrip().startswith("#") else ""
        if line.strip():
            out.append(line)
    return out


def _block(lines, start):
    """Lines indented deeper than lines[start] that follow it."""
    indent = len(lines[start]) - len(lines[start].lstrip())
    body = []
    for line in lines[start + 1:]:
        if len(line) - len(line.lstrip()) <= indent:
            break
        body.append(line.strip())
    return body


def _top_level_permissions(lines):
    for i, line in enumerate(lines):
        if re.match(r"^permissions\s*:", line):
            inline = line.split(":", 1)[1].strip()
            return inline, _block(lines, i)
    return None


def _jobs(lines):
    """{job_name: [lines of the job]} for the top-level `jobs:` map."""
    jobs, current, start = {}, None, None
    for i, line in enumerate(lines):
        if re.match(r"^jobs\s*:", line):
            start = i
            continue
        if start is None:
            continue
        if not line.startswith(" "):
            break
        m = re.match(r"^  ([A-Za-z0-9_-]+)\s*:\s*$", line)
        if m:
            current = m.group(1)
            jobs[current] = []
        elif current:
            jobs[current].append(line)
    return jobs


def test_there_are_workflows_to_check():
    names = {p.name for p in _workflows()}
    assert {"ci.yml", "offsite-backup.yml"} <= names


def test_every_workflow_pins_top_level_contents_read():
    for wf in _workflows():
        perms = _top_level_permissions(_lines(wf))
        assert perms is not None, f"{wf.name}: no top-level `permissions:` block (inherits the repository default)"
        inline, body = perms
        assert inline == "" and body == ["contents: read"], (
            f"{wf.name}: top-level permissions must be exactly `contents: read`, got {inline!r} {body!r}")


def test_no_write_all_or_forbidden_write_scope_anywhere():
    for wf in _workflows():
        text = "\n".join(_lines(wf))
        assert not re.search(r"permissions\s*:\s*(write-all|read-all)", text), f"{wf.name}: blanket permissions"
        for job, body in _jobs(_lines(wf)).items():
            for line in body:
                m = re.match(r"^\s*([a-z-]+)\s*:\s*write\s*$", line)
                if not m:
                    continue
                scope = m.group(1)
                assert (wf.name, job, scope) in WRITE_EXCEPTIONS, f"{wf.name}:{job}: unreviewed `{scope}: write`"
                assert scope not in {"statuses", "checks"}, f"{wf.name}:{job}: `{scope}: write` can forge `test`"


def test_no_privileged_triggers():
    for wf in _workflows():
        text = "\n".join(_lines(wf))
        for trig in FORBIDDEN_TRIGGERS:
            assert not re.search(rf"\b{trig}\b", text), f"{wf.name}: trigger `{trig}` is not allowed"


def test_only_ci_yml_defines_the_required_test_job():
    owners = [wf.name for wf in _workflows() if "test" in _jobs(_lines(wf))]
    assert owners == [TEST_JOB_OWNER], f"job `test` (required check context) defined in {owners}"
    for wf in _workflows():
        for job, body in _jobs(_lines(wf)).items():
            named_test = any(re.match(r"^    name\s*:\s*['\"]?test['\"]?\s*$", l) for l in body)
            assert not named_test or (wf.name, job) == (TEST_JOB_OWNER, "test"), (
                f"{wf.name}:{job}: job display name `test` would also satisfy the required check")


# --- adversarial: the parser must flag the bypasses it exists to catch --------------------------------------------

def _write(tmp_path, text):
    p = tmp_path / "wf.yml"
    p.write_text(text)
    return _lines(p)


def test_parser_detects_missing_top_level_block(tmp_path):
    lines = _write(tmp_path, "on: [push]\njobs:\n  a:\n    runs-on: x\n    permissions:\n      contents: read\n")
    assert _top_level_permissions(lines) is None  # a job-level block is not a top-level block


def test_parser_detects_job_level_statuses_write(tmp_path):
    lines = _write(tmp_path, "permissions:\n  contents: read\njobs:\n  a:\n    permissions:\n      statuses: write\n")
    assert "      statuses: write" in _jobs(lines)["a"]


def test_parser_reads_top_level_body_exactly(tmp_path):
    lines = _write(tmp_path, "permissions:\n  contents: read\n  checks: write\njobs:\n  a:\n    runs-on: x\n")
    assert _top_level_permissions(lines) == ("", ["contents: read", "checks: write"])


def test_parser_detects_inline_write_all(tmp_path):
    lines = _write(tmp_path, "permissions: write-all\njobs:\n  a:\n    runs-on: x\n")
    assert _top_level_permissions(lines) == ("write-all", [])


def test_parser_finds_second_job_named_test(tmp_path):
    lines = _write(tmp_path, "jobs:\n  build:\n    runs-on: x\n  test:\n    runs-on: x\n")
    assert set(_jobs(lines)) == {"build", "test"}


def test_comments_do_not_satisfy_the_check(tmp_path):
    lines = _write(tmp_path, "# permissions:\n#   contents: read\njobs:\n  a:\n    runs-on: x\n")
    assert _top_level_permissions(lines) is None
