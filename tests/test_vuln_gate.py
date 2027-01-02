"""app/vuln_gate.py: the deterministic Critical/High gate and the time-bound exception rules
(docs/security/VULN_POLICY.md). Offline, no scanner needed: Grype JSON is synthesised."""
from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path

import pytest

from app import vuln_gate as vg

ROOT = Path(__file__).resolve().parents[1]
TODAY = dt.date(2026, 12, 13)
APPROVERS = frozenset({"vxxxvy"})


def match(vid, sev, pkg="cryptography", ver="44.0.0", fix="fixed", versions=("50.0.0",)):
    return {"vulnerability": {"id": vid, "severity": sev, "fix": {"state": fix, "versions": list(versions)}},
            "artifact": {"name": pkg, "version": ver, "type": "python"}}


DEFAULT_IGNORE = json.loads((Path(__file__).parent / "fixtures" / "grype_0.122.1_default_ignore.json")
                            .read_text(encoding="utf-8"))
DB_STATUS = {"schemaVersion": "v6.1.10", "built": "2026-12-12T00:00:00Z", "valid": True,
             "from": "https://grype.anchore.io/databases/v6/vulnerability-db_v6.1.10_x.tar.zst?checksum=sha256%3Aab"}


def descriptor(**over):
    d = {"name": "grype", "version": "0.122.1", "timestamp": "2026-12-12T01:00:00Z",
         "db": {"status": {**DB_STATUS, "path": "/x/vulnerability.db"}},
         "configuration": {"only-fixed": False, "only-notfixed": False, "ignore-wontfix": "", "exclude": [],
                           "vex-documents": [], "vex-add": [], "ignore": DEFAULT_IGNORE}}
    d.update(over)
    return d


def report(*matches):
    return {"matches": list(matches), "descriptor": descriptor()}


def scanner_args(tmp_path):
    db = tmp_path / "db-status.json"
    db.write_text(json.dumps(DB_STATUS), encoding="utf-8")
    return ["--scanner-version", "0.122.1", "--scanner-db", str(db)]


IMG = "alpine:3.22@sha256:" + "3" * 64


def exc(**kw):
    base = {"id": "CVE-1", "package": "cryptography", "version": "44.0.0", "target": "source", "scope": ["ci"],
            "reason": "no fix compatible yet; not reachable", "compensating_controls": "egress denied; no TLS server",
            "owner": "vxxxvy", "created": "2026-12-01", "review_by": "2027-01-01", "expires": "2027-01-15",
            "approved_by": "vxxxvy", "approval_ref": "reeveero-tech/All-hand#999"}
    base.update(kw)
    return base


def run(targets, exceptions=(), today=TODAY):
    return vg.evaluate(targets, list(exceptions), APPROVERS, today)


# ---- severity policy -------------------------------------------------------------------------------

def test_clean_report_passes():
    s = run([("src", "source", report(match("CVE-9", "Medium"), match("CVE-8", "Low")))])
    assert s["pass"] and s["blocking_total"] == 0
    assert s["targets"][0]["counts"]["Medium"] == 1


@pytest.mark.parametrize("kind", ["source", "image"])
@pytest.mark.parametrize("fix", ["fixed", "not-fixed", "wont-fix", "unknown"])
def test_critical_always_blocks(kind, fix):
    s = run([("t", kind, report(match("CVE-1", "Critical", fix=fix)))])
    assert not s["pass"] and s["blocking_total"] == 1


@pytest.mark.parametrize("fix", ["fixed", "not-fixed", "wont-fix", "unknown"])
def test_high_in_source_blocks_with_or_without_fix(fix):
    assert not run([("t", "source", report(match("CVE-1", "High", fix=fix)))])["pass"]


def test_high_in_image_blocks_only_when_fixable():
    assert not run([("img", "image", report(match("CVE-1", "High", fix="fixed")))])["pass"]
    s = run([("img", "image", report(match("CVE-1", "High", fix="not-fixed")))])
    assert s["pass"] and s["targets"][0]["counts"]["High"] == 1  # still reported


@pytest.mark.parametrize("sev", ["Medium", "Low", "Negligible", "Unknown", None, "weird"])
def test_lower_severities_never_block(sev):
    assert run([("t", "source", report(match("CVE-1", sev)))])["pass"]


def test_duplicate_locations_count_once():
    s = run([("t", "source", report(match("CVE-1", "High"), match("CVE-1", "High")))])
    assert s["blocking_total"] == 1


def test_blocking_in_any_target_fails_the_whole_gate():
    s = run([("src", "source", report()), ("img", "image", report(match("CVE-1", "Critical")))])
    assert not s["pass"] and s["blocking_total"] == 1


# ---- exceptions ------------------------------------------------------------------------------------

def test_active_exception_waives_and_is_recorded():
    s = run([("t", "source", report(match("CVE-1", "High")))], [exc()])
    assert s["pass"]
    assert s["targets"][0]["waived"][0]["exception"] == "reeveero-tech/All-hand#999"
    assert s["exceptions"][0] == {"approval_ref": "reeveero-tech/All-hand#999", "id": "CVE-1",
                                  "package": "cryptography", "status": "active", "used": True}
    assert s["scope"] == "ci"


@pytest.mark.parametrize("override,status", [
    ({"approved_by": ""}, "not-approved"),
    ({"approved_by": "someone-else"}, "not-approved"),
    ({"approved_by": "perplexity-bot"}, "not-approved"),
    ({"approval_ref": " "}, "no-approval-ref"),
    ({"approval_ref": "looks fine"}, "bad-approval-ref"),
    ({"approval_ref": "reeveero-tech/All-hand#0"}, "bad-approval-ref"),
    ({"reason": ""}, "no-reason"),
    ({"compensating_controls": " "}, "no-compensating-controls"),
    ({"owner": ""}, "no-owner"),
    ({"id": " "}, "no-id"),
    ({"version": ""}, "no-version"),
    ({"created": "2026-10-01", "review_by": "2026-11-01", "expires": "2026-12-12"}, "expired"),
    ({"created": "2026-12-20", "review_by": "2026-12-30", "expires": "2027-01-10"}, "not-yet-valid"),
    ({"created": "2026-12-01", "expires": "2027-03-02"}, "longer-than-90-days"),
    ({"created": "2026-12-10", "expires": "2026-12-01"}, "expires-before-created"),
    ({"review_by": "2027-02-01"}, "review-outside-validity"),
    ({"review_by": "2026-11-30"}, "review-outside-validity"),
    ({"review_by": "2026-12-12"}, "review-overdue"),
])
def test_inactive_exception_does_not_waive(override, status):
    s = run([("t", "source", report(match("CVE-1", "High")))], [exc(**override)])
    assert not s["pass"]
    assert s["exceptions"][0]["status"] == status and s["exceptions"][0]["used"] is False


def test_exactly_90_days_is_allowed_and_expiry_day_is_inclusive():
    e = exc(created="2026-10-01", review_by="2026-12-30", expires="2026-12-30")
    assert (dt.date(2026, 12, 30) - dt.date(2026, 10, 1)).days == 90
    assert run([("t", "source", report(match("CVE-1", "High")))], [e], today=dt.date(2026, 12, 30))["pass"]
    assert not run([("t", "source", report(match("CVE-1", "High")))], [e], today=dt.date(2026, 12, 31))["pass"]


def test_exception_must_match_id_package_version_target_exactly():
    r = report(match("CVE-1", "High"))
    assert run([("t", "source", r)], [exc()])["pass"]
    assert not run([("t", "source", r)], [exc(id="CVE-2")])["pass"]
    assert not run([("t", "source", r)], [exc(package="openssl")])["pass"]
    assert not run([("t", "source", r)], [exc(version="43.0.0")])["pass"]
    crit = report(match("CVE-1", "Critical"))
    assert run([(IMG, "image", crit)], [exc(target=IMG)])["pass"]
    assert not run([(IMG, "image", crit)], [exc(target="source")])["pass"]
    other = "alpine:3.22@sha256:" + "4" * 64  # same image name, another digest
    assert not run([(other, "image", crit)], [exc(target=IMG)])["pass"]
    assert not run([("t", "source", r)], [exc(target=IMG)])["pass"]


def test_one_image_exception_does_not_cover_other_images():
    crit = report(match("CVE-1", "Critical"))
    other = "example.org/other:1@sha256:" + "5" * 64
    s = run([(IMG, "image", crit), (other, "image", crit)], [exc(target=IMG)])
    assert not s["pass"] and s["blocking_total"] == 1


def test_exception_applies_only_in_its_scope():
    r = report(match("CVE-1", "High"))
    assert run([("t", "source", r)], [exc(scope=["ci"])])["pass"]
    assert not vg.evaluate([("t", "source", r)], [exc(scope=["ci"])], APPROVERS, TODAY, "production")["pass"]
    assert vg.evaluate([("t", "source", r)], [exc(scope=["ci", "production"])], APPROVERS, TODAY, "production")["pass"]
    with pytest.raises(vg.GateInputError):
        vg.evaluate([("t", "source", r)], [], APPROVERS, TODAY, "prod")


@pytest.mark.parametrize("override", [
    {"target": None}, {"target": ""}, {"target": "image"}, {"target": "*"}, {"target": "alpine:3.22"},
    {"target": "image:alpine"}, {"target": "alpine:3.22@sha256:abc"}, {"scope": []}, {"scope": "ci"},
    {"scope": ["ci", "ci"]}, {"scope": ["prod"]}, {"version": None}, {"review_by": "soon"},
])
def test_blanket_or_malformed_exception_is_an_input_error(override):
    with pytest.raises(vg.GateInputError):
        run([("t", "source", report(match("CVE-1", "High")))], [exc(**override)])


@pytest.mark.parametrize("missing", vg.REQUIRED_EXC_FIELDS)
def test_every_exception_field_is_mandatory(missing):
    e = exc()
    del e[missing]
    with pytest.raises(vg.GateInputError, match="lacks"):
        run([("t", "source", report(match("CVE-1", "High")))], [e])


def test_one_exception_does_not_waive_other_findings():
    s = run([("t", "source", report(match("CVE-1", "High"), match("CVE-2", "High")))], [exc()])
    assert not s["pass"] and [b["id"] for b in s["targets"][0]["blocking"]] == ["CVE-2"]


# ---- fail closed on bad input ----------------------------------------------------------------------

def test_malformed_report_is_an_input_error():
    with pytest.raises(vg.GateInputError):
        run([("t", "source", {"no": "matches"})])
    with pytest.raises(vg.GateInputError):
        run([("t", "source", {"matches": [{"vulnerability": {}}]})])
    with pytest.raises(vg.GateInputError):
        run([("t", "weird-kind", report())])


@pytest.mark.parametrize("content", [
    "{}", '{"exceptions": {}}', '{"exceptions": ["x"]}',
    '{"exceptions": [{"id": "CVE-1"}]}',
    json.dumps({"exceptions": [exc(expires="next month")]}),
    json.dumps({"exceptions": [exc(target="prod")]}),
    json.dumps({"exceptions": [exc(target="image")]}),
    json.dumps({"exceptions": [{k: v for k, v in exc().items() if k != "compensating_controls"}]}),
])
def test_malformed_exceptions_file_exits_2(tmp_path, content):
    rp = tmp_path / "r.json"
    rp.write_text(json.dumps(report()))
    ep = tmp_path / "e.json"
    ep.write_text(content)
    good = tmp_path / "good.json"
    good.write_text('{"exceptions": []}')
    base = ["--target", f"t=source={rp}", "--approvers", str(ROOT / "security/vuln-approvers.json"),
            "--today", "2026-12-13"] + scanner_args(tmp_path)
    assert vg.main(base + ["--exceptions", str(good)]) == 0       # the same call is valid with a good file
    assert vg.main(base + ["--exceptions", str(ep)]) == 2


def test_cli_exit_codes_and_summary_binding(tmp_path):
    ok, bad = tmp_path / "ok.json", tmp_path / "bad.json"
    ok.write_text(json.dumps(report(match("CVE-1", "Medium"))))
    bad.write_text(json.dumps(report(match("CVE-1", "Critical"))))
    common = scanner_args(tmp_path) + ["--exceptions", str(ROOT / "security/vuln-exceptions.json"),
              "--approvers", str(ROOT / "security/vuln-approvers.json"), "--today", "2026-12-13"]
    out = tmp_path / "s.json"
    assert vg.main(["--target", f"src=source={ok}", "--commit", "abc123", "--summary-json", str(out)] + common) == 0
    s = json.loads(out.read_text())
    assert s["commit"] == "abc123" and s["targets"][0]["report_sha256"] == vg.sha256_file(ok)
    assert s["targets"][0]["scanner"] == {"name": "grype", "version": "0.122.1", "db_built": "2026-12-12T00:00:00Z"}
    assert vg.main(["--target", f"src=source={bad}"] + common) == 1
    assert vg.main(["--target", f"img=image={bad}"] + common) == 2  # images must come with their SBOM (--image)
    assert vg.main(["--target", "nonsense"] + common) == 2
    assert vg.main(common) == 2


def test_summary_is_redacted():
    """The public summary carries ids, packages and counts, never file paths or locations from the report."""
    m = match("CVE-1", "Critical")
    m["artifact"]["locations"] = [{"path": "/home/runner/secret/path/requirements.txt"}]
    s = run([("t", "source", report(m))])
    assert "/home/runner" not in json.dumps(s) and "/home/runner" not in vg.render_markdown(s)


# ---- the committed policy files --------------------------------------------------------------------

def test_committed_exceptions_and_approvers_are_valid():
    excs = vg.load_exceptions(ROOT / "security/vuln-exceptions.json")
    approvers = vg.load_approvers(ROOT / "security/vuln-approvers.json")
    assert approvers == {"vxxxvy"}  # the owner only; the execution account must never approve
    assert excs == []  # no exception is in force: only the owner can approve one (BASELINE 5.8)


def test_ci_pins_the_scanners_by_checksum():
    ci = (ROOT / ".github/workflows/ci.yml").read_text()
    for key in ("SYFT_VERSION", "SYFT_SHA256", "GRYPE_VERSION", "GRYPE_SHA256"):
        assert f"{key}:" in ci
    assert "python -m app.vuln_gate" in ci
    job = ci.split("\n  supply-chain:")[1].split("\n  evidence-attest:")[0]
    # directive 5/9: the raw evidence is kept as a downloadable artifact bound to commit and run, also on failure.
    # The repository is public, so the job must hold no secret that a log or report could carry into the artifact.
    assert "secrets." not in job, "the supply-chain job publishes its evidence: it must not see any secret"
    up = job.split("uses: actions/upload-artifact@")
    assert len(up) == 2, "exactly one evidence upload"
    assert re.match(r"[0-9a-f]{40} ", up[1]), "upload-artifact pinned by full commit SHA"
    step = up[0].rsplit("- name:", 1)[1] + up[1].split("\n      - ", 1)[0]
    assert "if: always()" in step
    assert "name: supply-chain-evidence-${{ github.sha }}-run${{ github.run_id }}-${{ github.run_attempt }}" in step
    for pat in ("path: ${{ runner.temp }}/sc/\n", "if-no-files-found: error"):
        assert pat in step
    assert "run-manifest.json" in job and "not a signature" in job and "pr_head_sha" in job
    assert "id-token" not in job and "attestations" not in job, "the job that runs repository code cannot sign"


def _job_permissions(job):
    block = job.split("    permissions:\n", 1)[1]
    out = {}
    for line in block.splitlines():
        if not line.startswith("      ") or line.startswith("       "):
            break
        k, v = line.strip().split(": ")
        out[k] = v
    return out


def test_evidence_provenance_is_signed_by_a_separate_job_that_runs_no_repository_code():
    """Directive 2.6: the signing privilege is separate from building and scanning. The attesting job re-verifies the
    artifact digest and every file against run-manifest.json and the run, then signs; it never checks out the repo."""
    ci = (ROOT / ".github/workflows/ci.yml").read_text()
    sc = ci.split("\n  supply-chain:")[1].split("\n  evidence-attest:")[0]
    att = ci.split("\n  evidence-attest:")[1].split("\n  # AUDIT_24 G-H3")[0]  # the jobs after it are G-H3's
    assert _job_permissions(sc) == {"contents": "read"}
    assert _job_permissions(att) == {"actions": "read", "id-token": "write", "attestations": "write"}
    assert "id-token" not in ci.split("\n  supply-chain:")[0], "no other job may get an OIDC token"
    assert "needs: supply-chain" in att and "always()" in att
    assert "head.repo.full_name == github.repository" in att
    assert "actions/checkout" not in att and "secrets." not in att and "pip " not in att
    uses = re.findall(r"uses: (\S+)", att)
    assert uses == ["actions/attest-build-provenance@4d101475d8b20a2381f78447822ac1eab6504dd8"]
    assert "evidence-digest: ${{ steps.evidence.outputs.artifact-digest }}" in sc
    assert 'echo "${EVIDENCE_DIGEST}  evidence.zip" | sha256sum -c -' in att
    for check in ('"not this run"', '"files differ from the manifest"', 'm["files_sha256"][f]'):
        assert check in att
    assert "subject-path: ${{ runner.temp }}/ev/*" in att
    assert "not independent of\n  # repository writers" in ci or "not independent of repository writers" in ci


# The weak check that lived here (only "", .py, .sh, .yml, .yaml; tests/ skipped) is replaced by
# app/image_inventory.py + tests/test_image_inventory.py (docs/readiness/BASELINE.md findings 5.1, 5.2).


# ---- image binding: SBOM <-> report <-> digest (BASELINE 5.1) --------------------------------------

IMG_ID = "sha256:" + "1" * 64
MAN = "sha256:" + "2" * 64
REPO_D = "3" * 64
REF = f"alpine:3.22@sha256:{REPO_D}"


def meta(image_id=IMG_ID, repo=REPO_D, man=MAN):
    return {"imageID": image_id, "manifestDigest": man, "repoDigests": [f"index.docker.io/library/alpine@sha256:{repo}"]}


def sbom(ids=("p1", "p2"), files=("/bin/sh",), claimed=(), digests=None, **kw):
    arts = [{"id": i} for i in ids] + [{"id": f"c{n}", "locations": [{"path": c}]} for n, c in enumerate(claimed)]
    digests = digests or {}
    return {"schema": {"version": "16.1.13"}, "artifacts": arts,
            "files": [{"id": f"f{n}", "location": {"path": f},
                       **({"digests": [{"algorithm": "sha256", "value": digests[f]}]} if f in digests else {})}
                      for n, f in enumerate(files)],
            "source": {"type": "image", "metadata": meta(**kw)}}


def img_report(*matches, **kw):
    r = report(*matches)
    r["source"] = {"type": "image", "target": meta(**kw)}
    return r


def amatch(vid, sev, aid="p1", **kw):
    m = match(vid, sev, **kw)
    m["artifact"]["id"] = aid
    return m


def test_bound_image_passes_binding():
    b = vg.bind_image(REF, sbom(), img_report(amatch("CVE-1", "Medium")))
    assert b["imageID"] == IMG_ID and b["repoDigests"][0].endswith(REPO_D)


def test_built_image_binds_by_image_id():
    vg.bind_image(f"all-hand@{IMG_ID}", sbom(), img_report())
    with pytest.raises(vg.GateInputError, match="digest mismatch"):
        vg.bind_image("all-hand@sha256:" + "9" * 64, sbom(), img_report())


@pytest.mark.parametrize("name", ["alpine:3.22", "alpine@sha256:abc", f"alpine:3.22@sha512:{REPO_D}"])
def test_tag_or_malformed_digest_is_refused(name):
    with pytest.raises(vg.GateInputError):
        vg.bind_image(name, sbom(), img_report())


def test_substituted_digest_is_refused():
    with pytest.raises(vg.GateInputError, match="digest mismatch"):
        vg.bind_image(f"alpine:3.22@sha256:{'4' * 64}", sbom(), img_report())


def test_sbom_of_another_image_is_refused():
    with pytest.raises(vg.GateInputError, match="digest mismatch"):
        vg.bind_image(REF, sbom(repo="5" * 64, image_id="sha256:" + "5" * 64), img_report())


def test_report_of_another_image_is_refused():
    with pytest.raises(vg.GateInputError, match="another image"):
        vg.bind_image(REF, sbom(), img_report(image_id="sha256:" + "6" * 64))
    with pytest.raises(vg.GateInputError, match="another image"):
        vg.bind_image(REF, sbom(), img_report(man="sha256:" + "7" * 64))


def test_report_not_derived_from_this_sbom_is_refused():
    with pytest.raises(vg.GateInputError, match="not in the SBOM"):
        vg.bind_image(REF, sbom(ids=("p1",)), img_report(amatch("CVE-1", "High", aid="zz")))


@pytest.mark.parametrize("bad", [{}, {"source": {"type": "directory"}}, {"source": {"type": "image", "metadata": {}}},
                                 {"artifacts": [], "source": {"type": "image", "metadata": meta()}}])
def test_missing_or_broken_sbom_is_refused(bad):
    with pytest.raises(vg.GateInputError):
        vg.bind_image(REF, bad, img_report())


def test_direct_scan_must_not_find_more_than_the_sbom_scan():
    rep = img_report(amatch("CVE-1", "High"))
    vg.bind_image(REF, sbom(), rep, img_report(amatch("CVE-1", "High")))
    with pytest.raises(vg.GateInputError, match="SBOM scan missed"):
        vg.bind_image(REF, sbom(), rep, img_report(amatch("CVE-1", "High"), amatch("CVE-2", "Critical")))
    with pytest.raises(vg.GateInputError, match="another image"):
        vg.bind_image(REF, sbom(), rep, img_report(image_id="sha256:" + "8" * 64))


def _write(tmp_path, name, obj):
    p = tmp_path / name
    p.write_text(json.dumps(obj))
    return p


def _targets_file(tmp_path, regs=(REF,), built=("all-hand",)):
    return _write(tmp_path, "t.json", {"registry_images": [{"ref": r} for r in regs],
                                       "built_images": [{"name": b} for b in built]})


def test_cli_image_binding_and_coverage(tmp_path):
    common = scanner_args(tmp_path) + ["--exceptions", str(ROOT / "security/vuln-exceptions.json"),
              "--approvers", str(ROOT / "security/vuln-approvers.json"), "--today", "2026-12-13"]
    sb, rp = _write(tmp_path, "s.json", sbom()), _write(tmp_path, "r.json", img_report(amatch("CVE-1", "Medium")))
    crit = _write(tmp_path, "c.json", img_report(amatch("CVE-1", "Critical")))
    reg, built = f"--image={REF}={sb}={rp}", f"--image=all-hand@{IMG_ID}={sb}={rp}"
    out = tmp_path / "sum.json"
    tf = _targets_file(tmp_path)
    assert vg.main([reg, built, "--require-targets", str(tf), "--summary-json", str(out)] + common) == 0
    s = json.loads(out.read_text())
    t = s["targets"][0]
    assert t["sbom_sha256"] == vg.sha256_file(sb) and t["report_sha256"] == vg.sha256_file(rp)
    assert t["binding"]["imageID"] == IMG_ID and t["direct_checked"] is False
    assert vg.main([f"--image={REF}={sb}={crit}", built, "--require-targets", str(tf)] + common) == 1
    # a missing target, an undeclared built image, a duplicate, a missing SBOM file: all fail closed
    assert vg.main([reg, "--require-targets", str(tf)] + common) == 2
    assert vg.main([reg, built, f"--image=extra@{IMG_ID}={sb}={rp}", "--require-targets", str(tf)] + common) == 2
    assert vg.main([reg, reg, built, "--require-targets", str(tf)] + common) == 2
    assert vg.main([f"--image={REF}={tmp_path / 'nope.json'}={rp}"] + common) == 2
    assert vg.main([f"--image={REF}={sb}"] + common) == 2
    assert vg.main([f"--image={REF}={rp}={sb}"] + common) == 2  # swapped SBOM and report


# ---- browser binaries Syft does not catalog (syft#5600: Chrome >= 153 is invisible to it) -----------------------

CHROME = "/ms-playwright/chromium-1259/chrome-linux64/chrome"
SHELL = "/ms-playwright/chromium_headless_shell-1259/chrome-headless-shell-linux64/chrome-headless-shell"
CPE160 = "cpe:2.3:a:google:chrome:160.0.8195.19:*:*:*:*:*:*:*"


def cpe_report(cpe=CPE160, *matches):
    r = report(*matches)
    r["source"] = {"type": "cpe", "target": cpe}
    return r


CANARY_CHROME = "cpe:2.3:a:google:chrome:100.0.4896.60:*:*:*:*:*:*:*"


def canary_file(tmp_path, cpe=CANARY_CHROME, name="canary.json", product="chrome", version="100.0.4896.60"):
    return _write(tmp_path, name, cpe_report(cpe, match("CVE-2022-1232", "High", pkg=product, ver=version)))


def test_uncataloged_chrome_is_a_gap_and_a_cataloged_one_is_not():
    assert vg.binary_gaps(REF, sbom(files=("/bin/sh", CHROME, SHELL))) == {CHROME: (("google", "chrome"),),
                                                                           SHELL: (("google", "chrome"),)}
    assert vg.binary_gaps(REF, sbom(files=(CHROME,), claimed=(CHROME,))) == {}
    old = "/ms-playwright/chromium-1148/chrome-linux/chrome"  # the v1.49.1 layout, which Syft did catalog
    assert vg.binary_gaps(REF, sbom(files=(old,))) == {old: (("google", "chrome"),)}
    assert vg.binary_gaps(REF, sbom(files=("/usr/bin/chromedriver", "/x/chrome.sh"))) == {}


def test_sbom_without_file_list_fails_closed():
    with pytest.raises(vg.GateInputError, match="no file list"):
        vg.binary_gaps(REF, sbom(files=()))


BIN_SHA = "ab" * 32
GAPS = {CHROME: (("google", "chrome"),)}


def evidence(**over):
    e = {"schema": "agos.component-evidence/v1", "imageID": IMG_ID, "path": CHROME, "sha256": BIN_SHA,
         "version_output": "Google Chrome for Testing 160.0.8195.19 \n"}
    e.update(over)
    return e


def bind(ev=None, rep=None, image_ids=frozenset({IMG_ID}), file_sha=BIN_SHA, path=CHROME):
    return vg.bind_component(REF, path, GAPS, evidence() if ev is None else ev,
                             cpe_report() if rep is None else rep, image_ids, file_sha)


def test_image_identities_are_the_bound_digests_only():
    assert vg.image_identities(vg.bind_image(REF, sbom(), img_report())) == {IMG_ID, MAN, f"sha256:{REPO_D}"}


def test_evidence_from_the_repo_digest_of_the_same_image_binds():
    # docker inspect of a container of ref@<index digest> reports that index digest; Syft records the config digest
    repo = f"sha256:{REPO_D}"
    assert bind(evidence(imageID=repo), image_ids=frozenset({IMG_ID, repo}))["imageID"] == repo
    with pytest.raises(vg.GateInputError, match="read from image"):
        bind(evidence(imageID=repo), image_ids=frozenset({IMG_ID}))


def test_component_bound_to_image_file_and_version():
    assert bind() == {"path": CHROME, "vendor": "google", "product": "chrome", "cpe": CPE160, "version": "160.0.8195.19", "sha256": BIN_SHA, "imageID": IMG_ID}
    old = evidence(version_output="Chromium 131.0.6778.33")  # the v1.49.1 wording
    assert bind(old, cpe_report("cpe:2.3:a:google:chrome:131.0.6778.33:*:*:*:*:*:*:*"))["version"] == "131.0.6778.33"


@pytest.mark.parametrize("bad", [
    {"source": {"type": "image", "target": {}}},                                      # not a CPE scan
    {"source": {"type": "cpe", "target": "cpe:2.3:a:mozilla:firefox:160.0.8195.19:*:*:*:*:*:*:*"}},   # another product
    {"source": {"type": "cpe", "target": "cpe:2.3:a:google:chrome:*:*:*:*:*:*:*:*"}},      # no version
    {"source": {"type": "cpe", "target": "cpe:2.3:a:google:chrome:latest:*:*:*:*:*:*:*"}},  # not numeric
])
def test_component_report_must_be_the_cpe_of_that_binary(bad):
    with pytest.raises(vg.GateInputError):
        bind(rep={**report(), **bad})


@pytest.mark.parametrize("cpe", [
    "cpe:2.3:a:google:chrome:159.0.8195.19:*:*:*:*:*:*:*",    # older major: fewer CVEs would match
    "cpe:2.3:a:google:chrome:160.0.8195.20:*:*:*:*:*:*:*",    # one patch off
    "cpe:2.3:a:google:chrome:999.0.0.0:*:*:*:*:*:*:*",        # a version with no CVEs at all
])
def test_component_report_of_another_chrome_version_is_refused(cpe):
    with pytest.raises(vg.GateInputError, match="CPE version"):
        bind(rep=cpe_report(cpe))


@pytest.mark.parametrize("over, msg", [
    ({"schema": "v0"}, "evidence is not"),
    ({"imageID": "sha256:" + "9" * 64}, "read from image"),                    # read from another image
    ({"path": SHELL}, "another file"),
    ({"sha256": "cd" * 32}, "another binary"),                                # another binary than the SBOM's
    ({"sha256": "AB" * 32}, "64 hex"),
    ({"version_output": "Google Chrome for Testing 160.0.8195"}, "not a google:chrome version line"),
    ({"version_output": "Mozilla Firefox 160.0.8195.19"}, "not a google:chrome version line"),
    ({"version_output": "Google Chrome for Testing 160.0.8195.19\nChromium 1.0.0.0"}, "version line"),
    ({"version_output": None}, "version line"),
])
def test_component_evidence_mismatch_is_refused(over, msg):
    with pytest.raises(vg.GateInputError, match=msg):
        bind(evidence(**over))


def test_component_needs_the_sbom_digest_of_the_file():
    with pytest.raises(vg.GateInputError, match="records no sha256"):
        bind(file_sha=None)


def test_component_for_a_path_that_is_not_a_gap_is_refused():
    with pytest.raises(vg.GateInputError, match="not an uncataloged"):
        bind(path="/usr/bin/other")


def test_sbom_file_sha256_reads_the_syft_digest():
    sb = sbom(files=("/bin/sh", CHROME), digests={CHROME: BIN_SHA})
    assert vg.sbom_file_sha256(sb, CHROME) == BIN_SHA
    assert vg.sbom_file_sha256(sb, "/bin/sh") is None


def test_cli_uncataloged_binary_needs_a_component_and_its_findings_count(tmp_path):
    common = scanner_args(tmp_path) + ["--exceptions", str(ROOT / "security/vuln-exceptions.json"),
              "--approvers", str(ROOT / "security/vuln-approvers.json"), "--today", "2026-12-13"]
    sb = _write(tmp_path, "s.json", sbom(files=("/bin/sh", CHROME), digests={CHROME: BIN_SHA}))
    rp = _write(tmp_path, "r.json", img_report(amatch("CVE-1", "Medium")))
    ev = _write(tmp_path, "e.json", evidence())
    ev_other = _write(tmp_path, "e2.json", evidence(sha256="cd" * 32))
    clean = _write(tmp_path, "c0.json", cpe_report())
    vuln = _write(tmp_path, "c1.json", cpe_report(CPE160, match("CVE-2026-9", "High", pkg="chrome", ver="160.0.8195.19")))
    other = _write(tmp_path, "c2.json", cpe_report("cpe:2.3:a:mozilla:firefox:162.0:*:*:*:*:*:*:*"))
    older = _write(tmp_path, "c3.json", cpe_report("cpe:2.3:a:google:chrome:159.0.1.1:*:*:*:*:*:*:*"))
    img = f"--image={REF}={sb}={rp}"
    common += [f"--canary={REF}=google:chrome={canary_file(tmp_path)}"]
    out = tmp_path / "sum.json"
    assert vg.main([img] + common) == 2                                            # the gap is not covered
    assert vg.main([img, f"--component={REF}={CHROME}={ev}={clean}", "--summary-json", str(out)] + common) == 0
    comp = json.loads(out.read_text())["targets"][0]["components"]
    assert comp == [{"path": CHROME, "vendor": "google", "product": "chrome", "cpe": CPE160, "version": "160.0.8195.19", "sha256": BIN_SHA, "imageID": IMG_ID,
                     "evidence_sha256": vg.sha256_file(ev), "report_sha256": vg.sha256_file(clean),
                     "scan": {"source_type": "cpe", "source_target": CPE160, "grype_timestamp": "2026-12-12T01:00:00Z"}}]
    assert vg.main([img, f"--component={REF}={CHROME}={ev}={vuln}"] + common) == 1   # High with a fix: blocks
    assert vg.main([img, f"--component={REF}={CHROME}={ev}={other}"] + common) == 2  # CPE of another product
    assert vg.main([img, f"--component={REF}={CHROME}={ev}={older}"] + common) == 2  # CPE of another version
    assert vg.main([img, f"--component={REF}={CHROME}={ev_other}={clean}"] + common) == 2   # another binary
    ev_repo = _write(tmp_path, "e3.json", evidence(imageID=f"sha256:{REPO_D}"))       # docker's index digest
    assert vg.main([img, f"--component={REF}={CHROME}={ev_repo}={clean}"] + common) == 0
    ev_alien = _write(tmp_path, "e4.json", evidence(imageID="sha256:" + "9" * 64))
    assert vg.main([img, f"--component={REF}={CHROME}={ev_alien}={clean}"] + common) == 2   # another image
    assert vg.main([img, f"--component={REF}=/bin/sh={ev}={clean}"] + common) == 2   # not a gap
    assert vg.main([img, f"--component=other@{IMG_ID}={CHROME}={ev}={clean}"] + common) == 2   # no such image
    assert vg.main([img, f"--component={REF}={CHROME}={ev}={clean}", f"--component={REF}={CHROME}={ev}={clean}"]
                   + common) == 2
    assert vg.main([img, f"--component={REF}={CHROME}={clean}"] + common) == 2       # old 3-field spec
    nodigest = _write(tmp_path, "s2.json", sbom(files=("/bin/sh", CHROME)))
    assert vg.main([f"--image={REF}={nodigest}={rp}", f"--component={REF}={CHROME}={ev}={clean}"] + common) == 2


def test_print_gaps_lists_uncovered_binaries(tmp_path, capsys):
    sb = _write(tmp_path, "s.json", sbom(files=("/bin/sh", SHELL, CHROME)))
    assert vg.main(["--print-gaps", str(sb)]) == 0
    assert capsys.readouterr().out.splitlines() == [f"{CHROME} google chrome 100.0.4896.60",
                                                    f"{SHELL} google chrome 100.0.4896.60"]
    assert vg.main(["--print-gaps", str(_write(tmp_path, "n.json", sbom(files=())))]) == 2


# ---- scanner provenance (review of #551): a report must be Grype's own output from the pinned scanner and DB

SCANNER = vg.load_scanner("0.122.1", DB_STATUS)


def test_real_grype_descriptor_shape_is_accepted():
    assert vg.check_scanner(cpe_report(), "r", SCANNER)["source_target"] == CPE160


@pytest.mark.parametrize("mutate, msg", [
    (lambda r: r.pop("descriptor"), "no Grype descriptor"),                           # hand-written JSON
    (lambda r: r["descriptor"].update(name="trivy"), "no Grype descriptor"),
    (lambda r: r["descriptor"].update(version="0.99.0"), "pinned scanner"),
    (lambda r: r["descriptor"]["db"]["status"].update(valid=False), "not marked valid"),
    (lambda r: r["descriptor"]["db"]["status"].update(built="2026-11-01T00:00:00Z"), "DB built"),
    (lambda r: r["descriptor"]["db"]["status"].update(schemaVersion="v5.0.0"), "DB schemaVersion"),
    (lambda r: r["descriptor"]["db"]["status"].update(**{"from": "https://evil/db.tar.zst"}), "DB from"),
    (lambda r: r["descriptor"].pop("configuration"), "configuration missing"),
    (lambda r: r["descriptor"]["configuration"].update(**{"only-fixed": True}), "only-fixed"),
    (lambda r: r["descriptor"]["configuration"].update(**{"only-notfixed": True}), "only-notfixed"),
    (lambda r: r["descriptor"]["configuration"].update(**{"ignore-wontfix": "wont-fix"}), "ignore-wontfix"),
    (lambda r: r["descriptor"]["configuration"].update(exclude=["/ms-playwright/**"]), "exclude"),
    (lambda r: r["descriptor"]["configuration"].update(**{"vex-documents": ["x.vex.json"]}), "vex-documents"),
    (lambda r: r["descriptor"]["configuration"]["ignore"].append({"vulnerability": "CVE-2026-1"}), "ignore rules"),
    (lambda r: r["descriptor"]["configuration"].update(ignore=[]), "ignore rules"),
])
def test_report_not_from_the_pinned_unfiltered_scanner_is_refused(mutate, msg):
    r = json.loads(json.dumps(cpe_report()))
    mutate(r)
    with pytest.raises(vg.GateInputError, match=msg):
        vg.check_scanner(r, "r", SCANNER)


def test_unknown_scanner_version_or_bad_db_status_fails_closed():
    with pytest.raises(vg.GateInputError, match="no measured default ignore"):
        vg.load_scanner("0.123.0", DB_STATUS)
    with pytest.raises(vg.GateInputError, match="not a valid"):
        vg.load_scanner("0.122.1", {**DB_STATUS, "valid": False})
    with pytest.raises(vg.GateInputError, match="missing"):
        vg.load_scanner("0.122.1", {k: v for k, v in DB_STATUS.items() if k != "from"})


def test_ci_scanner_version_has_a_measured_ignore_pin():
    ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    pinned = [line.split('"')[1] for line in ci.splitlines() if line.strip().startswith("GRYPE_VERSION:")]
    assert pinned and all(v in vg.GRYPE_DEFAULT_IGNORE for v in pinned)
    assert vg._canon_sha256(DEFAULT_IGNORE) == vg.GRYPE_DEFAULT_IGNORE["0.122.1"]
    assert "--scanner-version" in ci and "--scanner-db" in ci


def test_cli_fabricated_empty_cpe_report_is_refused(tmp_path):
    """A hand-written report with the right CPE and no matches must not cover the binary."""
    common = scanner_args(tmp_path) + ["--exceptions", str(ROOT / "security/vuln-exceptions.json"),
                                       "--approvers", str(ROOT / "security/vuln-approvers.json"),
                                       "--today", "2026-12-13"]
    sb = _write(tmp_path, "s.json", sbom(files=("/bin/sh", CHROME), digests={CHROME: BIN_SHA}))
    rp = _write(tmp_path, "r.json", img_report(amatch("CVE-1", "Medium")))
    ev = _write(tmp_path, "e.json", evidence())
    fake = _write(tmp_path, "fake.json", {"matches": [], "source": {"type": "cpe", "target": CPE160}})
    stale = json.loads(json.dumps(cpe_report()))
    stale["descriptor"]["db"]["status"]["built"] = "2026-01-01T00:00:00Z"
    stale = _write(tmp_path, "stale.json", stale)
    real = _write(tmp_path, "real.json", cpe_report())
    img = f"--image={REF}={sb}={rp}"
    common += [f"--canary={REF}=google:chrome={canary_file(tmp_path)}"]
    out = tmp_path / "sum.json"
    assert vg.main([img, f"--component={REF}={CHROME}={ev}={fake}"] + common) == 2
    assert vg.main([img, f"--component={REF}={CHROME}={ev}={stale}"] + common) == 2
    assert vg.main([img, f"--component={REF}={CHROME}={ev}={real}", "--summary-json", str(out)] + common) == 0
    summ = json.loads(out.read_text())
    assert summ["scanner"]["version"] == "0.122.1" and summ["scanner"]["db"]["built"] == DB_STATUS["built"]
    assert summ["scanner"]["db_status_sha256"] == vg.sha256_file(tmp_path / "db-status.json")
    assert summ["invocation"][3:] == [img, f"--component={REF}={CHROME}={ev}={real}", "--summary-json", str(out)] + common
    comp = summ["targets"][0]["components"][0]
    assert comp["scan"]["source_target"] == CPE160 and comp["report_sha256"] == vg.sha256_file(real)
    no_scanner = [a for a in common if a not in scanner_args(tmp_path)]
    assert vg.main([img, f"--component={REF}={CHROME}={ev}={real}"] + no_scanner) == 2


def test_cli_image_and_direct_reports_must_come_from_the_pinned_scanner(tmp_path):
    common = scanner_args(tmp_path) + ["--exceptions", str(ROOT / "security/vuln-exceptions.json"),
                                       "--approvers", str(ROOT / "security/vuln-approvers.json"),
                                       "--today", "2026-12-13"]
    sb = _write(tmp_path, "s.json", sbom())
    good = img_report(amatch("CVE-1", "Medium"))
    rp = _write(tmp_path, "r.json", good)
    filtered = json.loads(json.dumps(good))
    filtered["descriptor"]["configuration"]["only-fixed"] = True        # same image, findings filtered
    fp = _write(tmp_path, "f.json", filtered)
    bare = {k: v for k, v in good.items() if k != "descriptor"}           # hand-made, no descriptor
    bp = _write(tmp_path, "b.json", bare)
    assert vg.main([f"--image={REF}={sb}={rp}"] + common) == 0
    assert vg.main([f"--image={REF}={sb}={rp}={rp}"] + common) == 0
    assert vg.main([f"--image={REF}={sb}={fp}"] + common) == 2            # the image report itself
    assert vg.main([f"--image={REF}={sb}={bp}"] + common) == 2
    assert vg.main([f"--image={REF}={sb}={rp}={fp}"] + common) == 2       # the direct scan
    assert vg.main([f"--image={REF}={sb}={rp}={bp}"] + common) == 2


def test_cli_source_report_must_come_from_the_pinned_scanner(tmp_path):
    common = scanner_args(tmp_path) + ["--exceptions", str(ROOT / "security/vuln-exceptions.json"),
                                       "--approvers", str(ROOT / "security/vuln-approvers.json"),
                                       "--today", "2026-12-13"]
    ok = _write(tmp_path, "ok.json", report())
    fake = _write(tmp_path, "fake.json", {"matches": [], "descriptor": {"name": "grype", "version": "0.122.1"}})
    assert vg.main(["--target", f"src=source={ok}"] + common) == 0
    assert vg.main(["--target", f"src=source={fake}"] + common) == 2


# ---- gawk built from the GNU release (agos-sandbox): no package database records it, and NVD files its CVEs under
# two CPE vendors (gnu:gawk: CVE-2023-4156; fossies:gawk: CVE-2026-40467/-40468/-40469/-40553) -------------------

GAWK = "/usr/local/bin/gawk"
GAWK_OUT = ("GNU Awk 5.4.2, API 4.1, PMA Avon 8-g1, (GNU MPFR 4.2.2, GNU MP 6.3.0)\n"
            "Copyright (C) 1989, 1991-2026 Free Software Foundation.\n\nThis program is free software; ...\n")
GAWK_SHA = "cd" * 32


def gawk_cpe(vendor, version="5.4.2"):
    return f"cpe:2.3:a:{vendor}:gawk:{version}:*:*:*:*:*:*:*"


def gawk_evidence(**over):
    return evidence(**{"path": GAWK, "sha256": GAWK_SHA, "version_output": GAWK_OUT, **over})


def test_gawk_outside_any_package_is_a_gap_under_both_cpe_vendors():
    both = (("gnu", "gawk"), ("fossies", "gawk"))
    assert vg.binary_gaps(REF, sbom(files=("/bin/sh", GAWK))) == {GAWK: both}
    assert vg.binary_gaps(REF, sbom(files=("/usr/local/bin/gawk-5.4.2",))) == {"/usr/local/bin/gawk-5.4.2": both}
    assert vg.binary_gaps(REF, sbom(files=("/usr/bin/gawk",), claimed=("/usr/bin/gawk",))) == {}   # Debian's: dpkg
    assert vg.binary_gaps(REF, sbom(files=("/usr/bin/gawk",))) == {"/usr/bin/gawk": both}          # unclaimed: a gap
    assert vg.binary_gaps(REF, sbom(files=("/usr/local/share/awk/join.awk", "/usr/bin/mawk", "/x/gawkfoo"))) == {}
    link = sbom(files=("/usr/bin/gawk", GAWK))
    link["files"][0]["metadata"] = {"type": "SymbolicLink", "linkDestination": GAWK}
    link["files"][1]["metadata"] = {"type": "RegularFile"}
    assert vg.binary_gaps(REF, link) == {GAWK: both}            # the link is not scanned twice, its target is
    hard = sbom(files=("/usr/bin/gawk",))
    hard["files"][0]["metadata"] = {"type": "HardLink"}
    assert vg.binary_gaps(REF, hard) == {"/usr/bin/gawk": both}  # a hard link has bytes: still a gap
    # every CPE the gate scans has a canary version
    assert {c for _, cpes in vg.UNCATALOGED_BINARIES for c in cpes} <= set(vg.KNOWN_VULNERABLE)


@pytest.mark.parametrize("out, version", [
    (GAWK_OUT, "5.4.2"),
    ("GNU Awk 5.2.1, API 3.2, PMA Avon 8-g1, (GNU MPFR 4.2.2, GNU MP 6.3.0)\nCopyright (C) 1989, 1991-2022 FSF.\n", "5.2.1"),
    ("GNU Awk 5.4.2, API 4.1\n", "5.4.2"),
    ("mawk 1.3.4 20250131\nCopyright 2008-2024,2025, Thomas E. Dickey\n", None),
    ("GNU Awk 5.4, API 4.1\n", None),                       # not a three-part release
    ("Copyright (C) 1989 FSF\nGNU Awk 5.4.2, API 4.1\n", None),   # the version line must come first
    ("BusyBox v1.37.0 multi-call binary.\n", None),
    (None, None),
])
def test_gawk_version_is_parsed_from_the_first_line_only(out, version):
    assert vg.parse_version("gnu", "gawk", out) == version
    assert vg.parse_version("fossies", "gawk", out) == version
    assert vg.parse_version("google", "chrome", out) is None


def test_gawk_component_binds_to_either_cpe_and_not_another():
    gaps = vg.binary_gaps(REF, sbom(files=(GAWK,)))
    for vendor in ("gnu", "fossies"):
        rec = vg.bind_component(REF, GAWK, gaps, gawk_evidence(), cpe_report(gawk_cpe(vendor)), frozenset({IMG_ID}),
                                GAWK_SHA)
        assert (rec["vendor"], rec["product"], rec["version"]) == (vendor, "gawk", "5.4.2")
    for cpe, msg in ((gawk_cpe("gnu", "5.2.1"), "CPE version"), (gawk_cpe("debian"), "not one of"),
                     ("cpe:2.3:a:google:chrome:5.4.2:*:*:*:*:*:*:*", "not one of")):
        with pytest.raises(vg.GateInputError, match=msg):
            vg.bind_component(REF, GAWK, gaps, gawk_evidence(), cpe_report(cpe), frozenset({IMG_ID}), GAWK_SHA)


def test_canary_must_be_the_known_vulnerable_cpe_and_match_something():
    hit = match("CVE-2026-40468", "Critical", pkg="gawk", ver="5.4.0")
    assert vg.check_canary(REF, "fossies", "gawk", cpe_report(gawk_cpe("fossies", "5.4.0"), hit)) == {
        "cpe": gawk_cpe("fossies", "5.4.0"), "matches": ["CVE-2026-40468"]}
    with pytest.raises(vg.GateInputError, match="mapping is dead"):
        vg.check_canary(REF, "fossies", "gawk", cpe_report(gawk_cpe("fossies", "5.4.0")))
    with pytest.raises(vg.GateInputError, match="the canary is"):
        vg.check_canary(REF, "fossies", "gawk", cpe_report(gawk_cpe("fossies", "5.4.2"), hit))
    with pytest.raises(vg.GateInputError, match="the canary is"):
        vg.check_canary(REF, "fossies", "gawk", cpe_report(gawk_cpe("gnu", "5.4.0"), hit))
    with pytest.raises(vg.GateInputError, match="no known vulnerable"):
        vg.check_canary(REF, "debian", "gawk", cpe_report(gawk_cpe("debian", "5.4.0"), hit))


def test_cli_gawk_needs_both_cpes_and_both_canaries(tmp_path):
    common = scanner_args(tmp_path) + ["--exceptions", str(ROOT / "security/vuln-exceptions.json"),
                                       "--approvers", str(ROOT / "security/vuln-approvers.json"),
                                       "--today", "2026-12-13"]
    sb = _write(tmp_path, "s.json", sbom(files=("/bin/sh", GAWK), digests={GAWK: GAWK_SHA}))
    rp = _write(tmp_path, "r.json", img_report(amatch("CVE-1", "Medium")))
    ev = _write(tmp_path, "e.json", gawk_evidence())
    gnu = f"--component={REF}={GAWK}={ev}={_write(tmp_path, 'g.json', cpe_report(gawk_cpe('gnu')))}"
    fos = f"--component={REF}={GAWK}={ev}={_write(tmp_path, 'f.json', cpe_report(gawk_cpe('fossies')))}"
    fos_vuln = _write(tmp_path, "fv.json", cpe_report(gawk_cpe("fossies"),
                                                      match("CVE-2026-9", "Critical", pkg="gawk", ver="5.4.2")))
    can_g = f"--canary={REF}=gnu:gawk=" + str(canary_file(tmp_path, gawk_cpe("gnu", "5.1.0"), "cg.json", "gawk", "5.1.0"))
    can_f = f"--canary={REF}=fossies:gawk=" + str(canary_file(tmp_path, gawk_cpe("fossies", "5.4.0"), "cf.json", "gawk",
                                                                   "5.4.0"))
    dead = f"--canary={REF}=fossies:gawk=" + str(_write(tmp_path, "cd.json", cpe_report(gawk_cpe("fossies", "5.4.0"))))
    img = f"--image={REF}={sb}={rp}"
    out = tmp_path / "sum.json"
    assert vg.main([img, gnu, fos, can_g, can_f, "--summary-json", str(out)] + common) == 0
    t = json.loads(out.read_text())["targets"][0]
    assert sorted(c["cpe"] for c in t["components"]) == [gawk_cpe("fossies"), gawk_cpe("gnu")]
    assert sorted(c["cpe"] for c in t["canaries"]) == [gawk_cpe("fossies", "5.4.0"), gawk_cpe("gnu", "5.1.0")]
    assert vg.main([img, gnu, can_g, can_f] + common) == 2                  # fossies:gawk not scanned
    assert vg.main([img, fos, can_g, can_f] + common) == 2                  # gnu:gawk not scanned
    assert vg.main([img, gnu, fos, can_g] + common) == 2                    # no fossies canary
    assert vg.main([img, gnu, fos, can_g, dead] + common) == 2              # fossies canary matches nothing
    assert vg.main([img, gnu, fos, can_g, can_f, can_f] + common) == 2      # canary twice
    assert vg.main([img, gnu, gnu, fos, can_g, can_f] + common) == 2        # component twice
    chrome_canary = f"--canary={REF}=google:chrome={canary_file(tmp_path)}"
    assert vg.main([img, gnu, fos, can_g, can_f, chrome_canary] + common) == 2   # no chrome in this image
    assert vg.main([img, gnu, fos, can_g, can_f, f"--canary={REF}=fossies-gawk={tmp_path / 'cf.json'}"] + common) == 2
    vuln = f"--component={REF}={GAWK}={ev}={fos_vuln}"
    assert vg.main([img, gnu, vuln, can_g, can_f] + common) == 1            # its findings count


def test_cli_print_gaps_and_parse_version_for_gawk(tmp_path, capsys):
    sb = _write(tmp_path, "s.json", sbom(files=("/bin/sh", GAWK)))
    assert vg.main(["--print-gaps", str(sb)]) == 0
    assert capsys.readouterr().out.splitlines() == [f"{GAWK} gnu gawk 5.1.0", f"{GAWK} fossies gawk 5.4.0"]
    ev = _write(tmp_path, "e.json", gawk_evidence())
    assert vg.main(["--parse-version", "fossies:gawk", str(ev)]) == 0
    assert capsys.readouterr().out == "5.4.2\n"
    assert vg.main(["--parse-version", "google:chrome", str(ev)]) == 2
    assert vg.main(["--parse-version", "gnu:gawk", str(_write(tmp_path, "m.json", gawk_evidence(
        version_output="mawk 1.3.4 20250131\n")))]) == 2
    assert vg.main(["--parse-version", "gnu:gawk", str(tmp_path / "none.json")]) == 2


def test_ci_scans_every_cpe_with_the_gate_parsed_version_and_a_canary():
    ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "while read -r path vendor product canary; do" in ci
    assert 'python -m app.vuln_gate --parse-version "$vendor:$product" "$evidence"' in ci
    assert '--canary ${gate_name}=${vendor}:${product}=' in ci
    assert "BASH_REMATCH" not in ci   # no second, Chrome-only version regex


# ------------------------------------------------------------------ separation of duties (approvers vs execution)
def _approvers_file(tmp_path, data):
    p = tmp_path / "approvers.json"
    p.write_text(json.dumps(data))
    return p


def test_the_execution_account_is_never_an_approver():
    data = json.loads((ROOT / "security/vuln-approvers.json").read_text())
    assert "reeveero-tech" in data["never_approve"] and "reeveero-tech" not in data["approvers"]


@pytest.mark.parametrize("login", ["reeveero-tech", "Reeveero-Tech", " reeveero-tech "])
def test_an_approver_listed_in_never_approve_is_refused(tmp_path, login):
    p = _approvers_file(tmp_path, {"approvers": ["vxxxvy", login], "never_approve": ["reeveero-tech"]})
    with pytest.raises(vg.GateInputError, match="never_approve"):
        vg.load_approvers(p)


@pytest.mark.parametrize("never", [None, [], [""], "reeveero-tech"])
def test_the_never_approve_list_is_mandatory(tmp_path, never):
    data = {"approvers": ["vxxxvy"]} if never is None else {"approvers": ["vxxxvy"], "never_approve": never}
    with pytest.raises(vg.GateInputError, match="never_approve"):
        vg.load_approvers(_approvers_file(tmp_path, data))


def test_an_exception_approved_by_the_execution_account_does_not_waive():
    e = exc(approved_by="reeveero-tech")
    approvers = vg.load_approvers(ROOT / "security/vuln-approvers.json")
    assert vg.exception_status(e, approvers, TODAY) == "not-approved"
