"""Browser smoke test of the committed v4 UI (web/v4) against the real FastAPI app in a real Chromium.

What is real here: the built UI bundle, the browser (cookies, localStorage, fetch streaming), the HTTP server
(uvicorn), every API route, auth, the run orchestrator, the approval center, the tool registry, the exports.
What is NOT real (mock, by design): the model (tests.test_core.FakeLLM, scripted), Telegram (httpx.MockTransport;
the sign-in code is read from the captured message), memory backend (in-process store, no Postgres), lifespan
background jobs (off). Nothing leaves the machine. This proves UI <-> API wiring, not model quality.

Runs when Playwright + Chromium are installed (CI job `ui`, AGOS_REQUIRE_BROWSER=1 makes a missing browser fail).
"""
import asyncio
import json
import os
import re
import socket
import threading
import time

import httpx
import pytest

if os.environ.get("AGOS_REQUIRE_BROWSER") != "1":  # required in CI: a missing Playwright fails there, never skips
    pytest.importorskip("playwright.sync_api", reason="playwright not installed (CI job `ui` installs it)")
from playwright.sync_api import expect, sync_playwright  # noqa: E402

pytestmark = pytest.mark.browser
OWNER = "555000111"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture()
def server(tmp_path, monkeypatch):
    import uvicorn

    from app import auth, main, memory, telegram, vault
    from tests.test_core import FakeLLM, T, plan_of

    monkeypatch.setenv("AGOS_VAULT_PATH", str(tmp_path / "vault" / "v.json"))
    (tmp_path / "vault").mkdir()
    monkeypatch.setenv("AGOS_BYOK_KEK", "k" * 40)
    monkeypatch.setenv("AGOS_ADMIN_CODE", "admin-code-123456789")
    sent = []

    def tg(req: httpx.Request):
        body = json.loads(req.content or b"{}")
        if req.url.path.endswith("/sendMessage"):
            sent.append(body)
            return httpx.Response(200, json={"ok": True, "result": {"message_id": len(sent)}})
        return httpx.Response(200, json={"ok": True, "result": {"id": 1, "username": "agos_a_bot"}})
    monkeypatch.setattr(telegram, "TRANSPORT", httpx.MockTransport(tg))
    vault.put("TELEGRAM_BOT_TOKEN", "123456:" + "A" * 35, "t")
    vault.put("OWNER_TELEGRAM_ID", OWNER, "t")
    vault.put("TELEGRAM_BOT_USERNAME", "agos_a_bot", "t")
    auth._CODE.clear(); auth._REQS.clear(); auth._FAILS.clear(); auth._IP_SENT.clear(); auth._LAST.clear(); auth._CACHE.update(at=0.0, sessions=None)

    gate = threading.Event()  # agents wait on this, so the browser sees a run that is really in progress

    def agent(messages):
        return json.dumps({"action": "final", "output": "## النتيجة\n\nسعر الكوب المقترح 12 ريالًا.", "confidence": 0.9})

    class LLM(FakeLLM):
        def __init__(self, cfg=None):
            super().__init__(plan_of(T("t1", role="writer"), T("t2", deps=["t1"], role="writer")), agent=agent)

        async def chat(self, messages, temperature=0.3, max_tokens=2000):
            if messages[0]["content"].startswith("أنت المنسق. اجمع"):
                return "## الخلاصة\n\nسعر الكوب المقترح 12 ريالًا."
            if not messages[0]["content"].startswith(("أنت المنسق", "أنت مدقق")):
                await asyncio.to_thread(gate.wait, 20)  # off the server's event loop: the UI stays live meanwhile
            return await super().chat(messages, temperature, max_tokens)

        async def close(self):
            pass

    monkeypatch.setattr(main, "LLM", LLM)
    monkeypatch.setattr(main, "resolve_config", lambda *a: type("C", (), {"provider": "free", "public": lambda s: {"provider": "fake"}})())
    main.RUNS.clear()

    port = _free_port()
    cfg = uvicorn.Config(main.app, host="127.0.0.1", port=port, lifespan="off", log_level="warning")
    srv = uvicorn.Server(cfg)
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)
    assert srv.started
    yield {"url": f"http://localhost:{port}", "sent": sent, "gate": gate, "memory": memory, "main": main}
    gate.set()
    srv.should_exit = True
    th.join(10)
    main.RUNS.clear()


@pytest.fixture()
def page(server):
    with sync_playwright() as p:
        b = p.chromium.launch()
        ctx = b.new_context(locale="ar")
        pg = ctx.new_page()
        errors = []
        pg.on("pageerror", lambda e: errors.append(str(e)))
        pg.set_default_timeout(15000)
        yield pg
        assert not errors, errors  # no uncaught exception in the UI during the whole scenario
        ctx.close()
        b.close()


def _sync(coro):
    """run a coroutine to completion off Playwright's own event loop (the sync API keeps one running here)"""
    out = {}
    th = threading.Thread(target=lambda: out.update(v=asyncio.run(coro)))
    th.start(); th.join(30)
    return out["v"]


def _code(sent, n=None):
    # report 7 re-audit, N-4: the code is sent after the response, so it may arrive a moment after the page moves on
    import time as _t
    want = n if n is not None else 1
    for _ in range(100):
        if len(sent) >= want:
            break
        _t.sleep(0.05)
    return "".join(c for c in sent[-1]["text"].split("\n")[0] if c.isdigit())


def _login(page, server):
    page.goto(server["url"] + "/")
    page.get_by_test_id("input-tid").fill(OWNER)
    n0 = len(server["sent"])
    page.get_by_test_id("btn-request").click()
    expect(page.get_by_test_id("login-code")).to_be_visible()
    code = _code(server["sent"], n0 + 1)
    assert len(code) == 8  # audit 2026-12-27 M-4: 8-digit codes
    page.get_by_test_id("login-code").locator("input").first.fill(code)
    expect(page.get_by_test_id("input-goal")).to_be_visible()


def test_login_wrong_code_then_right_code_and_refresh_keeps_session(page, server):
    page.goto(server["url"] + "/")
    page.get_by_test_id("input-tid").fill("12345")  # not the owner: the same screen as a sent code (no oracle), nothing sent
    page.get_by_test_id("btn-request").click()
    expect(page.get_by_test_id("login-code")).to_be_visible()
    assert server["sent"] == []
    page.get_by_test_id("btn-change-id").click()
    page.get_by_test_id("input-tid").fill(OWNER)
    n0 = len(server["sent"])
    page.get_by_test_id("btn-request").click()
    expect(page.get_by_test_id("login-code")).to_be_visible()
    good = _code(server["sent"], n0 + 1)
    page.get_by_test_id("login-code").locator("input").first.fill("00000000" if good != "00000000" else "11111111")
    expect(page.get_by_test_id("login-error")).to_be_visible()
    page.get_by_test_id("login-code").locator("input").first.fill(good)
    expect(page.get_by_test_id("input-goal")).to_be_visible()
    page.reload()  # HttpOnly session cookie survives a refresh
    expect(page.get_by_test_id("input-goal")).to_be_visible()
    page.get_by_test_id("btn-logout").click()
    expect(page.get_by_test_id("input-tid")).to_be_visible()
    page.reload()
    expect(page.get_by_test_id("input-tid")).to_be_visible()


def test_run_with_plan_approval_progress_reconnect_refresh_and_exports(page, server):
    _login(page, server)
    page.goto(server["url"] + "/#/settings")
    page.get_by_test_id("plan-toggle").click()
    page.get_by_test_id("btn-save").click()
    page.goto(server["url"] + "/#/")
    page.get_by_test_id("mode-task").click()  # the agent team explicitly (auto mode would route it by itself)
    page.get_by_test_id("input-goal").fill("دراسة تسعير كوب قهوة مختصة في جدة")
    page.get_by_test_id("btn-start").click()
    page.wait_for_url(re.compile(r"#/run/[0-9a-f]+"))
    rid = page.url.rsplit("/", 1)[-1]
    run = server["main"].RUNS[rid]
    assert run.approve_plan is True  # the UI setting reached the API contract
    expect(page.get_by_test_id("btn-approve")).to_be_visible()  # nobody works before the owner approves
    assert run.awaiting == "plan"
    page.get_by_test_id("btn-approve").click()
    expect(page.get_by_test_id("btn-approve")).to_have_count(0)
    expect(page.get_by_test_id("btn-cancel")).to_be_visible()  # in progress
    # reconnect: the event stream is cut (server-side abort), then a browser refresh mid-run; both must recover
    page.route(re.compile(r".*/api/runs/.*/events"), lambda r: r.abort())
    page.reload()
    expect(page.get_by_test_id("run-goal")).to_contain_text("قهوة")
    page.unroute(re.compile(r".*/api/runs/.*/events"))
    page.reload()
    expect(page.get_by_test_id("btn-cancel")).to_be_visible()
    server["gate"].set()  # agents finish
    expect(page.get_by_test_id("downloads")).to_be_visible(timeout=30000)
    assert run.status == "done"
    expect(page.get_by_test_id("tab-result")).to_be_visible()
    page.get_by_test_id("tab-log").click()
    expect(page.get_by_test_id("log")).to_contain_text("t2")  # per-task progress events reached the browser
    page.get_by_test_id("tab-result").click()  # the downloads live on the result tab
    with page.expect_download() as dl:
        page.get_by_test_id("dl-md").click()
    d = dl.value
    body = open(d.path(), encoding="utf-8").read()
    assert "12" in body and d.suggested_filename.endswith(".md")
    expect(page.get_by_test_id("dl-proof")).to_contain_text("SHA-256")
    page.reload()  # a finished run is still there after a refresh
    expect(page.get_by_test_id("downloads")).to_be_visible()


def test_error_states_server_down_and_failed_requests(page, server):
    _login(page, server)
    page.get_by_test_id("mode-task").click()  # a short text: auto mode would send it to the tools world
    page.route(re.compile(r".*/api/runs$"), lambda r: r.fulfill(status=500, json={"detail": "تعطل اختباري"})
               if r.request.method == "POST" else r.continue_())
    page.get_by_test_id("input-goal").fill("مهمة ستفشل")
    page.get_by_test_id("btn-start").click()
    expect(page.get_by_text("تعطل اختباري").first).to_be_visible()  # the server's message is shown, not swallowed
    assert "#/run/" not in page.url  # no phantom run page
    expect(page.get_by_test_id("input-goal")).to_have_value("مهمة ستفشل")  # the owner's text is not lost
    page.unroute(re.compile(r".*/api/runs$"))
    page.route(re.compile(r".*/api/runs$"), lambda r: r.abort() if r.request.method == "POST" else r.continue_())
    page.get_by_test_id("btn-start").click()
    expect(page.get_by_text("تعذر الاتصال بالخادم").first).to_be_visible()  # network down is a clear message
    page.unroute(re.compile(r".*/api/runs$"))
    page.goto(server["url"] + "/#/run/ffffffffffff")  # a run that does not exist
    expect(page.get_by_text("تعذر فتح هذه المهمة")).to_be_visible()  # an explicit error state, not a blank page
    expect(page.get_by_text("غير موجود").first).to_be_visible()
    # the session cookie is gone (expired): the next API call answers 401 auth=required and the UI returns to sign-in
    page.context.clear_cookies()
    page.goto(server["url"] + "/#/memory")
    expect(page.get_by_test_id("input-tid")).to_be_visible()


def test_memory_page_lists_edits_and_deletes(page, server):
    _login(page, server)
    space = json.loads(page.evaluate("localStorage.getItem('ah_settings')"))["memSpace"]
    mem = server["memory"]
    _sync(mem.STORE.add(space, [
        {"id": "m1", "kind": "profile", "content": "المالك صاحب عمل في جدة", "run_id": "r", "nature": "user_stated",
         "subject": None, "evidence": None, "source_goal": None, "importance": 4, "created_at": time.time()},
        {"id": "m2", "kind": "finding", "content": "سعر الكوب في جدة بين 15 و30 ريالًا", "run_id": "r",
         "nature": "user_stated", "subject": None, "evidence": None, "source_goal": None, "importance": 3,
         "created_at": time.time()}]))
    page.goto(server["url"] + "/#/memory")
    expect(page.get_by_test_id("mem-list")).to_contain_text("صاحب عمل في جدة")
    expect(page.get_by_test_id("mem-list")).to_contain_text("سعر الكوب")
    page.get_by_test_id("mem-del").first.click()
    page.wait_for_function("document.querySelectorAll('[data-testid=mem-del]').length === 1")
    left = _sync(mem.STORE.list(space))
    assert len([i for i in left if i.get("status", "active") == "active"]) == 1  # deleted on the server, not only hidden


def test_owner_approves_a_tool_request_and_sees_tools(page, server):
    from app import approvals, tool_registry
    _login(page, server)
    sha = tool_registry.spec_sha(tool_registry.get("calculate"))  # as file_request records it (#573)
    # the page lists the newest request first: the one approved below is created last
    approvals.create("tool.call", "طلب سيُرفض", {"tool": "calculate", "args": {"expression": "1+1"},
                                                 "source": "browser-smoke", "side_effect": "none", "spec_sha": sha})
    r = approvals.create("tool.call", "حساب تجريبي", {"tool": "calculate", "args": {"expression": "6*7"},
                                                       "source": "browser-smoke", "side_effect": "none", "spec_sha": sha})
    page.goto(server["url"] + "/#/owner/requests")
    expect(page.get_by_test_id("req-approve")).to_have_count(2)
    page.get_by_test_id("req-approve").first.click()
    page.wait_for_function("document.querySelectorAll('[data-testid=req-approve]').length === 1")
    done = [x for x in approvals.listing() if x["status"] == "done"]
    assert len(done) == 1 and "42" in json.dumps(done[0].get("result"), ensure_ascii=False)  # executed once, via the registry
    page.get_by_test_id("req-reject").first.click()
    expect(page.get_by_test_id("req-approve")).to_have_count(0)
    assert {x["status"] for x in approvals.listing()} == {"done", "rejected"}
    assert done[0]["id"] == r["id"]
    page.goto(server["url"] + "/#/owner/tools")
    for name in ("web_search", "fetch_url", "run_shell", "approved_mail_send"):
        expect(page.get_by_text(name, exact=True).first).to_be_visible()


def test_quick_search_mode_streams_an_answer_on_the_search_page(page, server):
    _login(page, server)
    sse = "".join("data: " + json.dumps(e, ensure_ascii=False) + "\n\n" for e in [
        {"type": "plan", "queries": ["أدوات الزحف"], "code": ""},
        {"type": "results", "results": [{"n": 1, "url": "https://example.com/a", "title": "Example A", "host": "example.com"}]},
        {"type": "answer", "id": "abcdefabcdef", "markdown": "**الخلاصة:** جواب تجريبي [1](https://example.com/a)",
         "sources": [{"n": 1, "url": "https://example.com/a", "title": "Example A", "host": "example.com"}], "took_s": 0.2},
        {"type": "done"}])
    page.route(re.compile(r".*/api/search$"), lambda r: r.fulfill(status=200, body=sse, headers={"content-type": "text/event-stream"})
               if r.request.method == "POST" else r.continue_())
    page.get_by_test_id("mode-search").click()
    expect(page.get_by_test_id("btn-start")).to_have_count(0)
    page.get_by_test_id("input-goal").fill("أفضل أدوات الزحف مفتوحة المصدر")
    page.get_by_test_id("btn-quick-search").click()
    page.wait_for_url(re.compile(r"#/search"))
    expect(page.get_by_text("جواب تجريبي").first).to_be_visible()
    page.goto(server["url"] + "/#/")
    page.get_by_test_id("mode-task").click()  # the agent-team mode is one click back
    expect(page.get_by_test_id("btn-start")).to_be_visible()


def test_two_worlds_auto_routing_and_direct_tools(page, server):
    """Smart routing in the browser: auto mode previews the route; a calculation goes to the Tools world and runs
    there with no model; the world switch moves between agos AI and the Tools in one click."""
    _login(page, server)
    page.goto(server["url"] + "/#/")
    page.get_by_test_id("mode-auto").click()
    page.get_by_test_id("input-goal").fill("125 * 4 + 10")
    expect(page.get_by_test_id("route-preview")).to_have_attribute("data-route", "tools")
    page.get_by_test_id("btn-start").click()
    page.wait_for_url(re.compile(r"#/tools"))
    expect(page.get_by_test_id("tool-output")).to_contain_text("510")  # the calculator ran, through /api/tools
    expect(page.get_by_test_id("world-tools")).to_have_attribute("aria-selected", "true")
    page.get_by_test_id("tool-fetch_url").click()
    expect(page.get_by_test_id("arg-url")).to_be_visible()
    page.get_by_test_id("input-tool-filter").fill("vat")
    page.get_by_test_id("tool-vat_calculator").click()
    expect(page.get_by_test_id("arg-amount")).to_have_value("100")  # the form starts from the tool's own example
    page.get_by_test_id("btn-run-tool").click()
    expect(page.get_by_test_id("tool-output")).to_contain_text("115")
    page.get_by_test_id("world-ai").click()
    expect(page.get_by_test_id("input-goal")).to_be_visible()
    page.get_by_test_id("input-goal").fill("صمم لي خطة تسويق كاملة لمتجر قهوة في جدة")
    expect(page.get_by_test_id("route-preview")).to_have_attribute("data-route", "ai")


def test_discovered_tool_in_owner_page_and_tools_world_and_classifier_badge(page, server, tmp_path, monkeypatch):
    """Directive 2: a tool dropped into the tools directory is discovered from the owner page, appears in the Tools
    world with its source, runs there (isolated), and a low-confidence route shows the classifier badge."""
    import subprocess
    import sys

    from app import bootstrap, tool_loader, toolsmith
    from tests.test_tools_infra import LOCAL_TOOL

    async def isolated(program, op_id):  # stands in for the sandbox: same program, a child process
        p = subprocess.run([sys.executable, "-I", "-"], input=program, capture_output=True, text=True, timeout=30)
        return "sandbox", {"exit": p.returncode, "stdout": p.stdout, "stderr": p.stderr, "timed_out": False}
    monkeypatch.setattr(toolsmith, "isolation", lambda: "sandbox")
    monkeypatch.setattr(toolsmith, "isolated", isolated)
    tool_loader._CACHE.clear()
    bootstrap.ensure_tools_dir()
    with open(os.path.join(tool_loader.local_dir(), "word_count.py"), "w") as f:
        f.write(LOCAL_TOOL)
    _login(page, server)
    page.goto(server["url"] + "/#/owner/tools")
    page.get_by_test_id("discover-btn").click()
    expect(page.get_by_test_id("discovered-list")).to_contain_text("local:word_count")
    expect(page.get_by_test_id("runner-status")).to_be_visible()
    # audit 2026-12-27 M-2: what discovery found by itself waits for the owner before it runs from the Tools world
    page.get_by_test_id("accept-local:word_count").click()
    expect(page.get_by_test_id("accept-local:word_count")).to_have_count(0)
    page.goto(server["url"] + "/#/tools")
    page.get_by_test_id("cat-discovered").click()
    expect(page.get_by_test_id("tool-source-local:word_count")).to_be_visible()
    page.get_by_test_id("tool-local:word_count").click()
    page.get_by_test_id("arg-text").fill("واحد اثنان ثلاثة")
    page.get_by_test_id("btn-run-tool").click()
    expect(page.get_by_test_id("tool-output")).to_contain_text("\"words\": 3")
    page.goto(server["url"] + "/#/")
    page.get_by_test_id("mode-auto").click()
    page.get_by_test_id("input-goal").fill("مرحبا")
    expect(page.get_by_test_id("route-preview")).to_have_attribute("data-route", "ai")
    expect(page.get_by_test_id("route-classifier")).to_be_visible()
    tool_loader._CACHE.clear()


def test_git_import_is_disabled_with_the_alternative_when_git_is_missing(page, server, monkeypatch):
    """Directive 3, item 4: no button that fails when pressed. Without git (the production image) the import button
    is disabled and the owner sees the alternative; with git it is enabled again."""
    from app import bootstrap, tool_loader

    bootstrap.ensure_tools_dir()
    monkeypatch.setattr(tool_loader, "git_available", lambda: False)
    _login(page, server)
    page.goto(server["url"] + "/#/owner/tools")
    hint = page.get_by_test_id("git-import-hint")
    expect(hint).to_contain_text("استيراد git غير متاح في الإنتاج")
    expect(hint).to_contain_text("data/vault/oss/<project>/")
    expect(hint).to_contain_text("اكتشف الآن")
    expect(page.get_by_test_id("git-import-btn")).to_be_disabled()
    expect(page.get_by_test_id("tool-import").locator("input")).to_be_disabled()
    expect(page.get_by_test_id("discover-btn")).to_be_enabled()  # the alternative itself works
    monkeypatch.setattr(tool_loader, "git_available", lambda: True)
    page.reload()
    expect(page.get_by_test_id("git-import-hint")).to_have_count(0)
    page.get_by_test_id("tool-import").locator("input").fill("https://github.com/owner/project")
    expect(page.get_by_test_id("git-import-btn")).to_be_enabled()
