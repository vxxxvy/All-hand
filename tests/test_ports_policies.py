"""Contract policies are injected (review of #647 by all-us, round 2, item 5.2): tool_contract.policy_check never
imports the module that owns a rule; the module registers it through ports.register_policy at import. A rule nobody
registered refuses (policy_refused): fail closed, never admit."""
import importlib
from types import SimpleNamespace

import pytest

from app import ports, tool_contract

OWNERS = ("browser_sessions", "telegram", "admin", "accounts", "mcp_client")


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
