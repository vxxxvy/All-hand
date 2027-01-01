"""D-0076 (audit report 3, M-1): the README said the production database image has "14 critical and 29 high with a
fix"; the evidence scan (rescan-20261230T004907Z, production-db.grype) has 14 critical with no fix at all and 151
high, of which 29 have a fix."""
import pathlib

README = (pathlib.Path(__file__).resolve().parents[2] / "README.md").read_text(encoding="utf-8")


def test_readme_does_not_say_the_criticals_have_a_fix():
    line = next(l for l in README.splitlines() if "b513c485" in l)
    assert "14 ثغرة حرجة و29 عالية لها إصلاح" not in line
    assert "لا إصلاح لأي منها" in line and "151" in line
