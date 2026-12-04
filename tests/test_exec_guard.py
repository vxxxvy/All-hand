"""Exec guard (app/exec_guard.py): off by default; with ALLOW_CODE_EXEC=1 code runs only for the owner or an
owner-issued token (stored hashed in a file, never the database), under quotas, caps, per-run limits and a host-load
breaker, with an audit log and owner endpoints."""
import asyncio
import json
import os
import stat

import httpx
import pytest
from fastapi.testclient import TestClient

from app import exec_guard as g
from app import main, monitor, sandbox, tools

CODE = "test-admin-code-0123456789"
H = {"x-admin-code": CODE}
CK = {"X-Client-Key": "k" * 32}
CALM = {"cpus": 4, "load1": 0.5, "mem_avail_mb": 8000, "cpu_psi": 1.0}


def run(c):
    return asyncio.run(c)


class FakeBox:
    """Stands in for the sandbox: records each /exec payload, optional delay and reported elapsed_s."""

    def __init__(self, delay=0.0, elapsed=0.1, failure=None):
        self.delay, self.elapsed, self.failure = delay, elapsed, failure
        self.calls, self.live, self.peak = [], 0, 0

    def transport(self):
        async def handler(request: httpx.Request):
            req = json.loads(request.content)
            self.calls.append((request.url.path, req))
            self.live += 1
            self.peak = max(self.peak, self.live)
            try:
                await asyncio.sleep(self.delay)
            finally:
                self.live -= 1
            if self.failure:
                return httpx.Response(200, json={"ok": False, "failure": self.failure})
            if request.url.path == "/exec":
                return httpx.Response(200, json={"ok": True, "exit": 0, "timed_out": False, "stdout": "ok",
                                                 "stderr": "", "elapsed_s": self.elapsed, "files": []})
            return httpx.Response(200, json={"ok": True, "path": req.get("path"), "size": 1, "content": "x"})
        return httpx.MockTransport(handler)


@pytest.fixture
def guard(tmp_path, monkeypatch):
    monkeypatch.setenv("ALLOW_CODE_EXEC", "1")
    monkeypatch.setenv("EXEC_GUARD_DIR", str(tmp_path / "guard"))
    monkeypatch.setenv("AGOS_ADMIN_CODE", CODE)
    monkeypatch.setenv("SANDBOX_SECRET", "s")
    monkeypatch.setattr(g, "LOAD_READER", lambda: dict(CALM))
    from app import admin
    admin._FAILS.clear()
    g.reset_state()
    box = FakeBox()
    monkeypatch.setattr(tools, "SANDBOX_TRANSPORT", box.transport())
    g.IDENTITY.set(None)
    yield box
    g.IDENTITY.set(None)
    g.reset_state()


def token_ident(**limits):
    tok, rec = g.issue("visitor", 30, limits)
    return tok, g.Identity("tok_" + rec["id"], "token", rec["limits"], rec["label"])


# ------------------------------------------------------------------ default: nothing new is exposed
def test_off_by_default_changes_nothing(monkeypatch):
    monkeypatch.delenv("ALLOW_CODE_EXEC", raising=False)
    monkeypatch.setenv("AGOS_ADMIN_CODE", CODE)
    assert not g.active() and g.status() == {"enabled": False} and g.monitor_check() == (True, "disabled")
    c = TestClient(main.app)
    assert c.get("/api/admin/exec", headers=H).status_code == 404
    assert c.post("/api/admin/exec/tokens", json={"label": "x"}, headers=H).status_code == 404
    assert c.get("/api/admin/health", headers=H).json()["exec_guard"] == {"enabled": False}
    box = FakeBox()
    monkeypatch.setenv("SANDBOX_SECRET", "s")
    monkeypatch.setattr(tools, "SANDBOX_TRANSPORT", box.transport())
    g.IDENTITY.set(None)
    assert "exit=0" in run(tools.run_python("print(1)"))  # the previous path: no identity check, payload untouched
    assert box.calls[0][1] == {"workspace": "adhoc", "language": "python", "code": "print(1)", "timeout_s": 60}


def _client(monkeypatch, provider="free"):
    started = []
    monkeypatch.setattr(main, "resolve_config", lambda *a: type("C", (), {"provider": provider, "public": lambda s: {}})())

    class Orch:
        def __init__(self, run, llm, persist=None, prior=None):
            started.append((run.can_exec, g.IDENTITY.get()))

        async def execute(self):
            pass
    monkeypatch.setattr(main, "Orchestrator", Orch)
    monkeypatch.setattr(main, "LLM", lambda cfg: type("L", (), {"close": lambda s: asyncio.sleep(0)})())
    main.RUNS.clear()
    return TestClient(main.app), started


def test_run_creation_without_flag_keeps_old_rule(monkeypatch):
    monkeypatch.delenv("ALLOW_CODE_EXEC", raising=False)
    c, started = _client(monkeypatch, "free")
    assert c.post("/api/runs", json={"goal": "x"}, headers={**CK, "X-Exec-Token": "agx_" + "a" * 43}).status_code == 202
    c2, started2 = _client(monkeypatch, "platform")
    assert c2.post("/api/runs", json={"goal": "x"}, headers=CK).status_code == 202
    assert started == [(False, None)] and started2 == [(True, None)]


def test_flag_on_requires_identity(guard, monkeypatch):
    c, started = _client(monkeypatch, "free")
    assert c.post("/api/runs", json={"goal": "x"}, headers=CK).status_code == 202  # anonymous: runs, but no code tools
    tok, _ = g.issue("friend")
    assert c.post("/api/runs", json={"goal": "x"}, headers={**CK, "X-Exec-Token": tok}).status_code == 202
    assert c.post("/api/runs", json={"goal": "x"}, headers={**CK, "X-Admin-Code": CODE}).status_code == 202
    bad = c.post("/api/runs", json={"goal": "x"}, headers={**CK, "X-Exec-Token": "agx_" + "b" * 43})
    assert bad.status_code == 401
    assert [s[0] for s in started] == [False, True, True]
    assert started[0][1] is None and started[1][1].kind == "token" and started[2][1].id == "owner"
    assert c.post("/api/runs", json={"goal": "x"}, headers={**CK, "X-Admin-Code": "wrong"}).status_code == 401


def test_bad_tokens_are_rate_limited_per_address(guard):
    req = type("R", (), {"headers": {"cf-connecting-ip": "203.0.113.9"}, "client": None})()
    for _ in range(g.FAIL_MAX):
        with pytest.raises(Exception) as e:
            g.identify(req, "free", "agx_" + "c" * 43, None)
        assert e.value.status_code == 401
    tok, _ = g.issue("x")
    with pytest.raises(Exception) as e:
        g.identify(req, "free", tok, None)  # even a good token waits out the lockout from that address
    assert e.value.status_code == 429


# ------------------------------------------------------------------ tokens: hashed, file-only, revocable
def test_tokens_are_stored_hashed_in_a_private_file(guard, tmp_path):
    tok, rec = g.issue("friend", 7, {"runs_per_day": 5})
    raw = (tmp_path / "guard" / "exec_tokens.json").read_text()
    assert tok not in raw and tok[4:] not in raw and g._hash(tok) in raw
    assert stat.S_IMODE(os.stat(tmp_path / "guard" / "exec_tokens.json").st_mode) == 0o600
    assert g.lookup(tok)["id"] == rec["id"] and g.lookup(tok + "x") is None and g.lookup("nope") is None
    lst = g.token_listing()
    assert lst[0]["valid"] and "hash" not in json.dumps(lst) and g._hash(tok) not in json.dumps(lst)
    assert g.revoke(rec["id"]) and g.lookup(tok) is None and not g.revoke(rec["id"])
    tok2, rec2 = g.issue("old", 1)
    d = json.loads((tmp_path / "guard" / "exec_tokens.json").read_text())
    d["tokens"][g._hash(tok2)]["expires"] = 1
    (tmp_path / "guard" / "exec_tokens.json").write_text(json.dumps(d))
    assert g.lookup(tok2) is None  # expired


def test_tokens_never_touch_the_database(guard, monkeypatch):
    from app import store

    async def boom(*a, **k):
        raise AssertionError("database used")
    monkeypatch.setattr(store, "save", boom)
    monkeypatch.setattr(store, "load", boom)
    tok, _ = g.issue("x")
    assert g.lookup(tok)


# ------------------------------------------------------------------ per-run limits and denials
def test_identity_required_and_limits_passed_to_the_sandbox(guard):
    out = run(tools.run_python("print(1)"))
    assert "exec_guard:identity_required" in out and "رمز وصول" in out and guard.calls == []
    assert "identity_required" in run(tools.read_file("a.txt"))
    _, ident = token_ident()
    g.IDENTITY.set(ident)
    assert "exit=0" in run(tools.run_python("print(1)"))
    p = guard.calls[-1][1]
    assert (p["timeout_s"], p["mem_mb"], p["nproc"], p["disk_mb"], p["min_free_mb"]) == (30, 512, 32, 200, 2048)
    run(tools.call_tool("write_file", {"path": "a.txt", "content": "x"}, {"write_file"}))
    assert guard.calls[-1][0] == "/files/write" and guard.calls[-1][1]["disk_mb"] == 200
    g.IDENTITY.set(g.Identity("owner", "owner"))
    run(tools.run_shell("echo hi"))
    p = guard.calls[-1][1]
    assert (p["timeout_s"], p["mem_mb"], p["nproc"]) == (60, 1024, 64)


def test_timeout_is_cut_to_the_remaining_daily_seconds(guard):
    guard.elapsed = 25
    _, ident = token_ident(cpu_s_per_day=40)
    g.IDENTITY.set(ident)
    run(tools.run_python("x"))
    assert guard.calls[-1][1]["timeout_s"] == 30
    run(tools.run_python("x"))
    assert guard.calls[-1][1]["timeout_s"] == 15  # 40 - 25 left today
    assert "quota_cpu" in run(tools.run_python("x"))


def test_token_revoked_mid_run_stops_execution(guard):
    _, ident = token_ident()
    g.IDENTITY.set(ident)
    assert "exit=0" in run(tools.run_python("x"))
    g.revoke(ident.id[4:])
    assert "token_revoked" in run(tools.run_python("x"))
    assert "token_revoked" in run(tools.read_file("a"))


def test_in_process_fallback_is_owner_only(guard, monkeypatch):
    monkeypatch.setattr(tools, "SANDBOX_TRANSPORT", None)
    monkeypatch.delenv("SANDBOX_SECRET", raising=False)
    _, ident = token_ident()
    g.IDENTITY.set(ident)
    assert "sandbox_required" in run(tools.run_python("print(1)"))
    g.IDENTITY.set(g.Identity("owner", "owner"))
    assert "exit=0" in run(tools.run_python("print(7)"))
    assert g.usage()["ids"]["owner"]["runs"] == 1


# ------------------------------------------------------------------ breaker
def test_breaker_opens_on_load_and_closes_with_hysteresis(guard, monkeypatch):
    monkeypatch.setenv("EXEC_BREAKER_COOLDOWN_S", "0")
    load = dict(CALM)
    monkeypatch.setattr(g, "LOAD_READER", lambda: dict(load))
    g.IDENTITY.set(g.Identity("owner", "owner"))
    load["load1"] = 7.0  # 1.75 per cpu > 1.5
    assert "host_busy" in run(tools.run_python("x"))
    assert g.status()["breaker"]["open"] and g.monitor_check()[0] is False
    load["load1"] = 5.6  # 1.4 per cpu: under the limit but above 80 % of it -> stays open
    assert "host_busy" in run(tools.run_python("x"))
    load["load1"] = 1.0
    assert "exit=0" in run(tools.run_python("x"))
    assert not g.status()["breaker"]["open"] and g.status()["breaker"]["trips"] == 1
    for k, v in (("mem_avail_mb", 100), ("cpu_psi", 95.0)):
        g.reset_state()
        load.update(CALM)
        load[k] = v
        assert "host_busy" in run(tools.run_python("x")), k


def test_breaker_cooldown_holds(guard, monkeypatch):
    load = dict(CALM, load1=100)
    monkeypatch.setattr(g, "LOAD_READER", lambda: dict(load))
    g.IDENTITY.set(g.Identity("owner", "owner"))
    assert "host_busy" in run(tools.run_python("x"))
    load.update(CALM)
    assert "host_busy" in run(tools.run_python("x"))  # 60 s cooldown not over
    c = TestClient(main.app)
    assert c.post("/api/admin/exec/breaker/reset", headers=H).status_code == 200
    assert "exit=0" in run(tools.run_python("x"))


def test_sandbox_failures_trip_the_breaker(guard, monkeypatch):
    bad = FakeBox(failure="sandbox_unavailable")
    monkeypatch.setattr(tools, "SANDBOX_TRANSPORT", bad.transport())
    g.IDENTITY.set(g.Identity("owner", "owner"))
    for _ in range(3):
        assert "sandbox_unavailable" in run(tools.run_python("x"))
    assert "host_busy" in run(tools.run_python("x")) and "sandbox failing" in g.STATE["breaker"]["reason"]


# ------------------------------------------------------------------ usage, audit, monitor, admin API
def test_usage_persists_and_resets_daily(guard, monkeypatch):
    _, ident = token_ident(runs_per_day=2)
    g.IDENTITY.set(ident)
    run(tools.run_python("x"))
    g.reset_state()  # a restart keeps the day's usage (it is on disk)
    run(tools.run_python("x"))
    assert "quota_runs" in run(tools.run_python("x"))
    monkeypatch.setattr(g, "_today", lambda: "2099-01-01")
    assert "exit=0" in run(tools.run_python("x"))


def test_audit_has_decisions_but_no_code_or_token(guard, tmp_path):
    tok, ident = token_ident()
    g.IDENTITY.set(ident)
    run(tools.run_python("print('TOP-SECRET-CODE')"))
    g.IDENTITY.set(None)
    run(tools.run_python("x"))
    raw = (tmp_path / "guard" / "exec_audit.jsonl").read_text()
    assert "TOP-SECRET-CODE" not in raw and tok not in raw
    events = [e["event"] + ":" + str(e.get("reason", "")) for e in g.audit_tail()]
    assert events[:3] == ["deny:identity_required", "exec:", "token_issue:"]
    assert stat.S_IMODE(os.stat(tmp_path / "guard" / "exec_audit.jsonl").st_mode) == 0o600


def test_audit_rotates(guard, monkeypatch, tmp_path):
    monkeypatch.setattr(g, "AUDIT_MAX_BYTES", 500)
    for i in range(40):
        g.audit("x", "", i=i)
    assert (tmp_path / "guard" / "exec_audit.jsonl.1").exists()
    assert os.path.getsize(tmp_path / "guard" / "exec_audit.jsonl") < 1000


def test_monitor_reports_the_guard(guard, monkeypatch):
    for k in ("database", "browser", "sandbox", "vault", "backup"):
        monkeypatch.setitem(monitor.CHECKS, k, lambda: asyncio.sleep(0, (True, "x")))
    st = run(monitor.check_once())
    assert st["components"]["exec_guard"]["ok"] and "breaker=closed" in st["components"]["exec_guard"]["detail"]
    g.STATE["breaker"].update(open=True, reason="load 9/4 cpu", since=9e18)
    st = run(monitor.check_once())
    assert not st["components"]["exec_guard"]["ok"] and "load 9/4" in st["components"]["exec_guard"]["detail"]


def test_admin_endpoints(guard):
    c = TestClient(main.app)
    assert c.get("/api/admin/exec").status_code == 401
    r = c.post("/api/admin/exec/tokens", json={"label": "صديق", "days": 7, "runs_per_day": 10}, headers=H)
    assert r.status_code == 200
    tok, tid = r.json()["token"], r.json()["record"]["id"]
    assert tok.startswith("agx_") and g.lookup(tok)
    g.IDENTITY.set(g.Identity("tok_" + tid, "token", {"runs_per_day": 10}))
    run(tools.run_python("x"))
    s = c.get("/api/admin/exec", headers=H).json()
    assert s["tokens"][0]["id"] == tid and s["tokens"][0]["today"]["runs"] == 1 and tok not in json.dumps(s)
    assert s["tokens"][0]["limits"] == {"runs_per_day": 10}
    assert c.get("/api/admin/exec/audit", headers=H).json()["audit"][0]["event"] == "exec"
    assert c.delete(f"/api/admin/exec/tokens/{tid}", headers=H).status_code == 200
    assert c.delete(f"/api/admin/exec/tokens/{tid}", headers=H).status_code == 404
    assert c.delete("/api/admin/exec/tokens/../x", headers=H).status_code == 404
    h = c.get("/api/admin/health", headers=H).json()["exec_guard"]
    assert h["enabled"] and h["today"]["runs"] == 1 and "tokens" not in h and tid not in json.dumps(h)


def test_format_exec_shows_guard_message_and_disk_reset():
    assert "حصة اليوم" in sandbox.format_exec(g.Denied("quota_runs").as_result())
    assert "حصة القرص" in sandbox.format_exec({"exit": -9, "disk_exceeded": True, "elapsed_s": 1})
