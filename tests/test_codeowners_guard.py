"""REVIEW_15 §2, #667 item 1: the last CODEOWNERS pattern that matches REVIEWERS, the runner gate scripts and
CODEOWNERS itself names @all-us and nobody else.

GitHub applies the last matching pattern of .github/CODEOWNERS, with gitignore rules: a leading "/" anchors the
pattern at the root, a trailing "/" matches a directory and everything under it, "*" does not cross "/", "**" does,
and a pattern without "/" (other than a trailing one) matches at any depth."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
GUARDED = ("REVIEWERS", "scripts/runner_deploy_gate.py", "scripts/deploy_runner.sh", ".github/CODEOWNERS")


def _regex(pattern: str) -> re.Pattern:
    directory = pattern.endswith("/")
    p = pattern.rstrip("/")
    anchored = p.startswith("/") or "/" in p
    p = p.lstrip("/")
    out = ""
    i = 0
    while i < len(p):
        if p.startswith("**", i):
            out += ".*"
            i += 2
        elif p[i] == "*":
            out += "[^/]*"
            i += 1
        elif p[i] == "?":
            out += "[^/]"
            i += 1
        else:
            out += re.escape(p[i])
            i += 1
    head = "" if anchored else "(?:.*/)?"
    tail = "/.*" if directory else "(?:/.*)?"
    return re.compile(f"^{head}{out}{tail}$")


def rules(text: str) -> list[tuple[str, list[str]]]:
    out = []
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            pattern, *owners = line.split()
            out.append((pattern, owners))
    return out


def owners_of(path: str, text: str) -> list[str] | None:
    found = None
    for pattern, owners in rules(text):
        if _regex(pattern).match(path):
            found = owners
    return found


def codeowners() -> str:
    return (ROOT / ".github" / "CODEOWNERS").read_text(encoding="utf-8")


@pytest.mark.parametrize("path", GUARDED)
def test_the_guarded_paths_are_owned_by_all_us_alone(path):
    assert owners_of(path, codeowners()) == ["@all-us"], path


@pytest.mark.parametrize("later", ["*  @all-us @reeveero-tech", "/scripts/  @reeveero-tech", "REVIEWERS  @xuuux-voox",
                                   "/.github/  @all-us @reeveero-tech", "*.sh  @reeveero-tech",
                                   "/scripts/**  @all-us @reeveero-tech", "/scripts/runner_*.py  @reeveero-tech"])
def test_a_later_pattern_that_adds_an_owner_is_caught(later):
    text = codeowners() + "\n" + later + "\n"
    assert any(owners_of(p, text) != ["@all-us"] for p in GUARDED), later


def test_the_matcher_follows_the_last_pattern_rule():
    text = "*  @a @b\n/scripts/  @c\n/scripts/x.sh  @d\n"
    assert owners_of("scripts/x.sh", text) == ["@d"]
    assert owners_of("scripts/y.sh", text) == ["@c"]
    assert owners_of("README.md", text) == ["@a", "@b"]
    assert owners_of("REVIEWERS", "/scripts/  @c\n") is None
    assert owners_of("a/b/REVIEWERS", "REVIEWERS  @e\n") == ["@e"]
    assert owners_of("REVIEWERS", "/a/REVIEWERS  @e\n") is None
