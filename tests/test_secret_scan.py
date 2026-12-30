"""P0-3: the secret scan in CI is deterministic, blocking, redacted, and its ignore list is exact.

Runs the real gitleaks binary (pinned in .github/workflows/ci.yml). No LLM is involved:
every verdict here is gitleaks' exit code plus its JSON report.

Fake secrets are assembled at run time, so this file never holds a pattern gitleaks would flag.
Locally the tests skip without gitleaks; in CI AGOS_REQUIRE_GITLEAKS=1 turns a skip into a failure.
"""
from __future__ import annotations

import json
import math
import os
import re
import secrets
import shutil
import string
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CI = ROOT / ".github" / "workflows" / "ci.yml"
IGNORE = ROOT / ".gitleaksignore"
GITLEAKS = shutil.which("gitleaks")
REQUIRED = os.environ.get("AGOS_REQUIRE_GITLEAKS") == "1"


def _need(cond: bool, why: str) -> None:
    if cond:
        return
    if REQUIRED:
        pytest.fail(f"AGOS_REQUIRE_GITLEAKS=1 but {why}")
    pytest.skip(why)


def _need_gitleaks() -> None:
    _need(GITLEAKS is not None, "gitleaks is not on PATH")


def _need_full_history() -> None:
    out = subprocess.run(["git", "rev-parse", "--is-shallow-repository"], cwd=ROOT,
                         capture_output=True, text=True)
    _need(out.returncode == 0 and out.stdout.strip() == "false",
          "the repository checkout is shallow (CI uses fetch-depth: 0)")


# ---------- fake secrets, built at run time ----------

def _entropy(s: str) -> float:
    return -sum(s.count(c) / len(s) * math.log2(s.count(c) / len(s)) for c in set(s))


def _random_secret(prefix: str, alphabet: str, n: int) -> str:
    # D-0065: gitleaks drops a match whose Shannon entropy is under the rule's threshold (aws-access-token: 3.0).
    # About 1 random AWS key id in 4500 is under it, so the positive test failed at random. Draw again until the fake
    # is well above every threshold; the scan is then expected to find it every time.
    while True:
        s = prefix + "".join(secrets.choice(alphabet) for _ in range(n))
        if _entropy(s) >= 3.5:
            return s


def _fake_github_pat() -> str:
    return _random_secret("gh" + "p_", string.ascii_letters + string.digits, 36)


def _fake_aws_key_id() -> str:
    return _random_secret("AK" + "IA", string.ascii_uppercase + "234567", 16)


# ---------- helpers ----------

def _git(repo: Path, *args: str) -> str:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
    return subprocess.run(["git", *args], cwd=repo, env=env, check=True,
                          capture_output=True, text=True).stdout.strip()


def _repo(tmp_path: Path, files: dict[str, str]) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _commit(repo, files, "initial")
    return repo


def _commit(repo: Path, files: dict[str, str], msg: str) -> str:
    for name, body in files.items():
        p = repo / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


def _scan(mode: str, cwd: Path, report: Path, ignore: Path | None = None,
          verbose: bool = False) -> tuple[int, str, str, list[dict]]:
    """The same flags as ci.yml. Returns (exit code, stdout, stderr, findings)."""
    cmd = [GITLEAKS, mode, "--redact", "--no-banner", "--exit-code", "1",
           "--report-format", "json", "--report-path", str(report)]
    if mode == "git":
        cmd.append("--log-opts=HEAD")
    if ignore is not None:
        cmd += ["--gitleaks-ignore-path", str(ignore)]
    if verbose:
        cmd.append("--verbose")
    cmd.append(".")
    p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=300)
    findings = json.loads(report.read_text()) if report.exists() else []
    return p.returncode, p.stdout, p.stderr, findings


def _ignore_entries() -> list[tuple[str, list[str]]]:
    """(fingerprint, comment block directly above it) for every entry in .gitleaksignore."""
    out, block = [], []
    for raw in IGNORE.read_text().splitlines():
        line = raw.strip()
        if not line:
            block = []
        elif line.startswith("#"):
            block.append(line)
        else:
            out.append((line, block))
            block = []
    return out


# ---------- 1. the CI step itself ----------

def test_ci_pins_one_version_and_one_checksum_and_never_swallows_failure():
    ci = CI.read_text()
    versions = re.findall(r'^\s*GITLEAKS_VERSION:\s*"([^"]+)"\s*$', ci, re.M)
    sums = re.findall(r'^\s*GITLEAKS_SHA256:\s*"([^"]+)"\s*$', ci, re.M)
    assert len(versions) == 1 and re.fullmatch(r"\d+\.\d+\.\d+", versions[0]), versions
    assert len(sums) == 1 and re.fullmatch(r"[0-9a-f]{64}", sums[0]), sums
    # the literal version/checksum live in that env block only
    assert ci.count(versions[0]) == 1 and ci.count(sums[0]) == 1
    assert 'sha256sum -c -' in ci and "set -euo pipefail" in ci
    assert not re.search(r"\|\s*(ba|z)?sh\b", ci), "no curl | sh"
    assert "|| true" not in ci and "continue-on-error" not in ci
    assert "fetch-depth: 0" in ci

    hist = ci.index('gitleaks git --redact --no-banner --exit-code 1 --log-opts="HEAD" .')
    cur = ci.index("gitleaks dir --redact --no-banner --exit-code 1 .")
    tests = ci.index("- run: pytest -q")
    assert hist < cur < tests, "history scan, then current files, then the test suite"
    body = ci.split("\njobs:\n", 1)[1]
    heads = list(re.finditer(r"^  (\w[\w-]*):\s*$", body, re.M))
    assert heads and heads[0].group(1) == "test", "the required job `test` comes first"
    end = heads[1].start() if len(heads) > 1 else len(body)
    test_job = body[heads[0].start():end]
    # the scan lives in the existing required job `test`, not in a new (non-required) job
    assert 'gitleaks git --redact' in test_job and "gitleaks dir --redact" in test_job
    assert "- run: pytest -q" in test_job
    others = body[end:]
    assert "gitleaks" not in others, "secret scan must not move to a non-required job"


SCAN_OR_SUCCESS = ("${{!cancelled()&&(success()||steps.scan_history.outcome=='failure'"
                   "||steps.scan_files.outcome=='failure')}}")


def test_a_failed_secret_scan_never_hides_the_test_suite():
    """F-2 (2026-12-30): the scan precedes pytest in the same job, so a scan failure skipped every later step and
    pytest never ran in CI after the history rewrite. Every later step runs if all before it succeeded or a scan
    step failed. Review of #640, note 1: the bare `!cancelled()` used before also let a failed install run the rest."""
    yaml = pytest.importorskip("yaml")
    steps = yaml.safe_load(CI.read_text())["jobs"]["test"]["steps"]
    names = [s.get("name", "") for s in steps]
    h, f = names.index("secret scan, full git history"), names.index("secret scan, current files")
    assert h < f and (steps[h].get("id"), steps[f].get("id")) == ("scan_history", "scan_files")
    for s in steps[: f + 1]:
        assert "if" not in s, f"the scan and its setup run unconditionally: {s}"
    after = steps[f + 1:]
    assert any(str(s.get("run", "")).startswith("pytest -q") for s in after)
    bad = [s.get("name") or s.get("run") or s.get("uses") for s in after
           if str(s.get("if", "")).replace(" ", "") != SCAN_OR_SUCCESS]
    assert bad == [], f"steps after the secret scan without the scan-or-success condition: {bad}"


def test_installed_gitleaks_is_the_pinned_version():
    _need_gitleaks()
    pinned = re.search(r'GITLEAKS_VERSION:\s*"([^"]+)"', CI.read_text()).group(1)
    got = subprocess.run([GITLEAKS, "version"], capture_output=True, text=True).stdout.strip()
    assert got == pinned


# ---------- 2. positive test: a known fake secret fails the scan and is never printed ----------

@pytest.mark.parametrize("mode", ["git", "dir"])
def test_fake_secret_fails_the_scan_and_no_channel_leaks_it(tmp_path, mode):
    _need_gitleaks()
    pat, aws = _fake_github_pat(), _fake_aws_key_id()
    repo = _repo(tmp_path, {"app/settings.py":
                            "import os\n\n"
                            f'GITHUB_TOKEN = "{pat}"\n'
                            f'aws_access_key_id = "{aws}"\n'})
    report = tmp_path / "report.json"
    code, out, err, findings = _scan(mode, repo, report, verbose=True)

    assert code == 1, (out, err)
    rules = {f["RuleID"] for f in findings}
    assert {"github-pat", "aws-access-token"} <= rules, rules
    assert all(f["File"] == "app/settings.py" for f in findings)
    assert all(f["Secret"] == "REDACTED" for f in findings)

    channels = {"stdout": out, "stderr": err, "report": report.read_text()}
    for value in (pat, aws):
        body = value[4:]  # the part after the public prefix
        pieces = {value, body} | {body[i:i + 8] for i in range(0, len(body) - 7, 4)}
        for name, text in channels.items():
            for piece in pieces:
                assert piece not in text, f"part of a fake secret reached {name}"


# ---------- 3. a clean repository passes ----------

@pytest.mark.parametrize("mode", ["git", "dir"])
def test_clean_temp_repository_passes(tmp_path, mode):
    _need_gitleaks()
    repo = _repo(tmp_path, {"app/calc.py": "def add(a, b):\n    return a + b\n",
                            "README.md": "# demo\n\nNo credentials here. Set API_KEY in the environment.\n"})
    code, out, err, findings = _scan(mode, repo, tmp_path / "report.json")
    assert code == 0, (out, err)
    assert findings == []


@pytest.mark.parametrize("mode", ["git", "dir"])
def test_this_repository_is_clean_with_the_reviewed_ignore_list(tmp_path, mode):
    _need_gitleaks()
    if mode == "git":
        _need_full_history()
        source = ROOT
    else:
        source = _copy_git_file_set(tmp_path / "files", drop_ignore_file=False)
    code, out, err, findings = _scan(mode, source, tmp_path / "report.json")
    assert code == 0, [f["Fingerprint"] for f in findings] or err[-2000:]


# ---------- 4. .gitleaksignore itself ----------

FP_GIT = re.compile(r"[0-9a-f]{40}:[^\s:*?\[\]]+:[a-z0-9-]+:\d+")


def test_ignore_entries_are_exact_commit_bound_fingerprints_with_a_reason():
    """A commit-less entry (file:rule:line) also hides a NEW secret on that line in every later
    commit, in both scan modes (see the last test), so only commit:file:rule:line is accepted."""
    entries = _ignore_entries()
    assert entries, ".gitleaksignore has no entries"
    fps = [fp for fp, _ in entries]
    assert len(fps) == len(set(fps)), "duplicate entries"
    for fp, block in entries:
        assert FP_GIT.fullmatch(fp), f"not one exact commit-bound fingerprint: {fp}"
        reason = " ".join(block)
        assert "# why:" in reason and len(reason) > 30, f"no reason above {fp}"


@pytest.fixture
def history_without_ignore_file(tmp_path):
    """A detached worktree of HEAD with .gitleaksignore removed, for the history scan.
    gitleaks always reads the source's own .gitleaksignore (--gitleaks-ignore-path only adds
    to it), so this is the only way to see the unfiltered findings. HEAD may not contain the
    file yet (uncommitted changes), hence missing_ok."""
    wt = tmp_path / "wt"
    subprocess.run(["git", "worktree", "add", "-q", "--detach", str(wt), "HEAD"], cwd=ROOT,
                   check=True, capture_output=True)
    try:
        (wt / ".gitleaksignore").unlink(missing_ok=True)
        yield wt
    finally:
        subprocess.run(["git", "worktree", "remove", "--force", str(wt)], cwd=ROOT, capture_output=True)


def _copy_git_file_set(dst: Path, *, drop_ignore_file: bool) -> Path:
    """Copy the files git sees in the working tree (tracked + untracked, minus .gitignore'd,
    uncommitted edits included) to dst. That is what a clean CI checkout holds when the
    `secret scan, current files` step runs, before pytest writes __pycache__ (bytecode keeps
    constant-folded strings, so scanning it would be noise, not the repository)."""
    out = subprocess.run(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                         cwd=ROOT, check=True, capture_output=True).stdout.decode()
    for rel in filter(None, out.split("\0")):
        src = ROOT / rel
        if (drop_ignore_file and rel == ".gitleaksignore") or not src.is_file() or src.is_symlink():
            continue
        (dst / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst / rel)
    return dst


@pytest.fixture
def files_without_ignore_file(tmp_path):
    """The current file set without .gitleaksignore, for the unfiltered current-files scan."""
    dst = _copy_git_file_set(tmp_path / "files", drop_ignore_file=True)
    assert not (dst / ".gitleaksignore").exists()
    return dst


def test_every_ignore_entry_still_matches_a_real_finding(tmp_path, history_without_ignore_file,
                                                        files_without_ignore_file):
    """No stale or speculative entries: each one must cover a finding that exists right now,
    and the reviewed list must cover every finding (nothing slips through unreviewed)."""
    _need_gitleaks()
    _need_full_history()
    code, _, err, findings = _scan("git", history_without_ignore_file, tmp_path / "raw.json")
    found = {f["Fingerprint"] for f in findings}
    listed = {fp for fp, _ in _ignore_entries()}
    assert found, err[-2000:]
    assert listed - found == set(), f"stale .gitleaksignore entries: {sorted(listed - found)}"
    assert found - listed == set(), f"unreviewed findings: {sorted(found - listed)}"
    code, _, _, current = _scan("dir", files_without_ignore_file, tmp_path / "dir.json")
    assert (code, [f["Fingerprint"] for f in current]) == (0, []), \
        "current files need no exception at all"


# ---------- 5. a missing scanner is a failure in CI, never a silent skip ----------

def test_missing_gitleaks_fails_when_required_and_skips_otherwise(tmp_path):
    _need_gitleaks()
    tool_dir = str(Path(GITLEAKS).resolve().parent)
    path = os.pathsep.join(d for d in os.environ.get("PATH", "").split(os.pathsep)
                           if d and Path(d).resolve() != Path(tool_dir))
    probe = "tests/test_secret_scan.py::test_installed_gitleaks_is_the_pinned_version"
    base = {k: v for k, v in os.environ.items() if k != "AGOS_REQUIRE_GITLEAKS"}
    base.update(PATH=path, PYTHONDONTWRITEBYTECODE="1")
    cmd = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-rs", probe]
    assert subprocess.run([sys.executable, "-c", "import shutil,sys; sys.exit(shutil.which('gitleaks') is not None)"],
                          env=base).returncode == 0, "could not hide gitleaks for the probe"

    required = subprocess.run(cmd, cwd=ROOT, env={**base, "AGOS_REQUIRE_GITLEAKS": "1"},
                              capture_output=True, text=True, timeout=120)
    assert required.returncode != 0, required.stdout
    assert "1 failed" in required.stdout
    assert "AGOS_REQUIRE_GITLEAKS=1 but gitleaks is not on PATH" in required.stdout

    optional = subprocess.run(cmd, cwd=ROOT, env=base, capture_output=True, text=True, timeout=120)
    assert optional.returncode == 0 and "1 skipped" in optional.stdout, optional.stdout


def test_an_old_exception_never_hides_a_new_secret_in_the_same_file(tmp_path):
    _need_gitleaks()
    first = _fake_github_pat()
    repo = _repo(tmp_path, {"cfg.py": f'# fixture\n\nTOKEN = "{first}"\n'})
    _, _, _, f0 = _scan("git", repo, tmp_path / "r0.json")
    assert len(f0) == 1
    (repo / ".gitleaksignore").write_text(f"# why: test fixture\n{f0[0]['Fingerprint']}\n")
    _commit(repo, {}, "accept the reviewed fixture (history entry only)")
    assert _scan("git", repo, tmp_path / "r1.json")[0] == 0

    # (a) a new secret on another line of the same file: caught
    second = _fake_github_pat()
    new = _commit(repo, {"cfg.py": f'# fixture\n\nTOKEN = "{first}"\nOTHER = "{second}"\n'}, "add")
    code, _, _, f2 = _scan("git", repo, tmp_path / "r2.json")
    assert code == 1 and [f["Commit"] for f in f2] == [new]

    # (b) the ignored line itself replaced by a different secret: caught, because the entry
    # is bound to the commit that introduced the old value
    third = _fake_github_pat()
    swapped = _commit(repo, {"cfg.py": f'# fixture\n\nTOKEN = "{third}"\n'}, "swap")
    code, _, _, f3 = _scan("git", repo, tmp_path / "r3.json")
    assert code == 1 and swapped in {f["Commit"] for f in f3}
    assert _scan("dir", repo, tmp_path / "d3.json")[0] == 1


def test_a_commit_less_entry_would_hide_a_new_secret_which_is_why_it_is_banned(tmp_path):
    """Documents the gitleaks behaviour behind the commit-bound rule: file:rule:line also
    matches history findings, so a later secret on that line disappears from both scans."""
    _need_gitleaks()
    repo = _repo(tmp_path, {"cfg.py": f'# fixture\n\nTOKEN = "{_fake_github_pat()}"\n'})
    (repo / ".gitleaksignore").write_text("cfg.py:github-pat:3\n")
    swapped = _commit(repo, {"cfg.py": f'# fixture\n\nTOKEN = "{_fake_github_pat()}"\n'}, "swap")
    code, _, _, f = _scan("git", repo, tmp_path / "r.json")
    assert swapped not in {x["Commit"] for x in f}, "gitleaks changed: re-check the commit-bound rule"
    assert _scan("dir", repo, tmp_path / "d.json")[0] == 0
