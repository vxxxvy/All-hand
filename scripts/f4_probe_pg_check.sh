#!/usr/bin/env bash
# F4 readiness probe + run durability against a REAL Postgres + PostgREST (not a mock), reproducibly.
#
# Uses the pinned PostgREST of .github/workflows/ci.yml (same version, same SHA-256), downloads it into a temp dir
# when `postgrest` is not on PATH (or AGOS_IT_POSTGREST_BIN is unset), and the newest /usr/lib/postgresql/*/bin
# (or AGOS_IT_PG_BIN). Applies the repo's migrations/ (tests/pg_stack.py) and runs:
#   tests/test_f4_probe_postgres.py                                  probe, cleanup, TTL, lists, fail closed
#   tests/test_backup_restore_postgres.py (probe test + full set)    real deploy/db-backup.sh + restore-verify.sh
# AGOS_REQUIRE_PG_IT=1: a missing binary fails, never skips. Hosted Supabase is NOT exercised (PostgREST is its REST
# layer; the gateway, role setup and quotas of the hosted service are not).
# Usage: scripts/f4_probe_pg_check.sh            (from the repo root; needs python deps of requirements-dev.txt)
set -euo pipefail
cd "$(dirname "$0")/.."
export PYTHONPATH=".${PYTHONPATH:+:$PYTHONPATH}"
POSTGREST_VERSION="$(sed -n 's/^ *POSTGREST_VERSION: "\(.*\)"/\1/p' .github/workflows/ci.yml)"
POSTGREST_SHA256="$(sed -n 's/^ *POSTGREST_SHA256: "\(.*\)"/\1/p' .github/workflows/ci.yml)"
if [ -z "${AGOS_IT_POSTGREST_BIN:-}" ] && ! command -v postgrest >/dev/null; then
  dir="$(mktemp -d)"
  curl -fsSL -o "$dir/postgrest.tar.xz" \
    "https://github.com/PostgREST/postgrest/releases/download/v${POSTGREST_VERSION}/postgrest-v${POSTGREST_VERSION}-linux-static-x64.tar.xz"
  echo "${POSTGREST_SHA256}  $dir/postgrest.tar.xz" | sha256sum -c -
  tar -C "$dir" -xJf "$dir/postgrest.tar.xz" postgrest
  export AGOS_IT_POSTGREST_BIN="$dir/postgrest"
fi
"${AGOS_IT_POSTGREST_BIN:-postgrest}" --version | grep -F "PostgREST ${POSTGREST_VERSION}"
python -c 'from tests import pg_stack; pg, _ = pg_stack.binaries(); assert pg, "no Postgres binaries"; print("postgres bin:", pg)'
export AGOS_REQUIRE_PG_IT=1
python -m pytest -q -rs tests/test_f4_probe_postgres.py \
  tests/test_backup_restore_postgres.py::test_a_leftover_readiness_probe_row_is_harmless_in_backup_and_restore \
  tests/test_backup_restore_postgres.py::test_full_set_restores_into_an_empty_server_and_matches_fact_by_fact
