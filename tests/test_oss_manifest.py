"""The manifest contract (policy §5) and the L0-L7 evidence gate (§6) must fail closed, not politely.

Layers: the YAML subset refuses what it does not implement, `validate` reports structure instead of raising, and
`check` refuses a level whose evidence is missing. The important case is the last one: a hand-written
`integration.level: L5` next to empty `tool_contracts` must be an error, not a green report.
"""
from __future__ import annotations

import copy
import json
import pathlib

import pytest

from app import oss_manifest as M

ROOT = pathlib.Path(__file__).resolve().parents[1]


def base(**over) -> dict:
    """A template manifest as a dict, with overrides merged in (keys may be dotted: 'integration.level')."""
    doc = json.loads(json.dumps({
        "project_id": "example-project",
        "name": "Example project",
        "upstream_url": "https://github.com/owner/project",
        "mirror_url": None,
        "imported_commit": None,
        "last_verified_at": None,
        "license": {"expression": "UNVERIFIED", "evidence": "UNVERIFIED"},
        "source": {"git_history": "unavailable", "branches_tags": "unavailable",
                   "lfs": "not_used", "submodules": "not_used"},
        "runtime": {"type": "container", "image_digest": None, "build_recipe": None},
        "capabilities": {"original_inventory": None, "agos_exposed": [], "known_gaps": []},
        "integration": {"level": "L0", "adapter_path": None, "tool_contracts": [],
                        "orchestrator_receipt_tests": []},
        "security": {"permissions": [], "network_egress": [], "secrets_required": [], "threat_review": "UNVERIFIED"},
        "verification": {"tests": [], "sbom": None, "provenance_receipt": None, "restore_test": "UNVERIFIED"},
    }))
    for path, value in over.items():
        node = doc
        parts = path.split(".")
        for p in parts[:-1]:
            node = node[p]
        node[parts[-1]] = value
    return doc


def fully_evidenced() -> dict:
    """One manifest with every §6 field filled — the only shape that may declare L7."""
    return base(**{
        "mirror_url": "https://github.com/agos-mirrors/example",
        "imported_commit": "1" * 40,
        "last_verified_at": "2026-12-13T00:00:00Z",
        "license.expression": "MIT",
        "license.evidence": "docs/ecosystem/licenses/example.txt",
        "source.git_history": "complete",
        "source.branches_tags": "complete",
        "source.lfs": "fetched_and_verified",
        "source.submodules": "not_used",
        "runtime.type": "container",
        "runtime.image_digest": "sha256:" + "a" * 64,
        "runtime.build_recipe": "docs/ecosystem/recipes/example.Dockerfile",
        "capabilities.original_inventory": "docs/ecosystem/capabilities/example.md",
        "integration.level": "L7",
        "integration.adapter_path": "app/adapters/example.py",
        "integration.tool_contracts": ["example.run"],
        "integration.orchestrator_receipt_tests": ["tests/test_adapters_example.py::test_receipt"],
        "security.threat_review": "docs/ecosystem/security/example-threats.md",
        "verification.tests": ["tests/test_adapters_example.py"],
        "verification.sbom": "docs/ecosystem/sbom/example.spdx.json",
        "verification.provenance_receipt": "docs/ecosystem/receipts/example.json",
        "verification.restore_test": "docs/ecosystem/restore/example.md",
    })


# ---------------------------------------------------------------- the template in the repository
def test_the_committed_template_is_valid_and_claims_nothing():
    doc = M.load(ROOT / "manifests" / "_template.yaml")
    assert M.validate(doc) == []
    assert M.declared_level(doc) == "L0"
    assert M.evidenced_level(doc) == "L0"
    assert M.check(doc)["problems"] == []


def test_every_manifest_in_the_repository_passes_the_gate():
    """A manifest committed tomorrow with a level it cannot evidence must break this test, not ship."""
    for path in sorted((ROOT / "manifests").glob("*.y*ml")):
        result = M.check(M.load(path), str(path))
        assert result["problems"] == [], (path, result["problems"])


def test_the_cli_exit_code_follows_the_gate(capsys):
    assert M.main(["check", str(ROOT / "manifests" / "_template.yaml")]) == 0
    assert "سليم" in capsys.readouterr().out


def test_the_cli_refuses_a_path_it_cannot_read(tmp_path, capsys):
    assert M.main(["check", str(tmp_path / "missing.yaml")]) == 1
    assert "تعذّر القراءة" in capsys.readouterr().out


def test_the_cli_without_arguments_is_a_usage_error():
    assert M.main([]) == 2
    assert M.main(["check"]) == 2


# ---------------------------------------------------------------- §5 structure
@pytest.mark.parametrize("drop", ["project_id", "name", "upstream_url", "license", "source", "integration",
                                 "verification", "security", "runtime", "capabilities"])
def test_every_top_level_key_is_required(drop):
    doc = base()
    doc.pop(drop)
    assert any(drop in p for p in M.validate(doc)), drop


def test_an_unknown_key_is_refused_rather_than_ignored():
    doc = base()
    doc["quality_score"] = "99"
    assert any("quality_score" in p for p in M.validate(doc))


def test_an_unknown_key_inside_a_nested_object_is_refused():
    doc = base()
    doc["license"]["confidence"] = "high"
    assert any("license.confidence" in p for p in M.validate(doc))


@pytest.mark.parametrize("value", ["not a slug", "Upper", "a", "", "-leading", "with space", 7, None])
def test_project_id_must_be_a_stable_slug(value):
    assert M.validate(base(project_id=value))


@pytest.mark.parametrize("sha", ["abc", "1" * 39, "1" * 41, "A" * 40, "z" * 40, "1" * 39 + " "])
def test_imported_commit_must_be_a_full_lowercase_sha(sha):
    assert any("imported_commit" in p for p in M.validate(base(imported_commit=sha)))


def test_a_short_sha_is_the_mistake_the_policy_warns_about():
    """§4.1: the recorded SHA is the full commit, so an abbreviated one must not pass as pinned."""
    assert M.validate(base(imported_commit="6661b87"))


@pytest.mark.parametrize("stamp", ["2026-12-13", "2026-12-13T00:00:00", "2026-12-13 00:00:00Z", "now"])
def test_last_verified_at_is_utc_iso_with_seconds(stamp):
    assert any("last_verified_at" in p for p in M.validate(base(last_verified_at=stamp)))


@pytest.mark.parametrize("url", ["http://github.com/x", "github.com/x", "ftp://x/y", ""])
def test_urls_must_be_https(url):
    assert M.validate(base(upstream_url=url))


def test_a_mirror_that_does_not_exist_yet_is_null_not_a_guess():
    assert M.validate(base(mirror_url=None)) == []
    assert M.validate(base(mirror_url="https://github.com/agos-mirrors/x")) == []


def test_license_is_spdx_or_unverified():
    assert M.validate(base(**{"license.expression": "Apache-2.0"})) == []
    assert M.validate(base(**{"license.expression": "MIT OR Apache-2.0"})) == []
    assert M.validate(base(**{"license.expression": "UNVERIFIED"})) == []
    assert M.validate(base(**{"license.expression": "some licence"}))
    assert M.validate(base(**{"license.expression": ""}))


def test_a_list_field_rejects_a_bare_string():
    assert M.validate(base(**{"capabilities.agos_exposed": "everything"}))
    assert M.validate(base(**{"verification.tests": [""]}))


def test_validate_never_raises_on_hostile_input():
    for doc in (None, [], "manifest", 42, {"project_id": {}}, base(**{"license": None, "source": 5})):
        assert isinstance(M.validate(doc), list)


# ---------------------------------------------------------------- §6 evidence gate
def test_a_fully_evidenced_manifest_may_declare_l7():
    doc = fully_evidenced()
    assert M.validate(doc) == []
    assert M.evidenced_level(doc) == "L7"
    assert M.check(doc)["problems"] == []


@pytest.mark.parametrize("level,field", [
    ("L1", "license.expression"),
    ("L2", "mirror_url"),
    ("L2", "imported_commit"),
    ("L2", "verification.restore_test"),
    ("L3", "runtime.build_recipe"),
    ("L4", "verification.tests"),
    ("L5", "integration.adapter_path"),
    ("L5", "integration.tool_contracts"),
    ("L6", "integration.orchestrator_receipt_tests"),
    ("L7", "verification.provenance_receipt"),
    ("L7", "verification.sbom"),
])
def test_a_claim_without_its_evidence_is_refused_and_the_gap_is_named(level, field):
    doc = fully_evidenced()
    doc["integration"]["level"] = level
    node = doc
    parts = field.split(".")
    for p in parts[:-1]:
        node = node[p]
    node[parts[-1]] = None if not isinstance(node.get(parts[-1]), list) else []
    if field.endswith("restore_test") or field.endswith("expression"):
        node[parts[-1]] = "UNVERIFIED"
    result = M.check(doc)
    assert result["problems"], (level, field)
    assert any(field in p for p in result["problems"]), (level, field, result["problems"])


def test_the_gate_is_cumulative():
    """L3 evidence without L1/L2 evidence must not read as L3."""
    doc = fully_evidenced()
    doc["license"] = {"expression": "UNVERIFIED", "evidence": "UNVERIFIED"}
    doc["integration"]["level"] = "L3"
    assert M.evidenced_level(doc) == "L0"
    result = M.check(doc)
    assert any("L3" in p and "L0" in p for p in result["problems"]), result["problems"]


def test_an_honest_lower_claim_passes():
    doc = fully_evidenced()
    doc["integration"]["level"] = "L2"
    assert M.check(doc)["problems"] == []
    assert M.check(doc)["evidenced"] == "L7"


def test_missing_for_never_repeats_a_field():
    doc = base()
    for level in M.LEVELS[1:]:
        fields = M.missing_for(doc, level)
        assert len(fields) == len(set(fields)), level


def test_missing_for_rejects_an_unknown_level():
    with pytest.raises(ValueError):
        M.missing_for(base(), "L8")


def test_a_broken_manifest_is_not_credited_even_one_level():
    doc = base(project_id="Bad Id")
    result = M.check(doc)
    assert result["evidenced"] == "L0"
    assert result["problems"]


# ---------------------------------------------------------------- the YAML subset is strict on purpose
def _yaml(tmp_path, text, name="m.yaml"):
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return p


def test_yaml_and_json_of_the_same_document_parse_identically(tmp_path):
    doc = fully_evidenced()
    j = tmp_path / "m.json"
    j.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    y = tmp_path / "m.yaml"
    y.write_text("\n".join([
        'project_id: "example-project"',
        'name: "Example project"',
        'upstream_url: "https://github.com/owner/project"',
        'mirror_url: "https://github.com/agos-mirrors/example"',
        'imported_commit: "' + "1" * 40 + '"',
        'last_verified_at: "2026-12-13T00:00:00Z"',
        "license:",
        '  expression: "MIT"',
        '  evidence: "docs/ecosystem/licenses/example.txt"',
        "source:",
        '  git_history: "complete"',
        '  branches_tags: "complete"',
        '  lfs: "fetched_and_verified"',
        '  submodules: "not_used"',
        "runtime:",
        '  type: "container"',
        '  image_digest: "sha256:' + "a" * 64 + '"',
        '  build_recipe: "docs/ecosystem/recipes/example.Dockerfile"',
        "capabilities:",
        '  original_inventory: "docs/ecosystem/capabilities/example.md"',
        "  agos_exposed: []",
        "  known_gaps: []",
        "integration:",
        '  level: "L7"',
        '  adapter_path: "app/adapters/example.py"',
        "  tool_contracts:",
        '    - "example.run"',
        "  orchestrator_receipt_tests:",
        '    - "tests/test_adapters_example.py::test_receipt"',
        "security:",
        "  permissions: []",
        "  network_egress: []",
        "  secrets_required: []",
        '  threat_review: "docs/ecosystem/security/example-threats.md"',
        "verification:",
        "  tests:",
        '    - "tests/test_adapters_example.py"',
        '  sbom: "docs/ecosystem/sbom/example.spdx.json"',
        '  provenance_receipt: "docs/ecosystem/receipts/example.json"',
        '  restore_test: "docs/ecosystem/restore/example.md"',
        "",
    ]), encoding="utf-8")
    assert M.load(y) == M.load(j)


@pytest.mark.parametrize("text,needle", [
    ("a:\n\tb: 1\n", "جدولة"),
    ("a: 1\na: 2\n", "مكرر"),
    ("a:\nb: 1\n", "بلا قيمة"),
    ("a: 1\n   b: 2\n", "إزاحة"),
    ('a: "unclosed\n', "اقتباس"),
    ("- one\n- two\n", "كائنًا"),
])
def test_the_yaml_subset_refuses_what_it_does_not_implement(tmp_path, text, needle):
    with pytest.raises(M.ManifestError) as e:
        M.load(_yaml(tmp_path, text))
    assert needle in str(e.value)


def test_a_comment_line_is_not_a_field_but_a_hash_inside_a_value_is_literal(tmp_path):
    doc = M.load(_yaml(tmp_path, "# تعليق\nproject_id: \"a#b\"\n"))
    assert doc == {"project_id": "a#b"}


def test_an_empty_file_and_an_empty_mapping_are_refused(tmp_path):
    with pytest.raises(M.ManifestError):
        M.load(_yaml(tmp_path, "\n# only comments\n"))
    with pytest.raises(M.ManifestError):
        M.load(_yaml(tmp_path, "just a scalar\n"))


def test_json_with_a_bad_root_is_refised(tmp_path):
    p = tmp_path / "m.json"
    p.write_text("[]", encoding="utf-8")
    with pytest.raises(M.ManifestError):
        M.load(p)


def test_a_deep_copy_of_the_template_stays_independent():
    """Guards the tests themselves: `base()` must not share nested dicts between calls."""
    a = base()
    b = copy.deepcopy(base())
    a["license"]["expression"] = "MIT"
    assert b["license"]["expression"] == "UNVERIFIED"
