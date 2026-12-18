"""app/vuln_gate.py: the deterministic Critical/High gate and the time-bound exception rules
(docs/security/VULN_POLICY.md). Offline, no scanner needed: Grype JSON is synthesised."""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import pytest

from app import vuln_gate as vg

ROOT = Path(__file__).resolve().parents[1]
TODAY = dt.date(2026, 12, 13)
APPROVERS = frozenset({"vxxxvy"})


def match(vid, sev, pkg="cryptography", ver="44.0.0", fix="fixed", versions=("50.0.0",)):
    return {"vulnerability": {"id": vid, "severity": sev, "fix": {"state": fix, "versions": list(versions)}},
            "artifact": {"name": pkg, "version": ver, "type": "python"}}


def report(*matches):
    return {"matches": list(matches), "descriptor": {"name": "grype", "version": "0.122.1",
                                                     "db": {"status": {"built": "2026-12-12T00:00:00Z"}}}}


def exc(**kw):
    base = {"id": "CVE-1", "package": "cryptography", "reason": "no fix compatible yet; not reachable",
            "created": "2026-12-01", "expires": "2027-01-15", "approved_by": "vxxxvy",
            "approval_ref": "reeveero-tech/All-hand#999"}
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


@pytest.mark.parametrize("override,status", [
    ({"approved_by": ""}, "not-approved"),
    ({"approved_by": "someone-else"}, "not-approved"),
    ({"approved_by": "perplexity-bot"}, "not-approved"),
    ({"approval_ref": " "}, "no-approval-ref"),
    ({"reason": ""}, "no-reason"),
    ({"created": "2026-10-01", "expires": "2026-12-12"}, "expired"),
    ({"created": "2026-12-20", "expires": "2027-01-10"}, "not-yet-valid"),
    ({"created": "2026-12-01", "expires": "2027-03-02"}, "longer-than-90-days"),
    ({"created": "2026-12-10", "expires": "2026-12-01"}, "expires-before-created"),
])
def test_inactive_exception_does_not_waive(override, status):
    s = run([("t", "source", report(match("CVE-1", "High")))], [exc(**override)])
    assert not s["pass"]
    assert s["exceptions"][0]["status"] == status and s["exceptions"][0]["used"] is False


def test_exactly_90_days_is_allowed_and_expiry_day_is_inclusive():
    e = exc(created="2026-10-01", expires="2026-12-30")
    assert (dt.date(2026, 12, 30) - dt.date(2026, 10, 1)).days == 90
    assert run([("t", "source", report(match("CVE-1", "High")))], [e], today=dt.date(2026, 12, 30))["pass"]
    assert not run([("t", "source", report(match("CVE-1", "High")))], [e], today=dt.date(2026, 12, 31))["pass"]


def test_exception_must_match_id_package_version_and_target():
    r = report(match("CVE-1", "High"))
    assert not run([("t", "source", r)], [exc(id="CVE-2")])["pass"]
    assert not run([("t", "source", r)], [exc(package="openssl")])["pass"]
    assert not run([("t", "source", r)], [exc(version="43.0.0")])["pass"]
    assert run([("t", "source", r)], [exc(version="44.0.0")])["pass"]
    assert not run([("t", "source", r)], [exc(target="image")])["pass"]
    assert run([("img:x", "image", report(match("CVE-1", "Critical")))], [exc(target="img:x")])["pass"]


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
])
def test_malformed_exceptions_file_exits_2(tmp_path, content):
    rp = tmp_path / "r.json"
    rp.write_text(json.dumps(report()))
    ep = tmp_path / "e.json"
    ep.write_text(content)
    assert vg.main(["--target", f"t=source={rp}", "--exceptions", str(ep),
                    "--approvers", str(ROOT / "security/vuln-approvers.json"), "--today", "2026-12-13"]) == 2


def test_cli_exit_codes_and_summary_binding(tmp_path):
    ok, bad = tmp_path / "ok.json", tmp_path / "bad.json"
    ok.write_text(json.dumps(report(match("CVE-1", "Medium"))))
    bad.write_text(json.dumps(report(match("CVE-1", "Critical"))))
    common = ["--exceptions", str(ROOT / "security/vuln-exceptions.json"),
              "--approvers", str(ROOT / "security/vuln-approvers.json"), "--today", "2026-12-13"]
    out = tmp_path / "s.json"
    assert vg.main(["--target", f"src=source={ok}", "--commit", "abc123", "--summary-json", str(out)] + common) == 0
    s = json.loads(out.read_text())
    assert s["commit"] == "abc123" and s["targets"][0]["report_sha256"] == vg.sha256_file(ok)
    assert s["targets"][0]["scanner"] == {"name": "grype", "version": "0.122.1", "db_built": "2026-12-12T00:00:00Z"}
    assert vg.main(["--target", f"img=image={bad}"] + common) == 1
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
    for e in excs:
        assert vg.exception_status(e, approvers, dt.date.today()) in {"active", "expired"}


def test_ci_pins_the_scanners_by_checksum():
    ci = (ROOT / ".github/workflows/ci.yml").read_text()
    for key in ("SYFT_VERSION", "SYFT_SHA256", "GRYPE_VERSION", "GRYPE_SHA256"):
        assert f"{key}:" in ci
    assert "python -m app.vuln_gate" in ci
    assert "upload-artifact" not in ci.split("supply-chain:")[1], "detailed reports must not be published here"


def test_every_pinned_image_is_a_scan_target():
    import re
    targets = set(json.loads((ROOT / "security/scan-targets.json").read_text())["registry_images"])
    ref = re.compile(r"([a-z0-9][\w./-]*(?::[\w.-]+)?@sha256:[0-9a-f]{64})")
    files = [p for p in ROOT.rglob("*") if p.is_file() and p.suffix in {"", ".py", ".sh", ".yml", ".yaml"}
             and not {"node_modules", ".git", "tests", "docs", "web"} & set(p.parts)
             and (p.name.startswith("Dockerfile") or p.suffix)]
    used = {m for p in files for m in ref.findall(p.read_text(errors="ignore"))}
    assert used, "expected digest-pinned images in the repository"
    assert used <= targets, f"pinned images missing from security/scan-targets.json: {sorted(used - targets)}"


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
