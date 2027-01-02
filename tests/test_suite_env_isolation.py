"""REVIEW_19 R19-3 (D-0180): the suite isolates its state from the environment of whoever runs it.

Directive 11 §1.5 told the executor to set AGOS_VAULT_PATH; with it (and AGOS_BYOK_KEK) set, the suite read the
caller's data directory and key: all-us measured 9 failed, 96 passed on fa1e90ca, 105 passed without the two
variables. tests/conftest.py now gives every worker its own data directory and drops AGOS_BYOK_KEK before app/ is
imported; tests that need either set it themselves (monkeypatch), as before.
"""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FILES = ["tests/test_core.py", "tests/test_offline.py", "tests/test_audit_regressions.py",
         "tests/adversarial/test_D0074.py"]


def _run(extra_env: dict, *args: str) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "AGOS_"))}
    env.update({"AGOS_ENV": "dev", "PYTHONPATH": str(ROOT)}, **extra_env)
    return subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *args, *FILES],
                          cwd=ROOT, env=env, capture_output=True, text=True, timeout=900)


@pytest.mark.parametrize("workers", [["-n", "2"], ["-p", "no:xdist"]], ids=["n2", "no-xdist"])
def test_suite_ignores_the_callers_vault_path_and_kek(workers):
    pytest.importorskip("xdist")
    with tempfile.TemporaryDirectory() as d:
        # all-us's command: AGOS_VAULT_PATH names a directory, and a 48-character KEK is set
        r = _run({"AGOS_VAULT_PATH": d, "AGOS_BYOK_KEK": "k" * 48}, *workers)
        assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-2000:]
        assert os.listdir(d) == [], f"the suite wrote into the caller's directory: {os.listdir(d)}"


def test_each_worker_has_its_own_data_directory(tmp_path):
    pytest.importorskip("xdist")
    probe = tmp_path / "test_probe_vault.py"
    out = tmp_path / "out"
    out.mkdir()
    body = ("import os, pathlib\n"
            f"OUT = pathlib.Path({str(out)!r})\n"
            "def _note(name):\n"
            "    w = os.environ.get('PYTEST_XDIST_WORKER', 'main')\n"
            "    (OUT / f'{w}-{name}').write_text(w + ' ' + os.environ['AGOS_VAULT_PATH'])\n")
    body += "".join(f"def test_{i}(): _note('{i}')\n" for i in range(8))
    body += "def test_kek(): assert 'AGOS_BYOK_KEK' not in os.environ\n"
    probe.write_text(body)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "AGOS_"))}
    env.update({"AGOS_ENV": "dev", "PYTHONPATH": str(ROOT), "AGOS_VAULT_PATH": str(tmp_path / "shared" / "v.json"),
                "AGOS_BYOK_KEK": "k" * 48})
    (tmp_path / "conftest.py").write_text((ROOT / "tests" / "conftest.py").read_text(encoding="utf-8"),
                                          encoding="utf-8")
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-n", "2", str(probe)],
                       cwd=tmp_path, env=env, capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-2000:]
    seen: dict[str, set[str]] = {}
    for f in out.iterdir():
        worker, path = f.read_text().split(" ", 1)
        seen.setdefault(worker, set()).add(path)
    paths = {p for ps in seen.values() for p in ps}
    assert sum(1 for _ in out.iterdir()) == 8 and set(seen) == {"gw0", "gw1"}, sorted(f.name for f in out.iterdir())
    assert str(tmp_path / "shared" / "v.json") not in paths
    assert all(len(ps) == 1 for ps in seen.values()), seen  # one directory per worker, for all its tests
    assert len(paths) == 2, seen  # and the two workers do not share one
