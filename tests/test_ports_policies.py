"""Contract policies are injected (review of #647 by all-us, round 2, item 5.2): tool_contract.policy_check never
imports the module that owns a rule; the module registers it through ports.register_policy at import. A rule nobody
registered refuses (policy_refused): fail closed, never admit."""
import importlib
from types import SimpleNamespace

import pytest

from app import ports, tool_contract

OWNERS = ("browser_sessions", "telegram", "admin", "accounts", "mcp_client")


@pytest.fixture(autouse=True)
def _unfrozen(monkeypatch):
    """These tests are about a process where nothing (or something else) was installed yet, before app/boot.py's
    ports.freeze() (directive 5, §1.1). The frozen behaviour is tests/adversarial/test_ports_freeze.py."""
    monkeypatch.setattr(ports, "_FROZEN", None)


def _spec(name):
    return SimpleNamespace(name=name, source="builtin")


@pytest.mark.parametrize("name", sorted(tool_contract.POLICIES))
def test_an_unregistered_policy_refuses(name, monkeypatch):
    monkeypatch.setattr(ports, "_POLICIES", {})
    assert tool_contract.policy_check(_spec(name), {}) == "policy_refused"
    assert tool_contract.policy_check(_spec(name), {"anything": "at all"}) == "policy_refused"


def test_every_policy_is_registered_by_the_module_that_owns_it():
    for m in OWNERS:
        importlib.import_module(f"app.{m}")
    assert {n for n in tool_contract.POLICIES if ports.policy(n) is None} == set()


def test_the_registered_rule_decides(monkeypatch):
    monkeypatch.setattr(ports, "_POLICIES", {})
    ports.register_policy("telegram_owner_send", lambda args: "" if args.get("ok") else "recipient_not_owner")
    assert tool_contract.policy_check(_spec("telegram_owner_send"), {"ok": 1}) == ""
    assert tool_contract.policy_check(_spec("telegram_owner_send"), {}) == "recipient_not_owner"
    ports.register_policy("telegram_owner_send", lambda args: 1 / 0)  # a rule that cannot decide refuses
    assert tool_contract.policy_check(_spec("telegram_owner_send"), {}) == "policy_error:zerodivisionerror"
    ports.register_policy("telegram_owner_send", lambda args: "Not A Code!")  # never echo a value
    assert tool_contract.policy_check(_spec("telegram_owner_send"), {}) == "policy_refused"


def test_only_names_of_the_fixed_table_can_be_registered(monkeypatch):
    monkeypatch.setattr(ports, "_POLICIES", {})
    with pytest.raises(ValueError):
        ports.register_policy("not_a_policy", lambda args: "")
    with pytest.raises(TypeError):
        ports.register_policy("telegram_owner_send", "not callable")
    assert ports._POLICIES == {}


def test_a_tool_without_a_policy_or_not_builtin_is_not_asked(monkeypatch):
    monkeypatch.setattr(ports, "_POLICIES", {})
    assert tool_contract.policy_check(_spec("web_search"), {}) == ""
    assert tool_contract.policy_check(SimpleNamespace(name="telegram_owner_send", source="mcp"), {}) == ""


def test_owner_actions_refuse_when_no_caller_is_installed(monkeypatch):
    """tool_registry.run_owner_action admits only app/admin.py's frames, now read from ports; nothing installed: no
    frame matches and nothing runs, even the frame of admin.py itself."""
    import asyncio

    from app import admin, tool_registry as reg
    assert ports.owner_action_caller() is admin.__dict__
    monkeypatch.setattr(ports, "_OWNER_ACTION_GLOBALS", None)
    eff = reg.effective(reg.get("owner_mail_self_test"))
    ns = dict(admin.__dict__)
    exec("def f(reg, eff):\n    return reg.run_owner_action(eff, {})", admin.__dict__, ns)  # noqa: S102
    out = ns["f"](reg, eff)
    out = asyncio.run(out) if asyncio.iscoroutine(out) else out
    assert "مرفوض" in str(out)


def test_the_owner_action_caller_is_installed_once(monkeypatch):
    monkeypatch.setattr(ports, "_OWNER_ACTION_GLOBALS", None)
    g = {}
    ports.install_owner_action_caller(g)
    ports.install_owner_action_caller(g)  # the same module again (reload): accepted
    with pytest.raises(RuntimeError):
        ports.install_owner_action_caller({})
    with pytest.raises(TypeError):
        monkeypatch.setattr(ports, "_OWNER_ACTION_GLOBALS", None)
        ports.install_owner_action_caller(object())


def test_no_vault_installed_is_the_vault_off(monkeypatch):
    """Nothing installed: no value is known (redact is the identity), read None, exists False, and put / subkey raise
    VaultError, so a keyed ledger refuses rather than run unkeyed. app/vault.py installs itself and its VaultError is a
    ports.VaultError."""
    from app import vault
    assert ports.vault().read is vault.read and issubclass(vault.VaultError, ports.VaultError)
    monkeypatch.setattr(ports, "_VAULT", None)
    v = ports.vault()
    assert v.redact("x") == "x" and v.read("A", "server:providers", "p") is None and v.exists("A") is False
    for call in (lambda: v.put("A", "b"), lambda: v.subkey(b"i")):
        with pytest.raises(ports.VaultError):
            call()
    with pytest.raises(TypeError):
        ports.install_vault(object())


# ---- approval kinds (approvals.create never imports accounts, browser_sessions, toolsmith, whatsapp) ------------
KIND_OWNERS = {"account.register": "accounts", "browser.session_read": "browser_sessions",
               "tool.promote": "toolsmith", "whatsapp.send": "whatsapp"}


@pytest.mark.parametrize("kind", sorted(KIND_OWNERS))
def test_an_unregistered_approval_kind_is_refused_before_anything_is_stored(kind, monkeypatch, tmp_path):
    from app import approvals
    monkeypatch.setenv("AGOS_REQUESTS_PATH", str(tmp_path / "requests.json"))
    monkeypatch.setattr(ports, "_APPROVAL_KINDS", {})
    with pytest.raises(approvals.ApprovalError, match="kind_not_installed"):
        approvals.create(kind, "t", {"op_id": "x", "anything": "at all"})
    assert not (tmp_path / "requests.json").exists()


def test_every_external_approval_kind_is_registered_by_the_module_that_owns_it():
    from app import approvals
    assert set(KIND_OWNERS) == set(approvals._EXTERNAL_KINDS)
    for m in KIND_OWNERS.values():
        importlib.import_module(f"app.{m}")
    assert {k for k in KIND_OWNERS if ports.approval_kind(k) is None} == set()
    assert ports.approval_kind("account.register").keys() >= {"validate", "outcome", "mark_in_doubt"}
    assert "title" in ports.approval_kind("whatsapp.send")


def test_the_registered_check_decides_and_names_the_title(monkeypatch, tmp_path):
    from app import approvals
    monkeypatch.setenv("AGOS_REQUESTS_PATH", str(tmp_path / "requests.json"))
    monkeypatch.setattr(ports, "_APPROVAL_KINDS", {})

    def check(p):
        if not p.get("ok"):
            raise approvals.ApprovalError("bad_request")
        return {"ok": True, "op_id": "o1"}
    ports.register_approval_kind("tool.promote", validate=check, title=lambda p: "from the owner module")
    with pytest.raises(approvals.ApprovalError, match="bad_request"):
        approvals.create("tool.promote", "t", {})
    r = approvals.create("tool.promote", "ignored", {"ok": 1, "extra": "dropped"})
    assert r["payload"] == {"ok": True, "op_id": "o1"} and r["title"] == "from the owner module"


def test_only_kinds_of_the_fixed_table_and_known_hooks_can_be_registered(monkeypatch):
    monkeypatch.setattr(ports, "_APPROVAL_KINDS", {})
    with pytest.raises(ValueError):
        ports.register_approval_kind("not.a.kind", validate=lambda p: p)
    with pytest.raises(ValueError):
        ports.register_approval_kind("tool.promote", validate=lambda p: p, execute=lambda p: p)
    with pytest.raises(TypeError):
        ports.register_approval_kind("tool.promote")
    with pytest.raises(TypeError):
        ports.register_approval_kind("tool.promote", validate="not callable")
    assert ports._APPROVAL_KINDS == {}


def test_a_stopped_registration_without_its_reader_is_in_doubt(monkeypatch):
    from app import approvals
    monkeypatch.setattr(ports, "_APPROVAL_KINDS", {})
    st, why = approvals._resolve({"kind": "account.register", "payload": {"op_id": "o1"}})
    assert st == "in_doubt" and "not installed" in why["why"]
    assert approvals._resolve({"kind": "mail.send", "payload": {}}) is None


# ---- RunTable (app/resumer.py never imports app/main.py) ----------------------------------------------------------
def test_the_resumer_starts_nothing_without_a_run_table(monkeypatch):
    import asyncio
    from app import resumer, store

    async def rows(**kw):
        raise AssertionError("not reached: without a run table nothing is read or started")
    monkeypatch.setattr(store, "list_paused", rows)
    monkeypatch.setattr(ports, "_RUN_TABLE", None)
    monkeypatch.setitem(resumer.STATE, "last_error", "")
    assert asyncio.run(resumer.check_once(1.0)) == []
    assert resumer.STATE["last_error"] == "run_table_not_installed"


def test_main_installs_itself_as_the_run_table():
    from app import main
    t = ports.run_table()
    assert isinstance(t, main._RunTable)
    assert all(getattr(t, a) is getattr(main, a) for a in ports.RUN_TABLE_ATTRS)
    with pytest.raises(AttributeError):
        t.app  # only the names of ports.RUN_TABLE_ATTRS are readable through it
    with pytest.raises(TypeError):
        ports.install_run_table(object())


# ---- ToolSource (tool_registry / tool_contract never import mcp_client, toolsmith, tool_loader) -----------------
SOURCE_OWNERS = {"mcp": "mcp_client", "generated": "toolsmith", "discovered": "tool_loader"}


def test_every_tool_source_is_registered_by_the_module_that_owns_it():
    assert set(SOURCE_OWNERS) == set(ports.TOOL_SOURCES)
    for m in SOURCE_OWNERS.values():
        importlib.import_module(f"app.{m}")
    assert {k for k in SOURCE_OWNERS if ports.tool_source(k) is None} == set()
    assert "listed" in ports.tool_source("discovered") and "timeout_s" in ports.tool_source("mcp")


def test_no_source_installed_adds_admits_and_runs_nothing(monkeypatch):
    import asyncio
    from app import tool_contract, tool_registry as reg
    monkeypatch.setattr(ports, "_TOOL_SOURCES", {})
    live = reg._live_tools()
    assert not any(s.is_mcp or s.is_generated or s.is_discovered for s in live.values())
    assert set(live) <= set(reg.admitted(reg.builtins()))
    spec = SimpleNamespace(name="local:x", is_discovered=True, is_generated=False, is_mcp=False, source="local",
                           server="", remote_name="", schema={})
    monkeypatch.setattr(reg, "spec_sha", lambda s: "sha")
    assert reg.listed(spec)["reason"] == "runtime_admission_not_installed"
    monkeypatch.setattr(reg, "audit", lambda *a, **k: None)
    monkeypatch.setattr(reg, "_as_args", lambda s, a: dict(a or {}))
    # only this test stands in for the contract run (tool_contract.RUN admits only its owner module)
    monkeypatch.setattr(tool_contract, "RUN", SimpleNamespace(get=lambda: spec.name))
    out = asyncio.run(reg.execute(spec, {"q": 1}))
    assert out.startswith("خطأ") and "لم يُنفَّذ شيء" in out
    assert tool_contract.mcp_contract(SimpleNamespace(server="s")).timeout_s == 15.0


def test_a_source_must_name_known_hooks(monkeypatch):
    monkeypatch.setattr(ports, "_TOOL_SOURCES", {})
    with pytest.raises(ValueError):
        ports.register_tool_source("pip", registered_tools=list, execute=lambda s, a: "")
    with pytest.raises(ValueError):
        ports.register_tool_source("mcp", registered_tools=list, execute=lambda s, a: "", admit=lambda s: True)
    with pytest.raises(TypeError):
        ports.register_tool_source("mcp", registered_tools=list)
    assert ports._TOOL_SOURCES == {}


# ---- builtin contracts of jellykit (tool_contract never imports app/jellykit) ------------------------------------
def test_jellykit_registers_its_contracts_and_cannot_replace_one():
    from app import jellykit, tool_contract
    assert all(n in tool_contract.BUILTIN for n in jellykit.JK_TOOLS)
    name = sorted(jellykit.JK_TOOLS)[0]
    schema, c = tool_contract.BUILTIN[name]
    tool_contract.register_builtin_contracts({name: (schema, c)})  # the same entry again: no change
    looser = tool_contract.Contract("1", timeout_s=999, idempotent=True, limits=tool_contract.Limits(10**9, 10**9, 10**6))
    with pytest.raises(ValueError):
        tool_contract.register_builtin_contracts({name: (schema, looser)})
    assert tool_contract.BUILTIN[name] == (schema, c)
    with pytest.raises(ValueError):  # nor a contract of the orchestrator's own builtins
        tool_contract.register_builtin_contracts({"web_search": ({"type": "object"}, looser)})


def test_an_unregistered_builtin_gets_the_strictest_contract():
    from app import tool_contract
    spec = SimpleNamespace(name="not_registered_anywhere", is_mcp=False, is_discovered=False, is_generated=False,
                           source="builtin", schema=None)
    assert tool_contract.contract_of(spec).version == "missing"
    assert tool_contract.input_schema(spec)["type"] == "string"


# ---- BuiltinTools (no module of the orchestrator set imports app/tools.py) --------------------------------------
def test_tools_installs_itself_and_reexports_the_moved_names():
    from app import tools
    bt = ports.builtin_tools()
    assert isinstance(bt, tools._BuiltinTools)
    assert all(getattr(bt, a) is getattr(tools, a) for a in ports.BUILTIN_TOOLS_ATTRS)
    for n in ("PAGE_MARK", "READ_MARK", "EXEC_TOOLS", "NET_TOOLS", "SEARCH_GOAL", "NotThroughGateway"):
        assert getattr(tools, n) is getattr(ports, n), n
    with pytest.raises(AttributeError):
        bt.ask_owner  # only the names of ports.BUILTIN_TOOLS_ATTRS
    with pytest.raises(TypeError):
        ports.install_builtin_tools(object())


def test_no_builtin_tools_installed_fails_closed(monkeypatch):
    import asyncio
    from app import agents, orchestrator, tool_registry as reg
    from app.research import browser
    monkeypatch.setattr(ports, "_BUILTIN_TOOLS", None)
    bt = ports.builtin_tools()
    assert reg.builtins() == {}  # no builtin exists
    assert not agents.exec_allowed("run_python", True) and not agents.exec_allowed("web_search", True)
    assert reg.local_key_may_grant() is False  # a loosening of the tool policy is refused
    assert bt._resolve_public("example.com") is None  # no address is public
    out = asyncio.run(bt.call_builtin("web_search", {"query": "x"}))
    assert out.startswith("خطأ") and "لم يُنفَّذ" in out
    assert orchestrator._exact("2+2") is None  # no calculator: no exact value
    with pytest.raises(ports.BuiltinToolsUnavailable):
        bt._clip("x", 1)
    with pytest.raises(TypeError):
        bt.TOOLS["x"] = {}  # the empty tables are read-only
    monkeypatch.setenv("BROWSER_WORKER_URL", "http://w")
    monkeypatch.setenv("BROWSER_WORKER_SECRET", "s")
    assert browser.status()["fallback"] == {}
