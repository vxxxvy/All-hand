"""app/base_policy.py: a base image's findings are left out of the verdict ONLY when it is provably never run directly
and every final image built from it is scanned, bound to its digest, clean and free of the affected packages
(docs/security/VULN_POLICY.md section 3a). Most tests here are NEGATIVE: each shows one way a runtime image could try
to pass as a base, and that its findings stay counted.

The image names here are synthetic and built at run time, so this file is not itself a use of any real image."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from app import base_policy as bp
from app import image_inventory as ii
from app import vuln_gate as vg

ROOT = Path(__file__).resolve().parents[1]
D = "sha256:"
BASE = "baseos:1@" + D + "a" * 64          # a library-style image (docker.io/library/baseos:1)
FINAL_ID = D + "c" * 64
FINAL = "final@" + FINAL_ID


def make_repo(tmp_path: Path, dockerfile: str | None = None, extra: dict[str, str] | None = None,
              roles=("base",), consumers=("img/Dockerfile",)) -> Path:
    r = tmp_path / "r"
    (r / "security").mkdir(parents=True)
    (r / "img").mkdir()
    (r / ii.TARGETS_FILE).write_text(json.dumps({
        "schema": 2,
        "registry_images": [{"ref": BASE, "roles": list(roles), "consumers": list(consumers), "why": "test base"}],
        "built_images": [{"name": "final", "context": "img", "dockerfile": "Dockerfile", "build_args": []}],
        "reference_scan": {"exclude": []}}))
    (r / "img" / "Dockerfile").write_text(dockerfile if dockerfile is not None else f"FROM {BASE}\nRUN true\n")
    for rel, text in (extra or {}).items():
        (r / rel).parent.mkdir(parents=True, exist_ok=True)
        (r / rel).write_text(text)
    return r


def blocking(pkg="libfoo", ver="1.0", vid="CVE-2026-0001"):
    return {"id": vid, "severity": "High", "package": pkg, "version": ver, "fix_state": "fixed",
            "fix_versions": ["1.1"]}


def summary(final_blocking=(), final_waived=(), final_name=FINAL, final_id=FINAL_ID, base_blocking=None):
    base_blocking = [blocking()] if base_blocking is None else base_blocking
    targets = [{"name": BASE, "kind": "image", "blocking": list(base_blocking), "waived": [],
                "binding": {"imageID": D + "b" * 64}}]
    if final_name is not None:
        targets.append({"name": final_name, "kind": "image", "blocking": list(final_blocking),
                        "waived": list(final_waived), "binding": {"imageID": final_id}})
    total = sum(len(t["blocking"]) for t in targets)
    for t in targets:
        t["counts"] = {k: 0 for k in vg.SEVERITIES}
    return {"targets": targets, "blocking_total": total, "pass": total == 0, "policy": "docs/security/VULN_POLICY.md",
            "evaluated_on": "2026-12-16"}


def sboms(pkgs=(("libfoo", "1.1"), ("python", "3.12.13")), name=FINAL):
    return {name: {"artifacts": [{"id": f"p{i}", "name": n, "version": v} for i, (n, v) in enumerate(pkgs)]}}


def base_of(s):
    return next(t for t in s["targets"] if t["name"] == BASE)


# ------------------------------------------------------------------ the one case where a base is not counted
def test_build_only_base_with_clean_pinned_final_is_reported_but_not_counted(tmp_path):
    r = make_repo(tmp_path, extra={"docs/x.md": "The final image is built on baseos:1, pinned by digest.\n",
                                   "img/notes.sh": "# docker run baseos:1   (a comment runs nothing)\n"})
    s = bp.apply(summary(), r, sboms())
    b = base_of(s)
    assert b["counted"] is False and b["classification"]["role"] == "build-only base"
    assert b["classification"]["reasons"] == []
    assert len(b["blocking"]) == 1  # still listed: the base's results stay visible
    assert s["blocking_total"] == 0 and s["blocking_uncounted_base"] == 1 and s["pass"] is True
    md = vg.render_markdown(s)
    assert "NOT counted: build-only base" in md and "CVE-2026-0001" in md


def test_copy_from_and_multistage_are_build_inputs(tmp_path):
    df = f"FROM {BASE} AS build\nRUN make\nFROM scratch\nCOPY --from={BASE} /etc/os-release /x\n"
    r = make_repo(tmp_path, dockerfile=df)
    assert bp.usage(r, BASE)["direct"] == []


# ------------------------------------------------------------------ NEGATIVE: run directly somewhere
TAG = "baseos:1"


@pytest.mark.parametrize("rel,text,where", [
    # the toolsmith pattern: the image as a runtime default in Python (by digest)
    ("app/toolsmith.py", f'DEFAULT_IMAGE = "{BASE}"\n', "app/toolsmith.py:1"),
    # by tag only (the digest-based inventory cannot see this one)
    ("app/runner.py", f'IMAGE = "{TAG}"\n', "app/runner.py:1"),
    # docker run in a workflow step
    (".github/workflows/ci.yml", f"jobs:\n  t:\n    steps:\n      - run: docker run --rm {TAG} true\n",
     ".github/workflows/ci.yml:4"),
    # a workflow service container
    (".github/workflows/svc.yml", f"jobs:\n  t:\n    services:\n      db:\n        image: {BASE}\n",
     ".github/workflows/svc.yml:5"),
    # a restore script, with the docker.io/library prefix
    ("deploy/restore-check.sh", f"#!/bin/sh\ndocker run -d docker.io/library/{TAG} sleep 1\n",
     "deploy/restore-check.sh:2"),
    # compose
    ("deploy/compose.yml", f"services:\n  x:\n    image: index.docker.io/library/{TAG}\n", "deploy/compose.yml:3"),
    # an integration test that represents runtime
    ("tests/integration/roundtrip.sh", f"docker run {TAG}\n", "tests/integration/roundtrip.sh:1"),
    # an operator command in Markdown
    ("deploy/RUNBOOK.md", f"    docker run --rm {TAG} pg_restore ...\n", "deploy/RUNBOOK.md:1"),
])
def test_any_direct_use_keeps_the_base_counted(tmp_path, rel, text, where):
    r = make_repo(tmp_path, extra={rel: text})
    use = bp.usage(r, BASE)
    assert any(d.startswith(where + ": direct use") for d in use["direct"]), use
    c = bp.classify(BASE, ["base"], use, ["final"], base_of(summary()), {t["name"]: t for t in summary()["targets"]},
                    sboms())
    assert c["counted"] is True and any(where in x for x in c["reasons"])


def test_digest_use_outside_dockerfiles_also_fails_the_inventory(tmp_path):
    """By digest, a runtime use is caught twice: the inventory (consumers differ) makes apply() fail closed."""
    r = make_repo(tmp_path, extra={"app/toolsmith.py": f'DEFAULT_IMAGE = "{BASE}"\n'})
    with pytest.raises(ValueError, match="inventory is not clean"):
        bp.apply(summary(), r, sboms())


def test_declared_direct_role_keeps_the_base_counted_even_if_unused(tmp_path):
    r = make_repo(tmp_path, roles=("base", "direct"))
    s = bp.apply(summary(), r, sboms())
    assert base_of(s)["counted"] is True and s["pass"] is False and s["blocking_total"] == 1


def test_docker_run_inside_a_built_dockerfile_is_a_direct_use(tmp_path):
    df = f"FROM {BASE}\nRUN docker run --rm {TAG} true\n"
    use = bp.usage(make_repo(tmp_path, dockerfile=df), BASE)
    assert any(d.startswith("img/Dockerfile:2: direct use") for d in use["direct"])


def test_dockerfile_of_no_declared_built_image_is_not_a_scanned_final(tmp_path):
    r = make_repo(tmp_path, extra={"other/Dockerfile": f"FROM {BASE}\n"})
    use = bp.usage(r, BASE)
    assert any(d.startswith("other/Dockerfile:1: Dockerfile of no declared built image") for d in use["direct"])


def test_continuation_line_is_not_a_from_line(tmp_path):
    df = f"FROM {BASE}\nRUN echo start \\\n    && docker pull {TAG}\n"
    use = bp.usage(make_repo(tmp_path, dockerfile=df), BASE)
    assert any(d.startswith("img/Dockerfile:3") for d in use["direct"])


# ------------------------------------------------------------------ NEGATIVE: the final image does not prove it
def test_final_image_not_scanned(tmp_path):
    s = bp.apply(summary(final_name=None), make_repo(tmp_path), {})
    assert base_of(s)["counted"] is True and "final image final is not scanned in this run" in \
        base_of(s)["classification"]["reasons"] and s["pass"] is False


def test_final_image_not_bound_to_its_digest(tmp_path):
    s = bp.apply(summary(final_id=D + "d" * 64), make_repo(tmp_path), sboms())
    assert base_of(s)["counted"] is True and any("not bound to its image id" in x
                                                 for x in base_of(s)["classification"]["reasons"])


def test_final_bound_through_repo_digest_counts_as_bound(tmp_path):
    """containerd image store: the built image's id is its manifest digest, recorded by Syft in repoDigests
    (measured in CI run 49758843733). Same acceptance as vuln_gate.bind_image."""
    s = summary(final_id=D + "9" * 64)
    s["targets"][1]["binding"]["repoDigests"] = [FINAL]
    s = bp.apply(s, make_repo(tmp_path), sboms())
    assert base_of(s)["counted"] is False
    s = summary(final_id=D + "9" * 64)
    s["targets"][1]["binding"]["repoDigests"] = ["final@" + D + "8" * 64]  # another image
    assert base_of(bp.apply(s, make_repo(tmp_path / "2"), sboms()))["counted"] is True


def test_final_image_with_blocking_findings(tmp_path):
    s = bp.apply(summary(final_blocking=[blocking("libbar", "2.0", "CVE-2026-0002")]), make_repo(tmp_path), sboms())
    assert base_of(s)["counted"] is True and s["blocking_total"] == 2


def test_final_image_clean_only_through_an_exception(tmp_path):
    s = bp.apply(summary(final_waived=[{**blocking("libbar", "2.0"), "exception": "o/r#1"}]), make_repo(tmp_path),
                 sboms())
    assert base_of(s)["counted"] is True and any("exception" in x for x in base_of(s)["classification"]["reasons"])


def test_affected_package_still_present_in_the_final_image(tmp_path):
    """0 blocking in the final is not enough: the vulnerable package of the base must not be in the final at all
    (e.g. a finding the final's scan rates differently, or that a catalogue gap hides)."""
    s = bp.apply(summary(), make_repo(tmp_path), sboms(pkgs=(("libfoo", "1.0"),)))
    assert base_of(s)["counted"] is True
    assert any("still contains affected package(s) libfoo 1.0" in x for x in base_of(s)["classification"]["reasons"])


def test_final_image_without_sbom(tmp_path):
    s = bp.apply(summary(), make_repo(tmp_path), {})
    assert base_of(s)["counted"] is True


def test_base_target_missing_from_the_run_fails_closed(tmp_path):
    s = summary()
    s["targets"] = s["targets"][1:]
    with pytest.raises(ValueError, match="not in this run"):
        bp.apply(s, make_repo(tmp_path), sboms())


def test_non_base_targets_are_always_counted(tmp_path):
    r = make_repo(tmp_path, roles=("direct",), consumers=("app/run.py",),
                  extra={"app/run.py": f'I = "{BASE}"\n'}, dockerfile="FROM scratch\n")
    s = bp.apply(summary(), r, sboms())
    assert base_of(s)["counted"] is True and base_of(s)["classification"]["role"] == "runtime"


# ------------------------------------------------------------------ the real repository
def test_real_repo_python_slim_is_now_build_only():
    """Owner decision 2026-12-18: app/toolsmith.py runs agos-toolsmith, CI builds it instead of pulling the base, so
    the Python base is used only on FROM lines. Any new direct use (code, test, workflow, doc command) makes it
    counted again: bp.usage finds it and this test fails, in front of the reviewer."""
    data = ii.load_targets(ROOT)
    py = next(t for t in data["registry_images"] if t["ref"].startswith("python:"))
    assert py["roles"] == ["base"]
    use = bp.usage(ROOT, py["ref"], data)
    assert use["direct"] == [], use["direct"]
    assert sorted(use["dockerfiles"]) == ["Dockerfile", "sandbox_worker/Dockerfile", "toolsmith_runtime/Dockerfile"]


def test_real_repo_direct_images_are_never_classified_as_base():
    data = ii.load_targets(ROOT)
    for t in data["registry_images"]:
        if "direct" in t["roles"]:
            c = bp.classify(t["ref"], t["roles"], {"direct": [], "dockerfiles": ["x"]}, ["x"], {"blocking": []},
                            {}, {})
            assert c["counted"] is True, t["ref"]


# ------------------------------------------------------------------ end to end through the gate's CLI
def _w(p: Path, obj) -> Path:
    p.write_text(json.dumps(obj))
    return p


def _meta(image_id, repo=None):
    return {"imageID": image_id, "manifestDigest": D + "e" * 64,
            "repoDigests": [f"index.docker.io/library/baseos@{repo}"] if repo else []}


def _report(meta, *matches):
    from test_vuln_gate import descriptor  # noqa: PLC0415
    return {"matches": list(matches), "descriptor": descriptor(), "source": {"type": "image", "target": meta}}


def _cli(tmp_path, r, final_pkgs):
    from test_vuln_gate import scanner_args  # noqa: PLC0415
    bmeta, fmeta = _meta(D + "b" * 64, BASE.split("@")[1]), _meta(FINAL_ID)
    files = [{"id": "f0", "location": {"path": "/bin/sh"}}]
    bsb = _w(tmp_path / "b.syft.json", {"schema": {"version": "16"}, "files": files,
                                        "artifacts": [{"id": "p1", "name": "libfoo", "version": "1.0"}],
                                        "source": {"type": "image", "metadata": bmeta}})
    m = {"vulnerability": {"id": "CVE-2026-0001", "severity": "High", "fix": {"state": "fixed", "versions": ["1.1"]}},
         "artifact": {"id": "p1", "name": "libfoo", "version": "1.0", "type": "deb"}}
    brp = _w(tmp_path / "b.grype.json", _report(bmeta, m))
    fsb = _w(tmp_path / "f.syft.json", {"schema": {"version": "16"}, "files": files,
                                        "artifacts": [{"id": f"q{i}", "name": n, "version": v}
                                                      for i, (n, v) in enumerate(final_pkgs)],
                                        "source": {"type": "image", "metadata": fmeta}})
    frp = _w(tmp_path / "f.grype.json", _report(fmeta))
    out = tmp_path / "sum.json"
    args = [f"--image={BASE}={bsb}={brp}", f"--image={FINAL}={fsb}={frp}",
            "--require-targets", str(r / ii.TARGETS_FILE), "--base-policy", str(r),
            "--exceptions", str(ROOT / "security/vuln-exceptions.json"),
            "--approvers", str(ROOT / "security/vuln-approvers.json"), "--today", "2026-12-16",
            "--summary-json", str(out)] + scanner_args(tmp_path)
    return args, out


def test_cli_base_policy_end_to_end(tmp_path):
    r = make_repo(tmp_path)
    args, out = _cli(tmp_path, r, [("libfoo", "1.1")])
    assert vg.main(args) == 0
    s = json.loads(out.read_text())
    assert s["blocking_uncounted_base"] == 1 and base_of(s)["blocking"][0]["id"] == "CVE-2026-0001"
    # same reports, the affected version is still in the final image: FAIL
    args, _ = _cli(tmp_path, r, [("libfoo", "1.0")])
    assert vg.main(args) == 1
    # same reports, the base is now run directly by tag somewhere: FAIL
    (r / "app").mkdir()
    (r / "app" / "toolsmith.py").write_text(f'DEFAULT_IMAGE = "{TAG}"\n')
    args, _ = _cli(tmp_path, r, [("libfoo", "1.1")])
    assert vg.main(args) == 1
    # without the policy flag nothing changes: every blocking finding counts
    args, _ = _cli(tmp_path, make_repo(tmp_path / "2"), [("libfoo", "1.1")])
    i = args.index("--base-policy")
    assert vg.main(args[:i] + args[i + 2:]) == 1
    # the policy without full target coverage: fail closed
    j = args.index("--require-targets")
    assert vg.main(args[:j] + args[j + 2:]) == 2
