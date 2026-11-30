"""Authorized browser sessions end to end against the REAL worker container (browser_worker/Dockerfile).

Opt-in: AGOS_DOCKER_E2E=1 and an image tag in AGOS_BROWSER_IMAGE (default agos-browser:bs-e2e), built from
browser_worker/ beforehand:  docker build -t agos-browser:bs-e2e browser_worker
The test site runs in a second container from the same image (python is there). Both use the host network, and
the worker container maps the fake *.test names to 127.0.0.1 with --add-host; BROWSER_TEST_ALLOW_HOSTS lets only
those reserved *.test names through, so 127.0.0.1, `site-internal`, metadata and every other internal address are
still refused. The app side runs here, in pytest, exactly as in production (signed calls to the worker URL)."""
import os
import socket
import subprocess
import sys
import time
import uuid

import httpx
import pytest

if os.environ.get("AGOS_DOCKER_E2E") != "1":
    pytest.skip("docker end-to-end test: set AGOS_DOCKER_E2E=1", allow_module_level=True)

sys.path.insert(0, os.path.dirname(__file__))
import bs_scenario  # noqa: E402

HERE = os.path.abspath(os.path.dirname(__file__))
IMAGE = os.environ.get("AGOS_BROWSER_IMAGE", "agos-browser:bs-e2e")
SECRET = "test-worker-secret-docker-not-real"
HOSTS = ("shop.test", "sso.test", "evil.test", "cdn.test", "tracker.test", "site-internal")


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _docker(*a, check=True) -> str:
    return subprocess.run(["docker", *a], check=check, capture_output=True, text=True).stdout


@pytest.fixture(scope="module")
def stack():
    tag = uuid.uuid4().hex[:8]
    site, work = f"bs-e2e-site-{tag}", f"bs-e2e-worker-{tag}"
    sport, wport = _free_port(), _free_port()
    add_hosts = [x for h in HOSTS for x in ("--add-host", f"{h}:127.0.0.1")]
    try:
        _docker("run", "-d", "--name", site, "--network", "host", "-v", f"{HERE}:/s:ro", "--entrypoint", "python",
                IMAGE, "/s/bs_testsite.py", str(sport), f"http://site-internal:{sport}")
        _docker("run", "-d", "--name", work, "--network", "host", "--shm-size", "1g", *add_hosts,
                "-e", f"BROWSER_WORKER_SECRET={SECRET}",
                "-e", "BROWSER_TEST_ALLOW_HOSTS=shop.test,sso.test,evil.test,cdn.test,tracker.test",
                IMAGE, "uvicorn", "worker:app", "--host", "127.0.0.1", "--port", str(wport), "--workers", "1")
        url = f"http://127.0.0.1:{wport}"
        for _ in range(120):
            try:
                if httpx.get(url + "/health", timeout=2).json().get("status") == "ok":
                    break
            except (httpx.HTTPError, ValueError):
                pass
            time.sleep(0.5)
        else:
            raise RuntimeError("worker container did not start: " + _docker("logs", work, check=False))
        base = f"http://127.0.0.1:{sport}"
        yield bs_scenario.T(
            worker_url=url, secret=SECRET, site=f"http://{{host}}:{sport}",
            log=lambda: httpx.get(base + "/__log").json(), reset=lambda: httpx.get(base + "/__reset"),
            internal=f"http://site-internal:{sport}",
            worker_logs=lambda: subprocess.run(["docker", "logs", work], capture_output=True, text=True).stdout
            + subprocess.run(["docker", "logs", work], capture_output=True, text=True).stderr)
    finally:
        for n in (site, work):
            _docker("rm", "-f", n, check=False)


def test_real_container_end_to_end(stack, monkeypatch, tmp_path, caplog):
    h = httpx.get(stack.worker_url + "/health").json()
    assert h["status"] == "ok" and h["chromium"].startswith("131.")
    checks = bs_scenario.full_scenario(monkeypatch, tmp_path, stack, caplog)
    must = {k: v for k, v in checks.items() if not k.startswith("note_")}
    assert all(must.values()) and len(must) == 11, checks
    print("checks:", checks)
    h = httpx.get(stack.worker_url + "/health").json()
    assert h["sessions"]["live_logins"] == 0 and h["sessions"]["live_session_contexts"] == 0
    assert h["sessions"]["stats"]["revoked_contexts"] == 1 and h["sessions"]["stats"]["blocked_writes"] >= 1


def test_unsigned_calls_to_the_container_fail(stack):
    for p in ("/login/start", "/login/input", "/login/save", "/sessions/revoke", "/render"):
        assert httpx.post(stack.worker_url + p, content=b"{}").status_code == 401, p
