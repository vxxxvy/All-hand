"""app/env_readiness.py: the A–H gate can only say ENVIRONMENT_READY when every item is PASS with evidence AND the
owner approved exactly this gates file. Today it must say NOT READY (directive section 12)."""
import copy
import hashlib
import json

import pytest

from app import env_readiness as er


def all_pass():
    return {"gates": {g: [{"item": f"{g}1", "status": "PASS", "evidence": ["x"]}] for g in er.REQUIRED_GATES}}


def approval(sha, **kw):
    a = {"approved_by": "reeveero-tech", "gates_sha256": sha, "approval_ref": "owner comment on PR #NNN",
         "decision": "approve-first-real-import"}
    a.update(kw)
    return a


def test_the_committed_gates_say_not_ready_today():
    r = er.current()
    assert r["verdict"] == er.NOT_READY
    assert not er.is_ready()
    assert not er.APPROVAL.exists(), "an owner approval may only be committed by the owner"


def test_committed_file_never_marks_pass_without_evidence():
    data = er.load_gates()
    for g, items in data["gates"].items():
        for it in items:
            if it["status"] == "PASS":
                assert it["evidence"], (g, it["item"])


def test_all_pass_plus_matching_owner_approval_is_ready():
    assert er.evaluate(all_pass(), approval("s"), "s")["verdict"] == er.READY


@pytest.mark.parametrize("status", ["FAIL", "UNVERIFIED"])
@pytest.mark.parametrize("gate", list(er.REQUIRED_GATES))
def test_any_non_pass_item_is_not_ready(status, gate):
    d = all_pass()
    d["gates"][gate].append({"item": "y", "status": status, "evidence": ["e"]})
    assert er.evaluate(d, approval("s"), "s")["verdict"] == er.NOT_READY


def test_pass_without_evidence_is_not_ready():
    d = all_pass()
    d["gates"]["C"][0]["evidence"] = []
    r = er.evaluate(d, approval("s"), "s")
    assert r["verdict"] == er.NOT_READY and any("PASS without evidence" in p for p in r["problems"])


@pytest.mark.parametrize("bad", [
    None,
    {"approved_by": "perplexity-bot"},
    {"approved_by": ""},
    {"gates_sha256": "other"},
    {"approval_ref": ""},
    {"decision": "approve"},
])
def test_owner_approval_must_be_present_exact_and_current(bad):
    a = None if bad is None else approval("s", **bad)
    assert er.evaluate(all_pass(), a, "s")["verdict"] == er.NOT_READY


def test_approval_is_bound_to_the_file_bytes(tmp_path):
    gp, ap = tmp_path / "g.json", tmp_path / "a.json"
    gp.write_text(json.dumps(all_pass()))
    ap.write_text(json.dumps(approval(hashlib.sha256(gp.read_bytes()).hexdigest())))
    assert er.is_ready(gp, ap)
    gp.write_text(json.dumps(all_pass()) + " ")  # any byte changed after approval
    assert not er.is_ready(gp, ap)


@pytest.mark.parametrize("content", ["{}", '{"gates": {}}', '{"gates": {"A": []}}',
                                     json.dumps({"gates": {g: [{"item": "x", "status": "MAYBE"}] for g in "ABCDEFGH"}})])
def test_malformed_gates_are_never_ready(tmp_path, content):
    gp = tmp_path / "g.json"
    gp.write_text(content)
    assert not er.is_ready(gp, tmp_path / "none.json")
