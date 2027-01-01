"""AUDIT_24 G-H3 (REVIEW_13 §4-5, option a): production runs the image CI built, pinned by digest.

Before: scripts/deploy.sh ran `docker compose build` on the server, so the running image was never the image CI
scanned, and the Dockerfile ran `apt-get upgrade`, so an unlisted package version could change between builds.
After: deploy.sh pulls only the digest an archived evidence manifest names, checks the image's revision label and
AGOS_BUILD_COMMIT, refuses a compose file that builds the app, and never builds.
REVIEW_14 §3-3: at 04829166 the manifest was a file the operator handed over with its sha256, and its `attestation` and
`scanned` fields were the whole proof, so a hand-written manifest naming any digest passed. Now deploy.sh reads the
manifest itself with git from All-hand-evidence at a commit on the branch evidence, and runs `gh attestation verify`
on the digest before any docker pull.

deploy.sh runs here against stub sudo/docker/curl/gh and a stub git for app-src (no docker, no network, no server);
the evidence archive is a real local git repository. The stubs log every call.
"""
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import app_image_manifest as aim  # noqa: E402

COMMIT = "1" * 40
DIGEST = "sha256:" + "a" * 64
REF = f"ghcr.io/vxxxvy/all-hand@{DIGEST}"


def manifest(**app):
    a = {"image": "ghcr.io/vxxxvy/all-hand", "digest": DIGEST, "commit": COMMIT, "attestation": "verified",
         "scanned": True, "ci_run": "https://github.com/vxxxvy/All-hand/actions/runs/1"}
    a.update(app)
    a = {k: v for k, v in a.items() if v is not None}
    m = {"repository": "vxxxvy/All-hand", "commit": COMMIT, "kind": "rescan", "files": {}, "app_image": a}
    return json.dumps(m, indent=2, sort_keys=True).encode()


MPATH = f"scans/{COMMIT}/rescan-20270101T000000Z/manifest.json"


def fake_manifest():
    """REVIEW_14 §3-3, the reviewer's script, verbatim: a hand-written manifest naming sha256:abab..."""
    return json.dumps({"repository": "vxxxvy/All-hand", "kind": "rescan", "commit": "b746684" + "0" * 33,
                       "app_image": {"image": "ghcr.io/vxxxvy/all-hand", "digest": "sha256:" + "ab" * 32,
                                     "commit": "b746684" + "0" * 33, "attestation": "verified",
                                     "scanned": True}}).encode() + b"\n"


FAKE_PATH = f"scans/{'b746684' + '0' * 33}/rescan-20270101T000000Z/manifest.json"


# ------------------------------------------------------------------ Dockerfile


def test_dockerfile_has_no_apt_upgrade_and_pins_every_added_package():
    df = (ROOT / "Dockerfile").read_text()
    code = "\n".join(x for x in df.splitlines() if not x.lstrip().startswith("#"))
    assert "upgrade" not in code
    inst = re.findall(r"apt-get install[^&]*", code)
    assert inst, "no apt-get install"
    for i in inst:
        pkgs = [w for w in i.split()[2:] if not w.startswith("-") and w != "\\"]
        assert pkgs and all(re.fullmatch(r"[a-z0-9.+-]+=[\w.:~+-]+", p) for p in pkgs), pkgs
    req = code.split("deb_pin require", 1)[1].split("&&", 1)[0]
    for p in re.findall(r"apt-get install -y --no-install-recommends ([^\s\\]+)", code):
        assert p in req.split(), f"{p} is installed but not required by deb_pin"


# ------------------------------------------------------------------ manifest check


def test_manifest_accepted_only_at_the_path_of_its_commit():
    raw = manifest()
    assert aim.check(raw, MPATH) == (COMMIT, REF)
    with pytest.raises(aim.Refused, match="not the commit of its path"):
        aim.check(raw, MPATH.replace(COMMIT, "2" * 40))
    for bad in ("", "/tmp/fake_manifest.json", "manifest.json", MPATH + "/../x", "scans/x/rescan-1/manifest.json"):
        with pytest.raises(aim.Refused, match="is not scans/"):
            aim.check(raw, bad)


@pytest.mark.parametrize("change, why", [
    ({"image": "ghcr.io/someone/all-hand"}, "app_image.image"),
    ({"image": "docker.io/vxxxvy/all-hand"}, "app_image.image"),
    ({"digest": "sha256:" + "a" * 63}, "app_image.digest"),
    ({"digest": "latest"}, "app_image.digest"),
    ({"commit": "2" * 40}, "app_image.commit"),
    ({"attestation": "skipped"}, "provenance was not verified"),
    ({"attestation": None}, "provenance was not verified"),
    ({"scanned": False}, "was not scanned"),
    ({"scanned": "true"}, "was not scanned"),
])
def test_manifest_refused_when_the_app_image_entry_is_not_the_verified_ci_image(change, why):
    raw = manifest(**change)
    with pytest.raises(aim.Refused, match=re.escape(why)):
        aim.check(raw, MPATH)


@pytest.mark.parametrize("key, value, why", [
    ("repository", "vxxxvy/All-hand-private", "repository"),
    ("kind", "ci-run", "kind"),
    ("commit", "1" * 39, "full sha"),
    ("app_image", None, "no app_image"),
])
def test_manifest_refused_when_it_is_not_a_rescan_of_all_hand(key, value, why):
    m = json.loads(manifest())
    if value is None:
        del m[key]
    else:
        m[key] = value
    raw = json.dumps(m).encode()
    with pytest.raises(aim.Refused, match=re.escape(why)):
        aim.check(raw, MPATH)


def test_manifest_cli(tmp_path):
    raw = manifest()
    f = tmp_path / "manifest.json"
    f.write_bytes(raw)
    cli = [sys.executable, str(ROOT / "scripts" / "app_image_manifest.py")]
    r = subprocess.run(cli + [str(f), MPATH], capture_output=True, text=True)
    assert (r.returncode, r.stdout) == (0, f"{COMMIT} {REF}\n")
    # the reviewer's call at 04829166 (a file and its own sha256) is no longer an accepted form
    r = subprocess.run(cli + [str(f), "0" * 64], capture_output=True, text=True)
    assert r.returncode == 1 and r.stdout == "" and "is not scans/" in r.stderr


# ------------------------------------------------------------------ deploy.sh against stubs

DOCKER = r'''#!/usr/bin/env python3
import json, os, sys
a = sys.argv[1:]
open(os.environ["STUB_LOG"], "a").write("docker " + " ".join(a) + "\n")
S = os.environ
if a[0] == "compose":
    env, rest, i = {}, [], 1
    while i < len(a):
        if a[i] == "-p": i += 2; continue
        if a[i] == "--env-file":
            for line in open(a[i + 1]):
                if "=" in line: k, v = line.rstrip("\n").split("=", 1); env[k] = v
            i += 2; continue
        rest.append(a[i]); i += 1
    sub = rest[0]
    if sub == "config":
        if S["COMPOSE"] == "build":
            app = {"build": {"context": "app-src"}, "image": "agos-app"}
        elif S["COMPOSE"] == "fixed":
            app = {"image": "ghcr.io/vxxxvy/all-hand:latest"}
        else:
            if "AGOS_APP_IMAGE" not in env: sys.exit("required variable AGOS_APP_IMAGE is missing a value")
            app = {"image": env["AGOS_APP_IMAGE"]}
        print(json.dumps({"services": {"app": app, "db": {"image": "pg"}}}))
    elif sub == "ps":
        print("cid-" + rest[-1] if "-q" in rest else "app running\ndb running")
    elif sub == "exec":
        if "db" in rest: print("-- dump")
        else: print({"runs_live": "0", "build.commit": S["COMMIT"], "environment.production": "True",
                     "environment.explicit": "True"}[rest[-1]])
elif a[0] == "inspect":
    print("2027-01-01T00:00:00Z" if "{{.Created}}" in a[2] else "sha256:img")
elif a[0] == "pull":
    pass
elif a[:2] == ["image", "inspect"]:
    f = a[3]
    if "revision" in f: print(S["LABEL"])
    elif "Config.Env" in f: print("PATH=/usr/bin\nAGOS_BUILD_COMMIT=" + S["ENVC"])
    else: print("sha256:img")
else:
    sys.exit("unexpected docker call: %r" % a)
'''
GIT = r'''#!/bin/sh
# app-src is a stub; the evidence archive is a real repository (the real git)
if [ "$1" = "-C" ] && [ "$2" = "$EVIDENCE" ]; then
  echo "git(evidence) $*" >> "$STUB_LOG"
  exec "$REAL_GIT" "$@"
fi
echo "git $*" >> "$STUB_LOG"
case "$*" in
  *rev-parse*) echo 0000000000000000000000000000000000000000 ;;
  *merge-base*) exit "$ANCESTOR" ;;
esac
exit 0
'''
GH = r'''#!/bin/sh
echo "gh $*" >> "$STUB_LOG"
[ "$1 $2" = "attestation verify" ] || exit 9
# only the digest CI built and signed verifies, and only with the flags of REVIEW_14 §3-3
[ "$3" = "oci://$GOOD_REF" ] || { echo "no attestations found for $3" >&2; exit 1; }
case "$*" in
  *"--repo vxxxvy/All-hand --signer-workflow vxxxvy/All-hand/.github/workflows/ci.yml --source-ref refs/heads/main --source-digest $COMMIT"*) exit "$ATTEST" ;;
esac
echo "unexpected flags: $*" >&2
exit 1
'''


def _evidence(tmp_path, good=True, fake_on="other"):
    """A bare All-hand-evidence and a clone of it: the branch evidence holds MPATH (a manifest of the CI digest)
    when good; the reviewer's fake manifest is committed on the branch fake_on ("evidence" or "other")."""
    real = shutil.which("git")
    bare = tmp_path / "remote" / "vxxxvy" / "All-hand-evidence.git"
    work = tmp_path / "ev-work"

    def g(*a, cwd=work):
        return subprocess.run([real, "-c", "user.email=x@x", "-c", "user.name=x", *a], cwd=cwd, check=True,
                              capture_output=True, text=True).stdout.strip()
    bare.parent.mkdir(parents=True)
    g("init", "-q", "--bare", str(bare), cwd=tmp_path)
    work.mkdir()
    g("init", "-q", "-b", "evidence")
    (work / "README").write_text("evidence\n")
    g("add", "-A")
    g("commit", "-qm", "init")
    if good:
        (work / MPATH).parent.mkdir(parents=True)
        (work / MPATH).write_bytes(manifest())
        g("add", "-A")
        g("commit", "-qm", "scan")
    good_commit = g("rev-parse", "HEAD")
    if fake_on == "other":
        g("checkout", "-qb", "other")
    (work / FAKE_PATH).parent.mkdir(parents=True, exist_ok=True)
    (work / FAKE_PATH).write_bytes(fake_manifest())
    g("add", "-A")
    g("commit", "-qm", "fake")
    fake_commit = g("rev-parse", "HEAD")
    g("remote", "add", "origin", str(bare))
    g("push", "-q", "origin", "evidence", *(["other"] if fake_on == "other" else []))
    return bare, good_commit, fake_commit


def deploy(tmp_path, *args, compose="template", label=COMMIT, envc=COMMIT, ancestor=0, attest=0, fake_on="other",
           script=ROOT / "scripts" / "deploy.sh"):
    d = tmp_path / "proj"
    (d / "app-src" / "scripts").mkdir(parents=True)
    shutil.copy(ROOT / "scripts" / "app_image_manifest.py", d / "app-src" / "scripts")
    (d / ".env").write_text("AGOS_ENV=production\n")
    (d / "docker-compose.yml").write_text("services: {}\n")
    bare, good_commit, fake_commit = _evidence(tmp_path, fake_on=fake_on)
    real = shutil.which("git")
    subprocess.run([real, "clone", "-q", "-b", "evidence", str(bare), str(d / "evidence")], check=True)
    (tmp_path / "fake_manifest.json").write_bytes(fake_manifest())
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    for name, body in (("docker", DOCKER), ("git", GIT), ("gh", GH), ("sudo", '#!/bin/sh\nexec "$@"\n'),
                       ("curl", "#!/bin/sh\necho '{\"status\":\"ok\"}'\n"), ("sleep", "#!/bin/sh\n")):
        (bin_ / name).write_text(body)
        (bin_ / name).chmod(0o755)
    log = tmp_path / "calls.log"
    log.write_text("")
    argv = [a.replace("@E", good_commit).replace("@F", fake_commit).replace("@P", MPATH).replace("@Q", FAKE_PATH)
            .replace("@M", str(tmp_path / "fake_manifest.json")) for a in args]
    env = dict(os.environ, PATH=f"{bin_}:{os.environ['PATH']}", AGOS_DIR=str(d), STUB_LOG=str(log), COMPOSE=compose,
               LABEL=label, ENVC=envc, COMMIT=COMMIT, ANCESTOR=str(ancestor), TMPDIR=str(tmp_path),
               EVIDENCE=str(d / "evidence"), REAL_GIT=real, GOOD_REF=REF, ATTEST=str(attest))
    for k in ("AGOS_DEPLOY_COPY", "BASH_ENV", "GH_TOKEN", "AGOS_EVIDENCE_DIR"):
        env.pop(k, None)
    r = subprocess.run(["bash", str(script), *argv], capture_output=True, text=True, env=env, timeout=120)
    return r, log.read_text(), d


def _built_or_started(calls):
    return [c for c in calls.splitlines() if re.search(r"^docker compose .*\b(build|up)\b", c)]


def test_deploy_without_a_manifest_is_refused_and_builds_nothing(tmp_path):
    r, calls, _ = deploy(tmp_path)
    assert r.returncode == 1 and "a deploy needs --evidence-commit" in r.stdout, r.stdout + r.stderr
    assert calls == ""  # refused before any docker or git call


def test_deploy_pulls_the_manifest_digest_and_never_builds(tmp_path):
    r, calls, d = deploy(tmp_path, "--evidence-commit", "@E", "--manifest-path", "@P")
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"docker pull -q {REF}" in calls
    lines = calls.splitlines()
    verify = [i for i, c in enumerate(lines) if c.startswith(f"gh attestation verify oci://{REF} ")]
    pull = [i for i, c in enumerate(lines) if c.startswith("docker pull")]
    assert verify and pull and verify[0] < pull[0], calls  # REVIEW_14 §3-3 item 1: verified before the pull
    assert f"git(evidence) -C {d / 'evidence'} merge-base --is-ancestor" in calls
    started = _built_or_started(calls)
    assert len(started) == 1 and "up -d --no-deps --pull never app" in started[0], started
    assert not any(re.search(r"\bbuild\b", c) for c in calls.splitlines() if c.startswith("docker compose"))
    assert f"git -C app-src checkout -q --detach {COMMIT}" in calls
    assert (d / "app-image.env").read_text() == f"AGOS_APP_IMAGE={REF}\n"
    assert f"image {REF}" in r.stdout


@pytest.mark.parametrize("kw, why", [
    ({"attest": 1}, "gh attestation verify refused"),
    ({"compose": "build"}, "builds the app on the server"),
    ({"compose": "fixed"}, "must be image: ${AGOS_APP_IMAGE"),
    ({"ancestor": 1}, "is not on origin/main"),
    ({"label": "2" * 40}, "is labelled revision"),
    ({"envc": "unknown"}, "does not carry AGOS_BUILD_COMMIT"),
])
def test_deploy_stops_before_replacing_the_app(tmp_path, kw, why):
    r, calls, d = deploy(tmp_path, "--evidence-commit", "@E", "--manifest-path", "@P", **kw)
    assert r.returncode == 1 and why in r.stdout + r.stderr, r.stdout + r.stderr
    assert _built_or_started(calls) == []
    assert not (d / "app-image.env").exists()


def test_check_with_a_manifest_validates_it_and_changes_nothing(tmp_path):
    r, calls, d = deploy(tmp_path, "--evidence-commit", "@E", "--manifest-path", "@P", "--check")
    assert r.returncode == 0 and "check only: nothing changed" in r.stdout, r.stdout + r.stderr
    assert _built_or_started(calls) == [] and "docker pull" not in calls
    assert "gh attestation verify" in calls  # --check verifies the provenance too
    assert not [c for c in calls.splitlines() if c.startswith("git -C app-src")]
    assert not (d / "app-image.env").exists() and not (d / "backups").exists()
    r, calls, _ = deploy(tmp_path / "b", "--evidence-commit", "@E", "--manifest-path", "@P", "--check", compose="build")
    assert r.returncode == 1 and "builds the app on the server" in r.stderr


def test_check_without_a_manifest_still_runs_the_old_pre_checks(tmp_path):
    r, calls, _ = deploy(tmp_path, "--check")
    assert r.returncode == 0 and "runs_live=0" in r.stdout, r.stdout + r.stderr
    assert _built_or_started(calls) == []


def test_unknown_argument_is_refused(tmp_path):
    r, calls, _ = deploy(tmp_path, "--evidence-commit", "@E", "--manifest-path", "@P", "--force")
    assert r.returncode == 1 and "unknown argument: --force" in r.stdout and calls == ""


# ------------------------------------------------------------------ REVIEW_14 §3-3 item 4: the fake manifest


def test_r14_the_operator_supplied_fake_manifest_is_refused(tmp_path):
    # the form of 04829166 (a file and its sha256) is no longer an argument
    r, calls, d = deploy(tmp_path, "--manifest", "@M", "--manifest-sha256", "0" * 64)
    assert r.returncode == 1 and "unknown argument: --manifest" in r.stdout and calls == ""


def test_r14_the_fake_manifest_off_the_evidence_branch_is_refused(tmp_path):
    r, calls, d = deploy(tmp_path, "--evidence-commit", "@F", "--manifest-path", "@Q")
    assert r.returncode == 1 and "is not on the branch evidence" in r.stdout, r.stdout + r.stderr
    assert "docker pull" not in calls and "gh attestation" not in calls and not (d / "app-image.env").exists()


def test_r14_the_fake_manifest_on_the_evidence_branch_is_refused_by_the_provenance_check(tmp_path):
    # even committed to the branch evidence, its digest sha256:abab... has no attestation by ci.yml on main
    r, calls, d = deploy(tmp_path, "--evidence-commit", "@F", "--manifest-path", "@Q", fake_on="evidence")
    assert r.returncode == 1 and "gh attestation verify refused" in r.stdout, r.stdout + r.stderr
    assert "ghcr.io/vxxxvy/all-hand@sha256:" + "ab" * 32 in calls
    assert "docker pull" not in calls and _built_or_started(calls) == [] and not (d / "app-image.env").exists()


@pytest.mark.parametrize("args, why", [
    (("--evidence-commit", "abc", "--manifest-path", "@P"), "full 40-character sha"),
    (("--evidence-commit", "@E", "--manifest-path", "/tmp/fake_manifest.json"), "--manifest-path must be"),
    (("--evidence-commit", "@E"), "a deploy needs --evidence-commit"),
    (("--evidence-commit", "@E", "--manifest-path", "@Q"), "is not in All-hand-evidence"),
])
def test_r14_evidence_arguments_are_checked_before_any_call(tmp_path, args, why):
    r, calls, d = deploy(tmp_path, *args)
    assert r.returncode == 1 and why in r.stdout, r.stdout + r.stderr
    assert "docker pull" not in calls and not (d / "app-image.env").exists()


def test_r14_an_evidence_clone_of_another_repository_is_refused(tmp_path):
    r, calls, d = deploy(tmp_path, "--evidence-commit", "@E", "--manifest-path", "@P", "--check")
    assert r.returncode == 0, r.stdout + r.stderr
    subprocess.run([shutil.which("git"), "-C", str(d / "evidence"), "remote", "set-url", "origin",
                    "https://github.com/someone/All-hand-evidence"], check=True)
    env_dir = d
    r2 = subprocess.run(["bash", str(ROOT / "scripts" / "deploy.sh"), "--check", "--evidence-commit", "1" * 40,
                         "--manifest-path", MPATH], capture_output=True, text=True, timeout=60,
                        env={k: v for k, v in dict(os.environ, AGOS_DIR=str(env_dir), PATH=f"{tmp_path / 'bin'}:"
                             f"{os.environ['PATH']}", STUB_LOG=str(tmp_path / "c2.log"), EVIDENCE=str(d / "evidence"),
                             REAL_GIT=shutil.which("git")).items() if k not in ("BASH_ENV", "AGOS_DEPLOY_COPY")})
    assert r2.returncode == 1 and "not vxxxvy/All-hand-evidence" in r2.stdout, r2.stdout + r2.stderr


# ------------------------------------------------------------------ CI publishes what deploy.sh pulls


def _job(name):
    text = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    m = re.search(rf"^  {re.escape(name)}:\n(.*?)(?=^  [a-z-]+:\n|\Z)", text, re.M | re.S)
    assert m, name
    return m.group(1)


def test_ci_pushes_the_app_image_only_from_main_after_test_and_supply_chain():
    j = _job("app-image")
    assert "needs: [test, supply-chain]" in j
    assert "if: github.event_name == 'push' && github.ref == 'refs/heads/main'" in j
    assert re.search(r"permissions:\n\s+contents: read\n\s+packages: write\n", j)
    assert "id-token" not in j and "attestations" not in j  # the job that runs the Dockerfile signs nothing
    assert "AGOS_BUILD_COMMIT=$GITHUB_SHA" in j and "org.opencontainers.image.revision=$GITHUB_SHA" in j
    assert 'ghcr.io/vxxxvy/all-hand' in j and "app-image.json" in j


def test_ci_signs_the_digest_from_a_job_that_runs_no_repository_code():
    j = _job("app-image-attest")
    assert "needs: app-image" in j and "actions/checkout" not in j and "run:" not in j
    assert "subject-digest: ${{ needs.app-image.outputs.digest }}" in j
    assert "subject-name: ghcr.io/vxxxvy/all-hand" in j
