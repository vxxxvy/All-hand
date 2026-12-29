"""Authorized browser sessions against the real worker code and a real Chromium (local Playwright).

The worker runs as a subprocess (uvicorn, same code as the container) with Chromium told to resolve *.test names
to the local test site; BROWSER_TEST_ALLOW_HOSTS lets only those *.test names past the public-address rule, so
127.0.0.1 itself, metadata and every other internal address stay blocked. Skipped when Playwright is not installed
(CI runs the mock-worker tests in tests/test_browser_sessions.py and builds the worker image)."""
import os
import socket
import subprocess
import sys
import time

import httpx
import pytest

pytest.importorskip("playwright")
pytest.importorskip("publicsuffixlist")

sys.path.insert(0, os.path.dirname(__file__))
import bs_scenario  # noqa: E402
import bs_testsite  # noqa: E402

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
SECRET = "test-worker-secret-live-not-real"
# Chromium no longer resolves names: every connection goes through browser_worker/pinproxy.py, which resolves in
# Python (review 2026-12-29, DNS rebinding). So the test maps *.test there, in the worker process only.
LAUNCH = ("import socket; _g = socket.getaddrinfo; "
          "socket.getaddrinfo = lambda h, p, *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('127.0.0.1', int(p or 0)))] "
          "if str(h).endswith('.test') else _g(h, p, *a, **k); "
          "import worker, uvicorn, sys; worker.LAUNCH_ARGS.append('--host-resolver-rules=MAP *.test 127.0.0.1'); "
          "uvicorn.run(worker.app, host='127.0.0.1', port=int(sys.argv[1]), log_level='info')")


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


@pytest.fixture(scope="module")
def live(tmp_path_factory):
    srv = bs_testsite.serve(0)
    sport = srv.server_address[1]
    wport = _free_port()
    logf = tmp_path_factory.mktemp("w") / "worker.log"
    env = {**os.environ, "BROWSER_WORKER_SECRET": SECRET, "PYTHONUNBUFFERED": "1",
           "BROWSER_TEST_ALLOW_HOSTS": "shop.test,sso.test,evil.test,cdn.test,tracker.test",
           # the Playwright driver (Node) resolves *.test too, for third-party route.fetch() of session pages
           "NODE_OPTIONS": (os.environ.get("NODE_OPTIONS", "") + " --require "
                            + os.path.abspath(os.path.join(os.path.dirname(__file__), "bs_dns_shim.js"))).strip()}
    with open(logf, "wb") as out:
        proc = subprocess.Popen([sys.executable, "-c", LAUNCH, str(wport)], cwd=os.path.join(ROOT, "browser_worker"),
                                env=env, stdout=out, stderr=subprocess.STDOUT)
    try:
        for _ in range(120):
            try:
                if httpx.get(f"http://127.0.0.1:{wport}/health", timeout=2).json().get("status") == "ok":
                    break
            except (httpx.HTTPError, ValueError):
                pass
            time.sleep(0.5)
        else:
            raise RuntimeError("worker did not start: " + logf.read_text()[-2000:])
        yield bs_scenario.T(
            worker_url=f"http://127.0.0.1:{wport}", secret=SECRET, site=f"http://{{host}}:{sport}",
            log=lambda: list(bs_testsite.LOG), reset=bs_testsite.LOG.clear, internal=f"http://127.0.0.1:{sport}",
            worker_logs=lambda: logf.read_text())
    finally:
        proc.terminate()
        proc.wait(10)
        srv.shutdown()


def test_full_scenario_with_real_chromium(live, monkeypatch, tmp_path, caplog):
    checks = bs_scenario.full_scenario(monkeypatch, tmp_path, live, caplog)
    must = {k: v for k, v in checks.items() if not k.startswith("note_")}
    assert all(must.values()) and len(must) == 11, checks
    # known, pre-existing limit (documented): Playwright's route() does not see main-frame redirect hops, so an
    # internal hop is requested (blind GET) before the worker discards the page. Session cookies never go there.
    print("notes:", {k: v for k, v in checks.items() if k.startswith("note_")})
    h = httpx.get(live.worker_url + "/health").json()
    assert h["sessions"]["live_logins"] == 0 and h["sessions"]["live_session_contexts"] == 0
    assert h["test_allow_hosts"] == ["cdn.test", "evil.test", "shop.test", "sso.test", "tracker.test"]
    assert h["sessions"]["stats"]["blocked_writes"] >= 1 and h["sessions"]["stats"]["revoked_contexts"] == 1


def test_bad_signature_refused_on_every_session_endpoint(live):
    for p in ("/login/start", "/login/frame", "/login/input", "/login/save", "/login/cancel", "/sessions/revoke"):
        r = httpx.post(live.worker_url + p, content=b"{}", headers={"x-agos-ts": str(int(time.time())),
                                                                   "x-agos-signature": "0" * 64})
        assert r.status_code == 401, p

