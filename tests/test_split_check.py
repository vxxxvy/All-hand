"""scripts/split_check.py (directive 11, K5 / F1): the split is measured on the six repositories, and any file left
behind, missing repository or duplicated blob fails it."""
from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("split_check", ROOT / "scripts" / "split_check.py")
sc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sc)


def repo(root: Path, name: str, files: dict[str, str]) -> Path:
    p = root / name
    p.mkdir()
    subprocess.run(["git", "init", "-q", str(p)], check=True)
    for f, text in files.items():
        (p / f).parent.mkdir(parents=True, exist_ok=True)
        (p / f).write_text(text, encoding="utf-8")
    subprocess.run(["git", "-C", str(p), "add", "-A"], check=True)
    return p


def split_done(root: Path) -> dict[str, Path]:
    return {
        "All-hand": repo(root, "All-hand", {"app/main.py": "app", "README.md": "AGOS"}),
        "All-hand-private": repo(root, "All-hand-private", {"runner/run.py": "runner"}),
        "All-hand-docs": repo(root, "All-hand-docs", {"docs/a.md": "doc", "ledger/defects.jsonl": "{}"}),
        "All-hand-evidence": repo(root, "All-hand-evidence", {"e/1.json": "evidence"}),
        "All-hand-tools": repo(root, "All-hand-tools", {"README.md": "tools", "tools/web.py": "tool"}),
        "All-hand-apps": repo(root, "All-hand-apps", {"ui/index.html": "ui", "web/index.html": "web"}),
    }


def failed(results):
    return [(label, detail) for label, ok, detail in results if not ok]


def test_a_finished_split_passes(tmp_path):
    repos = split_done(tmp_path)
    assert failed(sc.check(repos)) == []
    assert sc.main([f"--repo={n}={p}" for n, p in repos.items()]) == 0


@pytest.mark.parametrize("name,path,label", [
    ("All-hand", "docs/left.md", "S-DOCS"), ("All-hand", "ledger/x.jsonl", "S-DOCS"),
    ("All-hand", "ui/left.html", "S-APPS"), ("All-hand", "web/left.html", "S-APPS"),
])
def test_a_directory_left_in_all_hand_fails(tmp_path, name, path, label):
    repos = split_done(tmp_path)
    (repos[name] / path).parent.mkdir(parents=True, exist_ok=True)
    (repos[name] / path).write_text("left behind " + path, encoding="utf-8")
    subprocess.run(["git", "-C", str(repos[name]), "add", "-A"], check=True)
    assert [l for l, _ in failed(sc.check(repos))] == [label]


def test_an_untracked_file_does_not_count(tmp_path):
    repos = split_done(tmp_path)
    (repos["All-hand"] / "docs").mkdir()
    (repos["All-hand"] / "docs/untracked.md").write_text("x", encoding="utf-8")
    assert failed(sc.check(repos)) == []


def test_a_missing_destination_fails(tmp_path):
    repos = split_done(tmp_path)
    subprocess.run(["git", "-C", str(repos["All-hand-apps"]), "rm", "-q", "--cached", "web/index.html"], check=True)
    assert failed(sc.check(repos)) == [("S-APPS", "All-hand-apps web/: 0 files tracked")]


def test_tools_repository_with_only_its_readme_fails(tmp_path):
    repos = split_done(tmp_path)
    subprocess.run(["git", "-C", str(repos["All-hand-tools"]), "rm", "-q", "--cached", "tools/web.py"], check=True)
    assert [l for l, _ in failed(sc.check(repos))] == ["S-TOOLS"]


def test_the_same_content_in_two_repositories_fails_even_under_another_name(tmp_path):
    repos = split_done(tmp_path)
    (repos["All-hand"] / "copy_of_doc.txt").write_text("doc", encoding="utf-8")
    subprocess.run(["git", "-C", str(repos["All-hand"]), "add", "-A"], check=True)
    (f,) = failed(sc.check(repos))
    assert f[0] == "S-DUP" and f[1].startswith("1 blobs")


def test_a_repository_not_given_is_unverifiable_and_fails(tmp_path):
    repos = split_done(tmp_path)
    del repos["All-hand-evidence"]
    assert failed(sc.check(repos)) == [("S-REPO", "All-hand-evidence: UNVERIFIABLE, no checkout given")]
    assert sc.main([f"--repo={n}={p}" for n, p in repos.items()]) == 1


def test_an_unknown_repository_name_is_refused(tmp_path):
    with pytest.raises(SystemExit):
        sc.main([f"--repo=All-hand-extra={tmp_path}"])
