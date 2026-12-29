"""D-0027 (adversarial audit 2026-12-29, H-5): a failed start-up bootstrap left /health answering "ok"."""
import pytest
from fastapi.testclient import TestClient

from app import bootstrap, main


def _fail():
    raise OSError("tools directory not writable")


def test_health_degraded_after_bootstrap_failure_outside_production(monkeypatch):
    monkeypatch.setenv("AGOS_BOOTSTRAP", "1")
    monkeypatch.setattr(bootstrap, "ensure", _fail)
    monkeypatch.setattr(bootstrap, "production", lambda: False)
    monkeypatch.setitem(main.BOOT, "ok", True)
    monkeypatch.setitem(main.BOOT, "error", "")
    with TestClient(main.app) as c:
        h = c.get("/health")
        assert h.status_code == 503 and h.json() == {"status": "degraded"}
        assert c.get("/ready").status_code == 503


def test_production_start_stops_on_bootstrap_failure(monkeypatch):
    monkeypatch.setenv("AGOS_BOOTSTRAP", "1")
    monkeypatch.setattr(bootstrap, "ensure", _fail)
    monkeypatch.setattr(bootstrap, "production", lambda: True)
    monkeypatch.setitem(main.BOOT, "ok", True)
    monkeypatch.setitem(main.BOOT, "error", "")
    with pytest.raises(RuntimeError, match="bootstrap failed in production"):
        with TestClient(main.app):
            pass
