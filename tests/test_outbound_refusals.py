"""F3 (#579): deterministic refusal of every gated outbound choke point outside its admitted builtin.

Each test arms a recorder on every network primitive (httpx sync/async send, IMAP, raw sockets) and calls a choke point
with no admission and with a wrong one (another builtin's name). The call must be refused and the recorder must stay
empty: nothing left the process. Positive paths (inside the right builtin) are covered by the per-module tests.
"""
from __future__ import annotations

import asyncio
import imaplib
import os
import pathlib
import sys
import threading
import smtplib
import socket
import subprocess

import httpx
import pytest

from gateway_helper import admitted, run_as

from app import accounts, admin, anchor, browser_sessions, egress, key_authority, llm, mail_otp, mcp_client, \
    providers, store, telegram, tools, whatsapp
from app.research import specialized

_ROOT = pathlib.Path(__file__).resolve().parents[1]
# review #579 H1-a: COVERS is bound by behaviour, not by name. Every test in this file runs under a profiler that
# records which AGOS functions were really entered (file + qualified name); test_covers_are_behavioural (last in
# this file) then requires each COVERS target to have been entered by the tests that claim to cover it.
ENTERED: dict[str, set[tuple[str, str]]] = {}


@pytest.fixture(autouse=True)
def _entered(request):
    seen: set[tuple[str, str]] = set()
    app_dir = str(_ROOT / "app")

    def prof(frame, event, arg):
        if event == "call":
            fn = frame.f_code.co_filename
            if fn.startswith(app_dir):
                seen.add((pathlib.Path(fn).relative_to(_ROOT).as_posix(), frame.f_code.co_qualname))
    old, old_t = sys.getprofile(), threading.getprofile()
    sys.setprofile(prof)
    threading.setprofile(prof)
    try:
        yield
    finally:
        sys.setprofile(old)
        threading.setprofile(old_t)
        ENTERED.setdefault(request.node.originalname, set()).update(seen)


WRONG = "web_search"  # a real, admitted-elsewhere builtin: admission is per tool, not "any gateway"


@pytest.fixture
def sent(monkeypatch):
    calls: list[str] = []

    # at the transport: below httpx's request event hooks (egress.infra_client), where bytes would leave
    async def asend(self, request, *a, **k):
        calls.append(f"httpx-async {request.method} {request.url.host}")
        raise AssertionError("network reached")

    def send(self, request, *a, **k):
        calls.append(f"httpx {request.method} {request.url.host}")
        raise AssertionError("network reached")

    def imap(*a, **k):
        calls.append("imap")
        raise AssertionError("network reached")

    def sock(*a, **k):
        calls.append("socket")
        raise AssertionError("network reached")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", asend)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
    monkeypatch.setattr(imaplib, "IMAP4_SSL", imap)
    monkeypatch.setattr(imaplib, "IMAP4", imap)
    monkeypatch.setattr(socket, "create_connection", sock)
    monkeypatch.setattr(socket.socket, "connect", lambda self, *a, **k: sock())
    monkeypatch.setattr(smtplib, "SMTP", sock)
    monkeypatch.setattr(smtplib, "SMTP_SSL", sock)

    def proc(*a, **k):
        calls.append("subprocess")
        raise AssertionError("process started")

    async def aproc(*a, **k):
        proc()

    async def aconn(*a, **k):
        sock()
    monkeypatch.setattr(subprocess, "run", proc)
    monkeypatch.setattr(subprocess, "Popen", proc)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", aproc)
    monkeypatch.setattr(asyncio, "open_connection", aconn)
    monkeypatch.setenv("IMAP_HOST", "imap.example.com")
    monkeypatch.setenv("BROWSER_WORKER_URL", "https://worker.example.com")
    monkeypatch.setenv("BROWSER_WORKER_SECRET", "x" * 32)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "1:fake")
    return calls


def _both(fn):
    """Run fn() with no admission, then under the wrong builtin."""
    fn()
    with admitted(WRONG):
        fn()


def _arun(coro_fn, exc):
    def go():
        with pytest.raises(exc):
            asyncio.run(coro_fn())
    return go


# Google: the one client factory

def test_google_client_refused_outside_its_builtins(sent):
    def go():
        with pytest.raises(admin.OutsideGateway) as e:
            admin._http()
        assert e.value.status_code == 403 and "gateway:not_admitted" in e.value.detail
    _both(go)
    assert sent == []


@pytest.mark.parametrize("call", [
    lambda: admin.access_token(),
    lambda: admin._inbox(5, ""),
    lambda: admin.gmail_find_sent("req_0123456789ab"),
])
def test_google_leaves_refused(sent, monkeypatch, call):
    monkeypatch.setattr(admin, "_get_refresh", lambda: "rt-fake", raising=False)
    _both(_arun(call, Exception))
    assert sent == []


@pytest.mark.parametrize("effect,spec", [
    (admin.google_account_effect, {"method": "revoke"}),
    (admin.google_account_effect, {"method": "exchange", "handle": "h"}),
    (admin.mailbox_effect, {"method": "inbox"}),
    (admin.mailbox_effect, {"method": "otp_find", "challenge_id": "op_0123456789abcdef"}),
])
def test_google_builtins_answer_not_admitted(sent, effect, spec):
    def go():
        assert "not_admitted" in asyncio.run(effect(spec))
    _both(go)
    assert sent == []


# Mail OTP (IMAP + Gmail)

def test_imap_refused_before_connecting(sent):
    def go():
        with pytest.raises(mail_otp.OtpError, match="not_admitted"):
            mail_otp._imap_connect()
    _both(go)
    assert sent == []


def test_otp_candidates_refused(sent):
    _both(_arun(lambda: mail_otp.find_candidates("op_0123456789abcdef"), Exception))
    assert sent == []


# Credential probe

def test_credential_probe_refused(sent):
    _both(_arun(lambda: accounts._probe("https://api.example.com/me", {"authorization": "Bearer x"}), PermissionError))
    assert sent == []


# Telegram Bot API

def test_telegram_call_refused_and_token_unread(sent, monkeypatch):
    read = []
    monkeypatch.setattr(telegram, "_token", lambda: read.append(1) or "1:fake")

    def go():
        r = asyncio.run(telegram.call("sendMessage", {"chat_id": 1, "text": "x"}))
        assert r == {"ok": False, "description": "gateway:not_admitted"}
    _both(go)
    assert sent == [] and read == []


# MCP

CFG_HTTP = {"name": "srv", "transport": "http", "url": "https://mcp.example.com/mcp"}
CFG_STDIO = {"name": "srv", "transport": "stdio", "command": ["x"]}


@pytest.mark.parametrize("leaf", ["_run_ops", "_http_ops", "_stdio_ops"])
@pytest.mark.parametrize("method", ["tools/list", "tools/call", "initialize"])
def test_mcp_ops_refused(sent, leaf, method):
    cfg = CFG_STDIO if leaf == "_stdio_ops" else CFG_HTTP
    ops = [{"method": method, "params": {}}]
    _both(_arun(lambda: getattr(mcp_client, leaf)(cfg, ops), mcp_client.McpError))
    assert sent == []


def test_mcp_list_not_admitted_under_a_tool_run_and_call_not_under_admin(sent):
    """tools/list only under mcp_server_admin; tools/call never under it."""
    with admitted(mcp_client.ADMIN_TOOL):
        assert mcp_client._admitted(CFG_HTTP, [{"method": "tools/list"}])
        assert not mcp_client._admitted(CFG_HTTP, [{"method": "tools/call"}])
        assert not mcp_client._admitted(CFG_HTTP, [{"method": "tools/list"}, {"method": "tools/call"}])
    assert not mcp_client._admitted(CFG_HTTP, [{"method": "tools/list"}])
    assert sent == []


def test_mcp_refresh_refused(sent):
    _both(_arun(lambda: mcp_client.refresh("srv", "owner"), mcp_client.McpError))
    assert sent == []


# Browser worker: opening a third-party page

def test_start_login_refused_worker_not_called(sent, monkeypatch):
    worker = []

    async def rec(*a, **k):
        worker.append(a)
        return {}
    async def public(url):
        return None
    monkeypatch.setattr(browser_sessions, "_worker", rec)
    monkeypatch.setattr(browser_sessions, "enabled", lambda: True)  # every other precondition met: only the gate refuses
    monkeypatch.setattr(browser_sessions, "_check_public", public)

    def go():
        with pytest.raises(browser_sessions.SessionError, match="not_admitted"):
            asyncio.run(browser_sessions.start_login("https://example.com/login", "x", None, 1, "owner"))
    _both(go)
    assert worker == [] and sent == []


# Agent-facing read egress

@pytest.mark.parametrize("leaf,args", [
    (tools._brave, ("q",)), (tools._ddg, ("q",)), (tools._ddg_html, ("q",)), (tools._gnews, ("q",)),
    (tools._tavily, ("q",)), (tools._wikipedia, ("q", "en")), (tools.fetch_raw_httpx, ("https://example.com/",)),
    (tools.fetch_raw, ("https://example.com/",)), (tools.world_bank, ("SP.POP.TOTL:SA",)),
    (specialized.arxiv, ("q",)), (specialized.crossref, ("q",)), (specialized.github_repos, ("q",)),
    (specialized.open_access, ("10.1000/x",)), (specialized.openalex, ("q",)), (specialized.searxng, ("q",)),
], ids=lambda v: getattr(v, "__name__", None))
def test_net_leaves_refused(sent, monkeypatch, leaf, args):
    monkeypatch.setenv("BRAVE_API_KEY", "k")
    monkeypatch.setenv("TAVILY_API_KEY", "k")
    monkeypatch.setenv("SEARXNG_URL", "https://searx.example.com")

    def go():
        with pytest.raises(tools.NotThroughGateway):
            asyncio.run(leaf(*args))
    fn = go
    fn()
    with admitted(admin.MAILBOX_TOOL):  # an owner builtin is not a read builtin either
        fn()
    assert sent == []


def test_net_leaf_admitted_reaches_the_recorder(sent):
    """Control: the recorder really sees traffic once the right builtin is admitted (the refusals are not vacuous)."""
    run_as("web_search", _swallow(tools._ddg("q")))
    assert sent, "admitted call did not reach the network primitive"


async def _swallow(coro):
    try:
        await coro
    except BaseException:  # noqa: BLE001
        pass


# WhatsApp send (approvals.require_gateway)

def test_whatsapp_execute_refused(sent, monkeypatch):
    read = []
    monkeypatch.setattr(whatsapp, "_secret", lambda n: read.append(n) or "x")
    req = {"payload": {"type": "text", "to": "966500000000", "text": "x", "cost": {"paid": False}}}
    _both(_arun(lambda: whatsapp.execute(req), Exception))
    assert sent == [] and read == []


# Browser session use (an owner session rendered outside its read builtins)

def test_browser_session_use_refused(sent, monkeypatch):
    rendered = []

    async def rec(*a, **k):
        rendered.append(a)
    monkeypatch.setattr(browser_sessions, "_render_with_session", rec)
    monkeypatch.setattr(browser_sessions, "_load", lambda: {"sessions": {}, "audit": []})
    monkeypatch.setattr(browser_sessions, "_save", lambda d: None)
    monkeypatch.setattr(browser_sessions, "_audit", lambda *a, **k: None)

    def go():
        r = asyncio.run(browser_sessions.use("sid", "https://example.com/"))
        assert not r.ok and r.failure == "session_not_through_gateway"
    go()
    with admitted(admin.MAILBOX_TOOL):
        go()
    assert rendered == [] and sent == []


# D6: model destinations (llm.model_destination before every request)

@pytest.mark.parametrize("base", [
    "http://openrouter.ai/api/v1",                 # plain http
    "https://attacker.example.com/v1",             # BYOK base_url to an unlisted host
    "https://user:pw@openrouter.ai/api/v1",        # credentials in the URL
    "https://text.pollinations.ai.attacker.example/openai",  # suffix trick
])
def test_model_destination_refused_before_sending(sent, monkeypatch, base):
    monkeypatch.delenv("MODEL_EGRESS_HOSTS", raising=False)
    cfg = llm.LLMConfig(provider="byok", base_url=base, model="m", api_key="k")

    async def go():
        c = llm.LLM(cfg)
        try:
            await c.chat([{"role": "user", "content": "x"}])
        finally:
            await c.close() if hasattr(c, "close") else None
    with pytest.raises(llm.LLMError, match="model_egress"):
        asyncio.run(go())
    assert sent == []


def test_model_destination_free_base_override_refused(sent, monkeypatch):
    """FREE_LLM_BASE is read from the environment; an unlisted override is refused like any other base."""
    monkeypatch.delenv("MODEL_EGRESS_HOSTS", raising=False)
    with pytest.raises(llm.LLMError, match="host_not_allowed"):
        llm.model_destination("https://free-llm.attacker.example/openai/chat/completions")
    assert llm.model_destination("https://text.pollinations.ai/openai") == "https://text.pollinations.ai/openai"
    monkeypatch.setenv("MODEL_EGRESS_HOSTS", "llm.owner.example")
    assert llm.model_destination("https://llm.owner.example/v1/chat/completions")
    assert sent == []


def test_provider_model_list_refused_when_unlisted(sent, monkeypatch):
    monkeypatch.setattr(providers, "MODELS_URL", "https://attacker.example.com/models")
    monkeypatch.setattr(providers, "_MODELS", {"at": 0.0, "free": []})
    asyncio.run(providers.free_openrouter_models())
    assert sent == []


# D6: AGOS's own substrate (egress.infra_client / egress.check_infra)

@pytest.mark.parametrize("url,why", [
    ("https://attacker.example.com/rest/v1/runs", "host_not_allowed"),
    ("http://db.example.com/rest/v1/runs", "https_required"),
    ("https://u:p@db.example.com/rest/v1/runs", "bad_url"),
])
def test_infra_client_refused_before_sending(sent, monkeypatch, url, why):
    monkeypatch.setattr(store, "URL", "https://db.example.com")
    monkeypatch.delenv("INFRA_EGRESS_HOSTS", raising=False)

    async def go():
        async with egress.infra_client(timeout=5) as c:
            await c.get(url)
    with pytest.raises(egress.EgressRefused, match=why):
        asyncio.run(go())
    assert sent == []


def test_infra_client_allows_only_configured_hosts(sent, monkeypatch):
    monkeypatch.setattr(store, "URL", "https://db.example.com")
    monkeypatch.setenv("AGOS_KMS_ADDR", "https://vault.example.com")
    monkeypatch.setenv("INFRA_EGRESS_HOSTS", "pg.owner.example")
    for u in ("https://db.example.com/x", "https://vault.example.com/v1/x", "https://pg.owner.example/x",
              "http://127.0.0.1:3000/x"):
        monkeypatch.setenv("INFRA_EGRESS_HOSTS", "pg.owner.example,127.0.0.1")
        assert egress.check_infra(u) == u
    assert sent == []


def test_infra_plain_http_only_inside_the_host(sent, monkeypatch):
    """A Compose deployment reaches PostgREST as http://gateway:8000 on its private network: allowed. Plain http to
    an FQDN (public DNS) or a public IP stays refused, and an unconfigured private host is still not allowed."""
    monkeypatch.setattr(store, "URL", "http://gateway:8000")
    monkeypatch.setenv("INFRA_EGRESS_HOSTS", "10.0.0.5,8.8.8.8,db.example.com")
    for u in ("http://gateway:8000/rest/v1/runs", "http://10.0.0.5:3000/x"):
        assert egress.check_infra(u) == u
    for u, why in (("http://db.example.com/x", "https_required"), ("http://8.8.8.8/x", "https_required"),
                   ("http://rest:3000/x", "host_not_allowed"), ("http://172.18.0.9/x", "host_not_allowed")):
        with pytest.raises(egress.EgressRefused, match=why):
            egress.check_infra(u)
    assert sent == []


def test_vault_anchor_and_transit_check_the_destination(sent, monkeypatch, tmp_path):
    tok = tmp_path / "t"
    tok.write_text("x")
    monkeypatch.setenv("AGOS_KMS_ADDR", "https://vault.example.com")
    monkeypatch.setenv("AGOS_ANCHOR_TOKEN_FILE", str(tok))
    monkeypatch.setenv("AGOS_KMS_TOKEN_FILE", str(tok))
    monkeypatch.delenv("INFRA_EGRESS_HOSTS", raising=False)
    kv = anchor.VaultKV()
    kv.addr = "https://attacker.example.com"  # changed after configuration: still refused before sending
    with pytest.raises(anchor.AnchorError):
        kv._send("GET", "s")
    tr = key_authority._Transit("AGOS_KMS_KEY", "k", "AGOS_KMS_TOKEN_FILE")
    tr.addr = "https://attacker.example.com"
    with pytest.raises(key_authority.KeyAuthorityError):
        tr.post("encrypt", {})
    assert sent == []


# gated choke point -> refusal tests (tests/test_outbound_inventory.py checks this covers every one)
COVERS = {
    "app/admin.py::_http": ["test_google_client_refused_outside_its_builtins"],
    "app/admin.py::access_token": ["test_google_leaves_refused"],  # ledger D-0006: checked before its cache
    "app/admin.py::google_account_effect": ["test_google_builtins_answer_not_admitted"],
    "app/mail_otp.py::_imap_connect": ["test_imap_refused_before_connecting"],
    "app/accounts.py::_probe": ["test_credential_probe_refused"],
    "app/telegram.py::call": ["test_telegram_call_refused_and_token_unread"],
    "app/whatsapp.py::execute": ["test_whatsapp_execute_refused"],
    **{f"app/tools.py::{n}": ["test_net_leaves_refused"] for n in
       ("_brave", "_ddg", "_ddg_html", "_gnews", "_tavily", "_wikipedia", "fetch_raw_httpx", "world_bank")},
    **{f"app/research/specialized.py::{n}": ["test_net_leaves_refused"] for n in
       ("arxiv", "crossref", "github_repos", "open_access", "openalex", "searxng")},
}


def test_covers_are_behavioural(request):
    """H1-a: each gated choke point in COVERS was really ENTERED (profiler, not source text) by every test that
    claims to cover it; those tests assert the refusal and an empty recorder themselves. Must stay last in the file."""
    missing_runs = sorted({t for ts in COVERS.values() for t in ts if t not in ENTERED})
    if missing_runs:
        # Ledger D-0006: under pytest-xdist the covering tests can run in another worker, whose ENTERED this
        # process never sees. Then run this file's covering tests and this check together in one fresh, serial
        # pytest process (same profiler, same assertions), and require it to pass: never a skip.
        if os.environ.get("AGOS_COVERS_CHILD") != "1" and not (request.config.option.keyword
                                                               or request.config.option.markexpr):
            names = sorted({t for ts in COVERS.values() for t in ts}) + ["test_covers_are_behavioural",
                                                                       "test_profiler_detects_a_test_that_never_calls_its_target"]
            r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:randomly", "-p", "no:xdist",
                                "-p", "no:cacheprovider", str(request.node.fspath), "-k", " or ".join(names)],
                               env={**os.environ, "AGOS_COVERS_CHILD": "1"}, capture_output=True, text=True,
                               timeout=600, cwd=str(request.config.rootpath))
            assert r.returncode == 0, f"serial coverage run failed:\n{r.stdout[-3000:]}{r.stderr[-2000:]}"
            assert " passed" in r.stdout and "skipped" not in r.stdout.splitlines()[-1], r.stdout[-1500:]
            return
    if missing_runs:
        if (request.config.option.keyword or request.config.option.markexpr) and \
                os.environ.get("AGOS_COVERS_CHILD") != "1":
            pytest.skip(f"partial run (-k/-m): covering tests not run: {missing_runs}")
        pytest.fail(f"covering tests did not run in this session: {missing_runs}")
    bad = []
    for target, tests in COVERS.items():
        rel, q = target.split("::", 1)
        for t in tests:
            if (rel, q) not in ENTERED[t]:
                bad.append(f"{t} never entered {target}")
    assert not bad, bad


def test_profiler_detects_a_test_that_never_calls_its_target():
    """Control for H1-a: a test that only NAMES a site (the old text binding accepted it) is not counted."""
    seen = ENTERED.get("test_covers_are_behavioural", set())
    assert ("app/telegram.py", "call") not in seen
