#!/usr/bin/env python3
"""F4 staging receipt (review 580-E1): run ONCE by the owner against the STAGING run store (hosted Supabase) and,
optionally, a staging AGOS instance, on the exact commit under review. Prints one JSON receipt; it carries no key,
no URL and no host (only a sha256 of the store host, so two receipts can be compared).

  AGOS_BUILD_COMMIT=<sha under review> SUPABASE_URL=<staging> SUPABASE_SERVICE_KEY=<staging service key> \\
    python scripts/f4_staging_receipt.py --i-am-staging [--app-url https://<staging instance>] \\
                                         [--app-url-broken https://<instance started with a broken store>] > receipt.json

Never point it at production: it writes and deletes rows in the runs table (only its own: one random run id and
this process's probe rows), and refuses to start without --i-am-staging.

Steps (each in its own Python process, so no in-memory state is shared between "writers"):
  counts_before / counts_after  probe rows and this receipt's run rows, by id (proves cleanup: both end at 0 here)
  ready_ok           store.readiness() is ready: a read, a probe write that reads back, and its delete
  ready_fail         same code, same store, with a key that is not a key: not ready (503 path), with its reason
  stale_writer       writer A saves a run (rev 1); another writer moves the row to rev 2; A's next save is refused
                     as a conflict, A is marked conflicted, and the other writer's state is still the stored one
  first_save_refused main.launch() with a store that refuses writes: the run is "failed" with
                     error durable_store_unavailable, and the model was never called (nothing executed)
  app_ready / app_ready_broken (optional) GET /ready on the given instances: 200 / 503
Exit status 0 only when every step that ran passed. What it does NOT prove: a store that answers reads but refuses
writes on hosted Supabase (grants revoked); that is proven on a real Postgres + PostgREST in CI
(tests/test_f4_probe_postgres.py), not here.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import secrets
import subprocess
import sys
import time
from urllib.parse import urlsplit

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCHEMA = "agos-f4-staging-receipt-v1"
RUN_PREFIX = "f4rc"  # 4 + 8 hex = a 12-char run id this script owns; never an id the app generates (12 hex)
BAD_KEY = "not-a-key"


def _checked(url: str) -> str:
    """The destination check of app/egress.py when this build has it (#579: substrate hosts only, https, no URL
    credentials); otherwise the URL as given. Staging app URLs need their host in INFRA_EGRESS_HOSTS there."""
    try:
        from app import egress  # noqa: PLC0415
    except ImportError:
        return url
    return egress.check_infra(url)


def _http(method: str, url: str, **kw):
    """The script's only HTTP request site."""
    import httpx  # noqa: PLC0415
    return httpx.request(method, _checked(url), timeout=kw.pop("timeout", 15), **kw)


def _git_head() -> str:
    try:
        return subprocess.run(["git", "-C", ROOT, "rev-parse", "HEAD"], capture_output=True, text=True,
                              timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


# ------------------------------------------------------------------ steps (child processes)

async def _counts(run_id: str) -> dict:
    from app import store  # noqa: PLC0415
    out = {}
    for k, flt in (("probe_rows", f"like.{store.PROBE_PREFIX}*"), ("receipt_run_rows", f"eq.{run_id}")):
        r = _http("GET", f"{store.URL}/rest/v1/{store.TABLE}", headers=store._h(), params={"id": flt, "select": "id"})
        out[k] = len(r.json()) if r.status_code == 200 else f"http_{r.status_code}"
    return {"pass": all(isinstance(v, int) for v in out.values()), **out}


async def _ready() -> dict:
    from app import store  # noqa: PLC0415
    r = await store.readiness()
    return {"ready": r["ready"], "backend": r["backend"], "reasons": r["reasons"], "probe_ok": r["probe_ok"],
            "probe_cleanup_error": r["probe_cleanup_error"], "instance": r["instance"]}


async def _stale_writer(run_id: str) -> dict:
    from app import store  # noqa: PLC0415
    run = {"id": run_id, "goal": "f4 staging receipt", "status": "running", "result": "", "agents_spawned": 0,
           "owner": "f4-staging-receipt", "created_at": time.time(), "heartbeat_at": time.time(), "marker": "A1"}
    store.begin_writer(run_id)
    first = await store.save(run)
    # another writer (another instance) writes the row next: rev 1 -> 2, its own marker
    g = _http("GET", f"{store.URL}/rest/v1/{store.TABLE}", headers=store._h(),
              params={"id": f"eq.{run_id}", "select": "data"})
    data = (g.json() or [{}])[0].get("data") or {}
    other = {**data, "rev": 2, "marker": "B2"}
    p = _http("PATCH", f"{store.URL}/rest/v1/{store.TABLE}", headers={**store._h(), "Prefer": "return=minimal"},
              params={"id": f"eq.{run_id}", "data->>rev": "eq.1"}, json={"data": other})
    second = await store.save({**run, "marker": "A2", "heartbeat_at": time.time()})
    stored = await store.load(run_id) or {}
    res = {"first_save": first, "rev_after_first": data.get("rev"), "other_writer_http": p.status_code,
           "stale_save": second, "conflicted": run_id in store.conflicted(),
           "stored_marker": stored.get("marker"), "stored_rev": stored.get("rev"),
           "last_conflict": store.STATE.get("last_conflict", "")}
    res["pass"] = (first is True and data.get("rev") == 1 and p.status_code < 300 and second is False
                   and res["conflicted"] and res["stored_marker"] == "B2" and res["stored_rev"] == 2)
    return res


async def _first_save_refused() -> dict:
    from app import main, store  # noqa: PLC0415
    calls = [0]

    class NoModel:  # counts calls: a refused run must never reach the model
        usage = type("U", (), {"as_dict": lambda s: {}, "load": lambda s, *_: None, "last_error": None})()

        async def chat(self, *a, **k):
            calls[0] += 1
            raise RuntimeError("model must not be called")

        chat_json = chat_long = chat

        async def close(self):
            pass

    cfg = type("C", (), {"provider": "free", "owner": True, "public": lambda s: {"provider": "free"}})()
    store.RETRY_DELAY = 0.05
    run = await main.launch(main.RunRequest(goal="f4 staging receipt"), "f" * 64, cfg, llm_factory=lambda c: NoModel())
    for _ in range(50):
        if run.status != "running":
            break
        await asyncio.sleep(0.1)
    res = {"status": run.status, "error": run.error, "saved": run.saved, "model_calls": calls[0],
           "last_write_error": store.STATE.get("last_write_error", "")}
    res["pass"] = run.status == "failed" and run.error == "durable_store_unavailable" and calls[0] == 0
    return res


def _child(step: str, run_id: str) -> None:
    sys.path.insert(0, ROOT)
    fn = {"counts": lambda: _counts(run_id), "ready": _ready, "stale_writer": lambda: _stale_writer(run_id),
          "first_save_refused": _first_save_refused}[step]
    try:
        out = asyncio.run(fn())
    except Exception as e:  # noqa: BLE001  the type only: an exception text may carry a URL
        out = {"pass": False, "exception": type(e).__name__}
    print(json.dumps(out, default=str))


# ------------------------------------------------------------------ driver

def _run_child(step: str, run_id: str, env_over: dict | None = None) -> dict:
    env = {**os.environ, **(env_over or {}), "PYTHONPATH": ROOT}
    env.pop("AGOS_RUNS_EPHEMERAL", None)
    p = subprocess.run([sys.executable, os.path.abspath(__file__), "--child", step, "--run-id", run_id],
                       capture_output=True, text=True, timeout=180, env=env, cwd=ROOT)
    try:
        return json.loads(p.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"pass": False, "exit": p.returncode, "error": "no result (child stderr withheld: may carry a URL)"}


def _get(url: str) -> int | str:
    import httpx  # noqa: PLC0415
    try:
        return _http("GET", url.rstrip("/") + "/ready", timeout=20).status_code
    except httpx.HTTPError as e:
        return type(e).__name__


def drive(a) -> dict:
    url, key = os.environ.get("SUPABASE_URL", ""), os.environ.get("SUPABASE_SERVICE_KEY", "")
    if not (url and key):
        raise SystemExit("SUPABASE_URL and SUPABASE_SERVICE_KEY (staging) must be set")
    run_id = RUN_PREFIX + secrets.token_hex(4)
    rec = {"schema": SCHEMA, "build_commit": os.environ.get("AGOS_BUILD_COMMIT", ""), "git_head": _git_head(),
           "store_host_sha256": hashlib.sha256((urlsplit(url).hostname or "").encode()).hexdigest(),
           "run_id": run_id, "started_at": round(time.time(), 3), "steps": {}}
    s = rec["steps"]
    s["counts_before"] = _run_child("counts", run_id)
    s["ready_ok"] = _run_child("ready", run_id)
    s["ready_ok"]["pass"] = s["ready_ok"].get("ready") is True
    s["ready_fail"] = _run_child("ready", run_id, {"SUPABASE_SERVICE_KEY": BAD_KEY})
    s["ready_fail"]["pass"] = s["ready_fail"].get("ready") is False and bool(s["ready_fail"].get("reasons"))
    s["stale_writer"] = _run_child("stale_writer", run_id)
    s["first_save_refused"] = _run_child("first_save_refused", run_id, {"SUPABASE_SERVICE_KEY": BAD_KEY})
    # cleanup: this receipt's run row (the probe rows are deleted by the probe itself)
    import httpx  # noqa: PLC0415
    h = {"apikey": key, "Authorization": f"Bearer {key}"}
    try:
        d = _http("DELETE", f"{url.rstrip('/')}/rest/v1/runs", headers=h, params={"id": f"eq.{run_id}"})
        s["cleanup"] = {"http": d.status_code, "pass": d.status_code < 300}
    except httpx.HTTPError as e:
        s["cleanup"] = {"error": type(e).__name__, "pass": False}
    s["counts_after"] = _run_child("counts", run_id)
    s["counts_after"]["pass"] = (s["counts_after"].get("pass") is True and s["counts_after"].get("receipt_run_rows") == 0
                                 and s["counts_after"].get("probe_rows") == s["counts_before"].get("probe_rows"))
    if a.app_url:
        code = _get(a.app_url)
        s["app_ready"] = {"http": code, "pass": code == 200}
    if a.app_url_broken:
        code = _get(a.app_url_broken)
        s["app_ready_broken"] = {"http": code, "pass": code == 503}
    rec["finished_at"] = round(time.time(), 3)
    rec["pass"] = all(v.get("pass") is True for v in s.values()) and bool(rec["build_commit"]) \
        and rec["build_commit"] == rec["git_head"]
    if rec["build_commit"] != rec["git_head"]:
        rec["note"] = "AGOS_BUILD_COMMIT differs from this checkout's HEAD: not a receipt for that commit"
    return rec


def main_() -> int:
    sys.path.insert(0, ROOT)  # run as a script: app/ is beside scripts/, not on the path
    from app import boot  # noqa: F401,PLC0415  the services' start-up (app/ports.py)
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--i-am-staging", action="store_true", help="required: the store is NOT production")
    ap.add_argument("--app-url", default="")
    ap.add_argument("--app-url-broken", default="")
    ap.add_argument("--child", default="")
    ap.add_argument("--run-id", default="")
    a = ap.parse_args()
    if a.child:
        _child(a.child, a.run_id)
        return 0
    if not a.i_am_staging:
        print("refused: pass --i-am-staging (this writes and deletes rows in the runs table)", file=sys.stderr)
        return 2
    rec = drive(a)
    print(json.dumps(rec, indent=2, ensure_ascii=False))
    return 0 if rec["pass"] else 1


if __name__ == "__main__":
    sys.exit(main_())
