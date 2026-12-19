"""scripts/f4_staging_receipt.py (review 580-E1) end to end against a REAL Postgres + PostgREST 12.2.3 with the repo's
migrations (tests/pg_stack.py): the script the owner runs on hosted Supabase staging must itself be proven to pass on
a correct store and to leave nothing behind. This is NOT the staging receipt; it proves the instrument.
"""
import json
import os
import subprocess
import sys

import pytest

from tests import pg_stack

PG_BIN, REST_BIN = pg_stack.binaries()
if not (PG_BIN and REST_BIN):
    if os.environ.get("AGOS_REQUIRE_PG_IT") == "1":
        raise RuntimeError("AGOS_REQUIRE_PG_IT=1 but Postgres/PostgREST binaries were not found")
    pytest.skip("Postgres/PostgREST binaries not available (see tests/pg_stack.py)", allow_module_level=True)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "scripts", "f4_staging_receipt.py")


@pytest.fixture(scope="module")
def pg(tmp_path_factory):
    s = pg_stack.Stack(str(tmp_path_factory.mktemp("f4rc")))
    s.init()
    s.start_rest()
    yield s
    s.stop()


def _head() -> str:
    return subprocess.run(["git", "-C", ROOT, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()


def _env(pg, **over) -> dict:
    env = {k: v for k, v in os.environ.items() if k != "AGOS_RUNS_EPHEMERAL"}
    env.update(SUPABASE_URL=pg.url, SUPABASE_SERVICE_KEY=pg.key, AGOS_ENV="staging", AGOS_BUILD_COMMIT=_head(),
               INFRA_EGRESS_HOSTS="127.0.0.1,localhost")
    env.update(over)
    return env


def test_refuses_without_the_staging_flag(pg):
    p = subprocess.run([sys.executable, SCRIPT], capture_output=True, text=True, env=_env(pg), timeout=60)
    assert p.returncode == 2 and "--i-am-staging" in p.stderr


def test_receipt_passes_on_a_correct_store_and_leaves_no_row(pg):
    pg.psql("delete from public.runs")
    p = subprocess.run([sys.executable, SCRIPT, "--i-am-staging"], capture_output=True, text=True, env=_env(pg),
                       timeout=600)
    rec = json.loads(p.stdout)
    assert p.returncode == 0, json.dumps(rec["steps"], indent=1)
    s = rec["steps"]
    assert rec["pass"] and rec["build_commit"] == rec["git_head"] == _head()
    assert s["ready_ok"]["ready"] is True and s["ready_fail"]["ready"] is False and s["ready_fail"]["reasons"]
    w = s["stale_writer"]
    assert w["first_save"] is True and w["stale_save"] is False and w["conflicted"] and w["stored_marker"] == "B2"
    f = s["first_save_refused"]
    assert f["status"] == "failed" and f["error"] == "durable_store_unavailable" and f["model_calls"] == 0
    assert s["counts_after"]["receipt_run_rows"] == 0 and s["counts_after"]["probe_rows"] == 0
    assert pg.psql("select count(*) from public.runs").strip() == "0"  # nothing left behind
    # the receipt carries no key, no URL and no host
    raw = p.stdout
    assert pg.key not in raw and pg.url not in raw and "127.0.0.1" not in raw


def test_receipt_fails_when_the_commit_is_not_this_checkout(pg):
    p = subprocess.run([sys.executable, SCRIPT, "--i-am-staging"], capture_output=True, text=True,
                       env=_env(pg, AGOS_BUILD_COMMIT="0" * 40), timeout=600)
    rec = json.loads(p.stdout)
    assert p.returncode == 1 and rec["pass"] is False and "differs" in rec["note"]
