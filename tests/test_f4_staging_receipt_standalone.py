"""scripts/f4_staging_receipt.py runs as a script (no PYTHONPATH, any cwd): it starts the services (app/boot.py)
only after it put the checkout on the path, and refuses without --i-am-staging. No Postgres needed, unlike
tests/test_f4_staging_receipt_postgres.py, which CI alone runs."""
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "scripts", "f4_staging_receipt.py")


def test_runs_standalone_and_refuses_without_the_staging_flag(tmp_path):
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    p = subprocess.run([sys.executable, SCRIPT], capture_output=True, text=True, env=env, cwd=tmp_path, timeout=60)
    assert "ModuleNotFoundError" not in p.stderr, p.stderr[-2000:]
    assert p.returncode == 2 and "--i-am-staging" in p.stderr, (p.returncode, p.stderr[-2000:])
