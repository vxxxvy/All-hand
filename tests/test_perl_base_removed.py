"""perl-base is removed (not excepted) from the final stage of every Debian-based product image.

CVE-2026-151128/151129 (perl Module::Load) are unfixed in every Debian release; perl-base does not ship
Module/Load.pm and nothing in these images runs perl, so the final stages purge perl-base and fail the
build if it survives. This test keeps that from regressing: the purge must be in the final stage, after
the last apt/dpkg install, followed by the survival check, and nothing may install Debian packages later.
"""
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
IMAGES = ["Dockerfile", "sandbox_worker/Dockerfile", "toolsmith_runtime/Dockerfile"]
PURGE = "dpkg --purge --force-remove-essential --force-depends perl-base"


def final_stage(text: str) -> str:
    starts = [m.start() for m in re.finditer(r"^FROM ", text, re.M)]
    assert starts, "no FROM"
    return text[starts[-1]:]


def instructions(stage: str) -> list[str]:
    out, cur = [], ""
    for line in stage.splitlines():
        if not cur and (not line.strip() or line.lstrip().startswith("#")):
            continue
        cur += line.rstrip("\\") + " "
        if not line.rstrip().endswith("\\"):
            out.append(cur.strip())
            cur = ""
    return out


@pytest.mark.parametrize("path", IMAGES)
def test_final_stage_purges_perl_base_after_last_package_install(path):
    ins = instructions(final_stage((ROOT / path).read_text()))
    purge = [i for i, s in enumerate(ins) if PURGE in s]
    assert len(purge) == 1, f"{path}: final stage must purge perl-base exactly once"
    p = purge[0]
    assert "! command -v perl" in ins[p] and "perl-base" in ins[p].split(PURGE, 1)[1], \
        f"{path}: the purge must be followed by a survival check in the same RUN"
    installs = re.compile(r"\b(apt-get|apt|dpkg -i|deb_pin require)\b")
    assert any(installs.search(s) for s in ins[:p]), f"{path}: purge must follow the package install step"
    for s in ins[p + 1:]:
        assert not installs.search(s), f"{path}: Debian package step after the perl-base purge: {s[:80]}"


@pytest.mark.parametrize("path", IMAGES)
def test_no_perl_use_in_image_entrypoints(path):
    stage = final_stage((ROOT / path).read_text())
    assert not re.search(r"\bperl\b(?!-base| 5\.40|-modules)", "\n".join(
        l for l in stage.splitlines() if not l.lstrip().startswith("#") and PURGE not in l and "command -v perl" not in l)), \
        f"{path}: final stage references perl"
