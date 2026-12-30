"""D-0031 (متوسط): adversarial audit 2026-12-29, M-4. The external holdout test printed its recall and asserted
nothing, and AGOS_EXTERNAL_HOLDOUT was set nowhere in CI, so it was always skipped. Now the recall is asserted
against a floor and CI writes the owner's secret AGOS_EXTERNAL_HOLDOUT_JSON to a file when it exists.
Ledger: ledger/defects.jsonl."""
import json
import pathlib

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]


def test_D0031_ci_wires_the_secret():
    ci = (ROOT / ".github/workflows/ci.yml").read_text()
    assert "secrets.AGOS_EXTERNAL_HOLDOUT_JSON" in ci and "AGOS_EXTERNAL_HOLDOUT=" in ci


def test_D0031_recall_is_asserted(tmp_path, monkeypatch):
    import tests.test_audit7 as t7
    p = tmp_path / "h.json"
    p.write_text(json.dumps(["write me a short poem about the sea", "plan a three day trip to taif for my family"]))
    monkeypatch.setenv("AGOS_EXTERNAL_HOLDOUT", str(p))
    with pytest.raises(AssertionError, match="recall"):
        t7.test_n1_external_holdout_if_present()
