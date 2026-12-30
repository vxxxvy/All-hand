"""D-0046 (found while fixing audit 2026-12-29 §7, «the gate depends on the /api/ prefix»): /openapi.json, /docs and
/redoc were outside /api/, so they answered 200 without sign-in and published the schema of every route (admin,
vault, key authority included). They are gated like /api now, and every route outside /api/ is on a closed list."""
from fastapi.testclient import TestClient

from app import auth, main

# what a browser needs before sign-in; /handoff is a static page whose token is in the URL fragment (never sent) and
# whose calls go to /api/handoff/*
PUBLIC = {"/", "/health", "/ready", "/static", "/sw.js", "/handoff"}
GATED = {"/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc"}


def test_every_route_outside_api_is_on_a_closed_list():
    # included routers do not expose .path on app.routes: the schema lists them all (include_in_schema=False aside)
    paths = {getattr(r, "path", "") for r in main.app.routes} | set(main.app.openapi()["paths"])
    outside = {p for p in paths if p and not p.startswith("/api/")}
    assert outside <= PUBLIC | GATED, sorted(outside - PUBLIC - GATED)


def test_schema_and_docs_are_closed_without_sign_in(monkeypatch):
    monkeypatch.delenv("AGOS_OPEN_MODE", raising=False)
    monkeypatch.setattr(auth, "enabled", lambda: False)
    with TestClient(main.app) as c:
        for p in sorted(GATED - {"/docs/oauth2-redirect"}):
            r = c.get(p)
            assert r.status_code in (401, 503), (p, r.status_code)
            assert "/api/admin" not in r.text, p
        for p in ("//openapi.json", "/openapi.json/", "/%6Fpenapi.json", "/docs/", "/redoc/", "/OPENAPI.JSON"):
            assert '"paths"' not in c.get(p).text, p   # no spelling of the path serves the schema
        assert c.get("/health").status_code in (200, 503)   # public routes stay public


def test_schema_opens_with_a_session(monkeypatch):
    monkeypatch.setattr(auth, "enabled", lambda: True)
    monkeypatch.setattr(auth, "session_ok", lambda request: True)
    with TestClient(main.app) as c:
        assert c.get("/openapi.json").status_code == 200
