"""F3: the owner's own browser input and the owner's Telegram channel are side effects, and run only as registered
owner-action builtins: Registry (tier) -> tool_contract.run (schema, the tool's security POLICY, limit, usage line,
timeout) -> the builtin -> its receipt, verified by app/admin.py run_owner_effect -> an audit line.

Security: a typed value (password, OTP, the owner's keystrokes) never reaches a receipt, a log, an audit line, a usage
line, an event, an exception text or a stored row. Each test plants a canary and looks for it in every sink: every
file under the test's data directory (vault, operations journal and its receipts ledger, requests, tool usage log, tool
audit, browser-session store, Telegram state), the in-memory usage / audit logs, the run events, the HTTP answers and
the captured logs (all loggers, DEBUG)."""
import ast
import asyncio
import json
import logging
import pathlib
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app import accounts, admin, browser_sessions as bs, main, mail_otp, operations, telegram, tg_state, \
    tool_contract, tool_registry as reg, tools, vault
from app.main import app
from gateway_helper import admitted, run_as  # noqa: F401
from ops_env import H, REAL_NOTIFY, run, setup
from test_operational_mail_otp import Gmail

ROOT = pathlib.Path(__file__).resolve().parents[1]
CANARY = "CANARY-f3-Typed-Passw0rd-7Q"
CANARY_OTP = "73920518"
INPUT_TOOLS = ("owner_browser_input", "owner_browser_fill")
CHANNEL_TOOLS = ("telegram_owner_send", "telegram_owner_chat", "telegram_bot_admin")
EFFECT_TOOLS = INPUT_TOOLS + CHANNEL_TOOLS


def _clean(tmp, secret: str, caplog, *texts) -> None:
    """The canary is in no sink."""
    b = secret.encode()
    hits = [str(p) for p in pathlib.Path(tmp).rglob("*") if p.is_file() and b in p.read_bytes()]
    assert hits == [], hits
    mem = json.dumps([list(tool_contract._MEM), list(reg._AUDIT_MEM), reg.audit_log(1000),  # noqa: SLF001
                      tool_contract.usage(1000)], ensure_ascii=False, default=str)
    assert secret not in mem
    ev = json.dumps([getattr(r, "events", []) for r in main.RUNS.values()], ensure_ascii=False, default=str)
    assert secret not in ev
    assert secret not in caplog.text
    for t in texts:
        assert secret not in t
    assert bs._STAGED == {}  # noqa: SLF001  the staged events are gone whatever happened


def _usage(tool):
    return [r for r in tool_contract.usage(1000) if r.get("tool") == tool]


def _audit(event, tool=None):
    return [a for a in reg.audit_log(1000) if a["event"] == event and (tool is None or a["tool"] == tool)]


@pytest.fixture
def env(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    w, notes = setup(tmp_path, monkeypatch)
    tool_contract.reset_counts()
    return tmp_path, w, notes, caplog


def _login(c, url="https://shop.example/login"):
    r = c.post("/api/admin/browser-sessions/login", json={"start_url": url, "label": "x"}, headers=H)
    assert r.status_code == 200, r.text
    return r.json()["login_id"]


# ------------------------------------------------------------------ classification
@pytest.mark.parametrize("name", EFFECT_TOOLS)
def test_owner_effects_are_registered_classified_and_policed(name):
    s = reg.get(name)
    assert s is not None and s.source == "builtin" and not s.roles  # no agent role has it
    eff = reg.effective(s)
    assert eff.tier == "approval"  # the owner's authenticated act (or his linked channel) is the approval
    assert eff.side_effect == {"owner_browser_input": "write_external", "owner_browser_fill": "write_external",
                               "telegram_owner_send": "message", "telegram_owner_chat": "message",
                               "telegram_bot_admin": "write_external"}[name]
    assert name in reg.OWNER_ACTION_TOOLS and name in admin.OWNER_EFFECTS and name in reg.NATIVE_APPROVAL
    assert name in tool_contract.POLICIES and name in tool_contract.BUILTIN
    sch = tool_contract.input_schema(s)
    for k, p in sch["properties"].items():  # no field can carry a typed value or a message text
        if p.get("type") == "string" and k != "actor":
            assert "pattern" in p or "enum" in p, (name, k)
        assert p.get("type") != "array", (name, k)
    assert reg.RISK_OVERRIDE.get(name, reg.RISK.get(eff.side_effect)) == "high"


@pytest.mark.parametrize("name", EFFECT_TOOLS)
def test_owner_effects_refuse_every_path_but_the_gateway(env, name):
    _, w, _, _ = env
    fn = tools.TOOLS[name]["fn"]
    assert "not_admitted" in run(fn({}))  # the builtin without the registry's admission
    assert run(tools.call_builtin(name, {})).startswith(tool_contract.ERROR_MARK)
    eff = reg.effective(reg.get(name))
    assert run(reg.run_owner_action(eff, {})).startswith(tool_contract.ERROR_MARK)  # not from app/admin.py
    assert run(reg.call(name, {}, {name})).startswith(tool_contract.ERROR_MARK)  # never as an agent call
    assert w.events == 0 and _audit("refused_owner_action", name)


# ------------------------------------------------------------------ the owner's input into a live browser
def test_login_input_runs_through_the_gateway_and_leaves_no_value(env):
    tmp, w, _, caplog = env
    c = TestClient(app)
    lid = _login(c)
    ev = [{"t": "click", "x": 5, "y": 5}, {"t": "text", "text": CANARY}, {"t": "key", "key": "Enter"}]
    r = c.post(f"/api/admin/browser-sessions/login/{lid}/input", json={"events": ev}, headers=H)
    assert r.status_code == 200 and r.json() == {"done": 3, "failed": 0} and w.events == 3
    u = _usage("owner_browser_input")
    assert len(u) == 1 and u[0]["status"] == "ok" and u[0]["run_id"].startswith("owner_browser_input:")
    assert [a["detail"] for a in _audit("owner_browser_input", "owner_browser_input")] == ["ok"]
    _clean(tmp, CANARY, caplog, r.text)


def test_a_failing_worker_never_echoes_the_typed_value(env, monkeypatch):
    tmp, w, _, caplog = env
    c = TestClient(app)
    lid = _login(c)
    real = bs.WORKER_TRANSPORT

    def echo(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/login/input":  # a worker that puts what it got into its error
            got = json.loads(request.content)["events"]
            return httpx.Response(200, json={"ok": False, "failure": "could not type " + json.dumps(got)})
        return real.handle_request(request)
    monkeypatch.setattr(bs, "WORKER_TRANSPORT", httpx.MockTransport(echo))
    r = c.post(f"/api/admin/browser-sessions/login/{lid}/input", json={"events": [{"t": "text", "text": CANARY}]},
               headers=H)
    assert r.status_code == 400 and _usage("owner_browser_input")[0]["status"] == "error"
    _clean(tmp, CANARY, caplog, r.text)


def test_input_policy_refuses_at_the_contract_and_nothing_is_typed(env):
    tmp, w, _, caplog = env
    c = TestClient(app)
    ev = {"events": [{"t": "text", "text": CANARY}]}
    r = c.post("/api/admin/browser-sessions/login/lg_notalogin00/input", json=ev, headers=H)
    assert r.status_code == 404 and w.events == 0  # login_not_found, decided by the policy
    assert _audit("refused_policy", "owner_browser_input")[0]["detail"] == "login_not_found"
    # a hand-off's context takes input only through its own link (token) route
    h = run_as("browser_handoff", bs.request_handoff("https://shop.example/login", "login", run_id="run1"))
    hlid = operations.get(h["op"]["id"])["data"]["login_id"]
    r2 = c.post(f"/api/admin/browser-sessions/login/{hlid}/input", json=ev, headers=H)
    assert r2.status_code == 403 and w.events == 0
    assert _audit("refused_policy", "owner_browser_input")[0]["detail"] == "login_is_handoff"
    # the staged events must be this call's: another login's stage, or another count, is refused
    lid = _login(c)
    nonce = bs.stage_input(hlid, [{"t": "text", "text": CANARY}])
    try:
        res = run(admin.run_owner_effect("owner_browser_input", {"target": "login", "login_id": lid, "stage": nonce,
                                                                 "events": 1, "actor": "owner"}, "owner",
                                         task="owner_browser_input", chain=lid))
    finally:
        bs.discard_input(nonce)
    assert res["status"] == "refused" and res["code"] == "policy:stage_mismatch" and w.events == 0
    # the rule itself, as the contract calls it
    spec = reg.get("owner_browser_input")
    assert tool_contract.policy_check(spec, {"target": "login", "login_id": lid, "stage": "0" * 32, "events": 0,
                                             "actor": "owner"}) == "stage_missing"
    _clean(tmp, CANARY, caplog, r.text, r2.text, json.dumps(res, ensure_ascii=False))


def test_handoff_input_is_bound_to_its_own_live_handoff(env):
    tmp, w, _, caplog = env
    c = TestClient(app)
    h = run_as("browser_handoff", bs.request_handoff("https://shop.example/login", "login", run_id="run1"))
    hh = {**H, "x-handoff-token": h["token"]}
    r = c.post("/api/handoff/input", json={"events": [{"t": "text", "text": CANARY}]}, headers=hh)
    assert r.status_code == 200 and r.json() == {"done": 1, "failed": 0} and w.events == 1
    assert _usage("owner_browser_input")[0]["status"] == "ok"
    op_id, lid = h["op"]["id"], operations.get(h["op"]["id"])["data"]["login_id"]
    spec = reg.get("owner_browser_input")
    nonce = bs.stage_input(lid, [])
    try:
        args = {"target": "handoff", "login_id": lid, "op_id": op_id, "stage": nonce, "events": 0, "actor": "o"}
        assert tool_contract.policy_check(spec, args) == ""
        assert tool_contract.policy_check(spec, {**args, "op_id": "op_" + "0" * 16}) == "handoff_not_found"
        operations.update_data(op_id, {"expires": int(time.time()) - 1})
        assert tool_contract.policy_check(spec, args) == "handoff_expired"
    finally:
        bs.discard_input(nonce)
    _clean(tmp, CANARY, caplog, r.text)


def test_account_fill_types_the_vault_value_only_into_its_own_sites_login(env):
    tmp, w, _, caplog = env
    c = TestClient(app)
    out = accounts.add_secret("shop.example", "password", CANARY, identifier="owner@mail.example")
    aid, n = out["account"]["id"], out["secret"]["n"]
    accounts.create("shop.example", "owner@mail.example", login_url="https://shop.example/login")
    r = c.post(f"/api/accounts/{aid}/login", headers=H)
    assert r.status_code == 200, r.text
    lid = r.json()["login_id"]
    f = c.post(f"/api/accounts/{aid}/login/{lid}/fill", json={"what": str(n), "enter": True}, headers=H)
    assert f.status_code == 200 and f.json() == {"typed": True} and w.events == 2
    u = _usage("owner_browser_fill")
    assert len(u) == 1 and u[0]["status"] == "ok"
    # another site's login: refused by the policy before the secret is read
    other = _login(c, "https://other.example/login")
    before = next(s for s in accounts.get(aid)["secrets"] if s["n"] == n).get("last_used")
    g = c.post(f"/api/accounts/{aid}/login/{other}/fill", json={"what": str(n)}, headers=H)
    assert g.status_code == 403 and w.events == 2
    assert _audit("refused_policy", "owner_browser_fill")[0]["detail"] == "login_site_mismatch"
    assert next(s for s in accounts.get(aid)["secrets"] if s["n"] == n).get("last_used") == before
    _clean(tmp, CANARY, caplog, f.text, g.text)


@pytest.fixture
def otp_env(env, monkeypatch):
    g = Gmail()
    monkeypatch.setattr(admin, "GOOGLE_TRANSPORT", httpx.MockTransport(g))
    vault.put("GOOGLE_OAUTH_CLIENT_ID", "cid.apps.googleusercontent.com", "owner")
    vault.put("GOOGLE_OAUTH_CLIENT_SECRET", "client-secret-test", "owner")
    vault.put("GOOGLE_REFRESH_TOKEN", "1//refresh-test-token", "oauth")
    h = run_as("browser_handoff", bs.request_handoff("https://shop.example/login", "otp", run_id="run1"))
    return (*env, g, h)


def test_handoff_otp_fill_types_the_code_once_and_keeps_it_out_of_every_sink(otp_env):
    tmp, w, _, caplog, g, h = otp_env
    g.add("m-1", "no-reply@shop.example", f"Your verification code is {CANARY_OTP}")
    c = TestClient(app)
    hh = {**H, "x-handoff-token": h["token"]}
    r = c.post("/api/handoff/otp", json={"senders": ["shop.example"]}, headers=hh)
    assert r.status_code == 200 and r.json()["status"] == "received"
    ch = r.json()["challenge_id"]
    f = c.post("/api/handoff/fill-otp", json={"challenge_id": ch, "enter": True}, headers=hh)
    assert f.status_code == 200 and f.json() == {"typed": True} and w.events == 2
    again = c.post("/api/handoff/fill-otp", json={"challenge_id": ch}, headers=hh)
    assert again.status_code == 409 and w.events == 2  # single use
    assert [u["status"] for u in _usage("owner_browser_fill")] == ["error", "ok"]  # newest first
    op = operations.get(h["op"]["id"])
    assert [x["kind"] for x in op["receipts"]].count("handoff.otp_typed") == 1 and operations.verify(op["id"])[0]
    # a challenge of another hand-off is refused by the policy (nothing consumed, nothing typed)
    h2 = run_as("browser_handoff", bs.request_handoff("https://shop.example/login", "otp", run_id="run2"))
    f2 = c.post("/api/handoff/fill-otp", json={"challenge_id": ch}, headers={**H, "x-handoff-token": h2["token"]})
    assert f2.status_code == 400 and w.events == 2
    assert _audit("refused_policy", "owner_browser_fill")[0]["detail"] == "handoff_not_found"
    _clean(tmp, CANARY_OTP, caplog, r.text, f.text, again.text, f2.text)


def test_forbidding_the_input_tool_stops_every_input(env):
    _, w, _, _ = env
    c = TestClient(app)
    lid = _login(c)
    reg.set_override("owner_browser_input", "owner", tier="forbidden")
    r = c.post(f"/api/admin/browser-sessions/login/{lid}/input", json={"events": [{"t": "click", "x": 1, "y": 1}]},
               headers=H)
    assert r.status_code == 403 and w.events == 0
    assert _audit("owner_browser_input", "owner_browser_input")[0]["detail"] == "forbidden"


# ------------------------------------------------------------------ the owner's Telegram channel
TOKEN = "123456789:AAH" + "x" * 32


class Bot:
    def __init__(self):
        self.calls = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        ct = request.headers.get("content-type", "")
        self.calls.append((method, json.loads(request.content) if ct.startswith("application/json") else {}))
        if method == "getMe":
            return httpx.Response(200, json={"ok": True, "result": {"id": 1, "username": "agos_owner_bot"}})
        if method == "deleteMessage":
            return httpx.Response(200, json={"ok": True, "result": True})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 99}})

    def methods(self):
        return [m for m, _ in self.calls]


@pytest.fixture
def tg(env, monkeypatch):
    tmp, w, notes, caplog = env
    monkeypatch.setattr(telegram, "notify_event", REAL_NOTIFY)
    b = Bot()
    monkeypatch.setattr(telegram, "TRANSPORT", httpx.MockTransport(b))
    telegram._WAITERS.clear()  # noqa: SLF001
    telegram._WATCH.clear()  # noqa: SLF001
    seen = []
    real = telegram.call

    async def watched(method, payload=None, files=None):  # every Bot API call, with the admission it ran under
        seen.append((method, tool_contract.GATEWAY.get()))
        return await real(method, payload, files)
    monkeypatch.setattr(telegram, "call", watched)
    c = TestClient(app)
    assert c.put("/api/admin/telegram/token", json={"token": TOKEN}, headers=H).status_code == 200
    sec = vault.read("TELEGRAM_WEBHOOK_SECRET", "owner", "test")
    telegram._save_link({"chat_id": 555, "user_id": 555, "username": "owner", "owner": "owner-key", "at": 1})
    return tmp, b, seen, c, sec, caplog


def test_every_bot_api_call_runs_inside_its_registered_tool(tg):
    _, b, seen, c, sec, _ = tg
    assert run(telegram.notify_owner("hello owner", idem="f3:hello")) is True
    assert run(telegram.chat_action("deleteMessage", 555, message_id=7))["result"] is True
    st = c.get("/api/admin/telegram", headers=H)
    assert st.status_code == 200 and st.json()["bot"] == {"username": "agos_owner_bot"}
    want = {"sendMessage": "telegram_owner_send", "sendDocument": "telegram_owner_send",
            "deleteMessage": "telegram_owner_chat", "answerCallbackQuery": "telegram_owner_chat"}
    assert seen and all(g == want.get(m, "telegram_bot_admin") for m, g in seen), seen
    assert {"getMe", "setWebhook", "setMyCommands", "sendMessage", "deleteMessage", "getWebhookInfo"} <= set(b.methods())
    for t in CHANNEL_TOOLS:
        assert any(u["status"] == "ok" for u in _usage(t)), t
    sw = next(body for m, body in b.calls if m == "setWebhook")
    assert sw["secret_token"] == sec and sw["url"] == "https://agos.example/api/telegram/webhook"
    sends = [a for a in reg.audit_log(1000) if a["event"] == "telegram_owner_send"]
    assert sends and all(a["detail"] == "ok" for a in sends)


def test_recipient_policy_is_decided_by_the_contract(tg):
    _, b, seen, _, _, _ = tg
    spec = reg.get("telegram_owner_send")
    args = {"key": "out:f3:x", "chat_id": 4242, "retry": True}
    assert tool_contract.policy_check(spec, args) == "recipient_not_owner"
    assert tool_contract.policy_check(spec, {**args, "chat_id": 555}) == ""
    n = len(b.calls)
    # a row stored for a stranger (by any path) reaches the gateway: the contract's policy refuses it, it is cancelled
    run(tg_state.enqueue("f3:stranger", "owner-key", 4242, None, "sendMessage", {"text": "x"}))
    r = run(telegram._send_out(tg_state.okey("f3:stranger")))  # noqa: SLF001
    assert r == {"ok": False, "description": "recipient_not_owner"} and len(b.calls) == n
    assert _audit("refused_policy", "telegram_owner_send")[0]["detail"] == "recipient_not_owner"
    u = _usage("telegram_owner_send")[0]
    assert u["status"] == "refused" and u["error"] == "policy: recipient_not_owner"
    assert run(tg_state.out_chat(tg_state.okey("f3:stranger"))) is None  # cancelled, never retried
    # the chat actions and the bot admin tool have their own rules
    assert run(telegram.chat_action("deleteMessage", 4242, message_id=1)) == {"ok": False,
                                                                              "description": "recipient_not_owner"}
    assert tool_contract.policy_check(reg.get("telegram_owner_chat"),
                                      {"method": "answerCallbackQuery", "chat_id": 555}) == "callback_required"
    assert len(b.calls) == n


def test_a_broken_policy_is_still_stopped_at_the_last_check(tg, monkeypatch):
    _, b, _, _, _, _ = tg
    monkeypatch.setattr(telegram, "send_policy", lambda args: "")  # the contract's rule admits anything
    n = len(b.calls)
    run(tg_state.enqueue("f3:stranger2", "owner-key", 4243, None, "sendMessage", {"text": "x"}))
    run(telegram.flush_outbox())
    assert all(body.get("chat_id") != 4243 for _, body in b.calls[n:])  # defense in depth: _send_leased refuses


def test_a_failing_policy_refuses(tg, monkeypatch):
    _, b, _, _, _, _ = tg

    def boom(args):
        raise RuntimeError("x")
    monkeypatch.setattr(telegram, "send_policy", boom)
    n = len(b.calls)
    assert run(telegram.send(555, "owner", idem="f3:boom")).get("ok") is False and len(b.calls) == n
    assert _audit("refused_policy", "telegram_owner_send")[0]["detail"] == "policy_error:runtimeerror"


def test_bot_admin_policy(tg, monkeypatch):
    spec = reg.get("telegram_bot_admin")
    monkeypatch.setenv("AGOS_PUBLIC_URL", "http://agos.example")
    assert tool_contract.policy_check(spec, {"method": "setWebhook", "actor": "owner"}) == "no_tls"
    vault.delete("TELEGRAM_BOT_TOKEN", "owner")
    assert tool_contract.policy_check(spec, {"method": "getMe", "actor": "owner"}) == "not_configured"


def test_forbidding_the_send_tool_sends_nothing(tg):
    _, b, _, _, _, _ = tg
    reg.set_override("telegram_owner_send", "owner", tier="forbidden")
    n = len(b.calls)
    assert run(telegram.notify_owner("x", idem="f3:forbidden")) is False and len(b.calls) == n


# ------------------------------------------------------------------ static: no path around the tools
def _tree(rel):
    return ast.parse((ROOT / rel).read_text(encoding="utf-8"))


def _callers(tree, name, attr_of=None):
    """Names of the functions whose bodies call / reference `name` (a bare name, or `<attr_of>.name`)."""
    out = []

    def walk(node, fn):
        for ch in ast.iter_child_nodes(node):
            f = ch.name if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef)) else fn
            if isinstance(ch, ast.Name) and ch.id == name and attr_of is None and isinstance(ch.ctx, ast.Load):
                out.append(fn)
            if isinstance(ch, ast.Attribute) and ch.attr == name and (attr_of is None or (
                    isinstance(ch.value, ast.Name) and ch.value.id == attr_of)):
                out.append(fn)
            walk(ch, f)
    walk(tree, "<module>")
    return out


def test_no_code_reaches_telegram_around_the_tools():
    t = _tree("app/telegram.py")
    calls = [fn for fn in _callers(t, "call")]
    assert set(calls) == {"_send_parts", "_send_doc", "chat_effect", "bot_admin_effect"}, calls
    assert set(_callers(t, "_send_leased")) == {"send_effect"}
    assert set(_callers(t, "_send_parts")) == {"_send_leased"} and set(_callers(t, "_send_doc")) == {"_send_leased"}
    assert set(_callers(t, "lease_out", "tg_state")) == {"send_effect", "_send_out"}
    assert set(_callers(t, "run_owner_effect", "admin")) == {"_send_out", "chat_action", "bot_api"}
    for fn in ("send_effect", "chat_effect", "bot_admin_effect"):
        assert set(_callers(t, fn)) == set(), fn  # only the builtins (app/tools.py) call them
    tl = _tree("app/tools.py")
    assert _callers(tl, "send_effect", "telegram") == ["_telegram_owner_send"]
    assert _callers(tl, "chat_effect", "telegram") == ["_telegram_owner_chat"]
    assert _callers(tl, "bot_admin_effect", "telegram") == ["_telegram_bot_admin"]
    bad = []
    for p in sorted((ROOT / "app").rglob("*.py")):
        rel = p.relative_to(ROOT).as_posix()
        src = p.read_text(encoding="utf-8")
        if rel != "app/telegram.py":
            tree = ast.parse(src)
            for n in ("call", "_send_out", "_send_leased", "_send_parts", "_send_doc", "send_effect", "chat_effect",
                      "bot_admin_effect", "TRANSPORT"):
                if _callers(tree, n, "telegram") and not (rel == "app/tools.py" and n.endswith("_effect")):
                    bad.append(f"{rel}: telegram.{n}")
            for n in ("lease_out", "out_sent"):
                if _callers(tree, n, "tg_state"):
                    bad.append(f"{rel}: tg_state.{n}")
        # the Bot API host: only the transport, and the owner's api-key check of a saved Telegram token (getMe, a
        # read of the bot's own identity with the value the owner saved; classified in the F3 audit)
        if "api.telegram.org" in src and rel not in ("app/telegram.py", "app/accounts.py"):
            bad.append(f"{rel}: api.telegram.org")
    assert not bad, bad
    acc = (ROOT / "app" / "accounts.py").read_text(encoding="utf-8")
    assert acc.count("api.telegram.org") == 1 and "/getMe" in acc


def test_no_code_types_into_a_browser_around_the_tools():
    b = _tree("app/browser_sessions.py")
    assert set(_callers(b, "login_input")) == {"input_effect", "fill_effect"}
    assert set(_callers(b, "_STAGED")) == {"stage_input", "discard_input", "input_policy", "input_effect"}
    assert set(_callers(b, "run_owner_effect", "admin")) == {"owner_input", "owner_fill", "open_login"}
    assert set(_callers(b, "owner_input")) == {"api_login_input", "api_handoff_input"}
    assert set(_callers(b, "owner_fill")) == {"api_handoff_fill_otp", "api_handoff_fill_password"}
    assert _callers(_tree("app/accounts.py"), "owner_fill", "bs") == ["api_fill"]
    assert set(_callers(b, "input_effect")) == set() and set(_callers(b, "fill_effect")) == set()
    tl = _tree("app/tools.py")
    assert _callers(tl, "input_effect", "browser_sessions") == ["_owner_browser_input"]
    assert _callers(tl, "fill_effect", "browser_sessions") == ["_owner_browser_fill"]
    bad = []
    for p in sorted((ROOT / "app").rglob("*.py")):
        rel = p.relative_to(ROOT).as_posix()
        if rel == "app/browser_sessions.py":
            continue
        tree = ast.parse(p.read_text(encoding="utf-8"))
        for n in ("login_input", "input_effect", "fill_effect", "_STAGED", "stage_input"):
            for mod in ("bs", "browser_sessions"):
                if _callers(tree, n, mod) and not (rel == "app/tools.py" and n.endswith("_effect")):
                    bad.append(f"{rel}: {mod}.{n}")
        if '"/login/input"' in p.read_text(encoding="utf-8"):
            bad.append(f"{rel}: /login/input")
    assert not bad, bad
    src = (ROOT / "app" / "browser_sessions.py").read_text(encoding="utf-8")
    assert src.count('"/login/input"') == 1  # the worker endpoint, only in login_input
    adm = _tree("app/admin.py")
    assert set(_callers(adm, "run_owner_action", "tool_registry")) >= {"run_owner_effect"}
