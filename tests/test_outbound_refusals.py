"""F3 (#579): deterministic refusal of every gated outbound choke point outside its admitted builtin.

Each test arms a recorder on every network primitive (httpx sync/async send, IMAP, raw sockets) and calls a choke point
with no admission and with a wrong one (another builtin's name). The call must be refused and the recorder must stay
empty: nothing left the process. Positive paths (inside the right builtin) are covered by the per-module tests.
"""
from __future__ import annotations

import asyncio
import imaplib
import socket

import httpx
import pytest

from gateway_helper import admitted, run_as

from app import accounts, admin, browser_sessions, mail_otp, mcp_client, telegram, tools
from app.research import specialized

WRONG = "web_search"  # a real, admitted-elsewhere builtin: admission is per tool, not "any gateway"


@pytest.fixture
def sent(monkeypatch):
    calls: list[str] = []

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

    monkeypatch.setattr(httpx.AsyncClient, "send", asend)
    monkeypatch.setattr(httpx.Client, "send", send)
    monkeypatch.setattr(imaplib, "IMAP4_SSL", imap)
    monkeypatch.setattr(imaplib, "IMAP4", imap)
    monkeypatch.setattr(socket, "create_connection", sock)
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
