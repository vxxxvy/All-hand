"""Directive 5 §1.1 (all-us review of #647): injection without a freeze repeats the lesson of H-3 / D-0088.

On 1b60f7dc every ports.install_* except install_owner_action_caller accepted a replacement at any time after start-up:
any code in the process could install a fake key authority, vault or builtin tools, with no audit event. Now app/boot.py
ends with ports.freeze(). After it every install_* and register_* raises RuntimeError("ports frozen") and writes an
audit event, and each accessor hands out the object recorded at the freeze (a replacement through the module attribute
is detected by id, audited, and not used).
"""
import importlib

import pytest

from app import ports, tool_registry


class FakeKA:
    def integrity(self, *a, **k):
        return "fake"

    def external(self, *a, **k):
        return "fake"

    def domain_key(self, *a, **k):
        return b"fake"


def _events():
    return [e["event"] for e in tool_registry.audit_log(500)]


@pytest.fixture()
def booted(tmp_path, monkeypatch):
    monkeypatch.setenv("AGOS_VAULT_PATH", str(tmp_path / "v" / "vault.json"))
    (tmp_path / "v").mkdir()
    importlib.import_module("app.boot")
    return ports.key_authority()


def test_boot_freezes_the_ports(booted):
    assert ports.frozen()


def test_install_key_authority_after_boot_is_refused_and_audited(booted):
    with pytest.raises(RuntimeError, match="ports frozen"):
        ports.install_key_authority(FakeKA())
    assert ports.key_authority() is booted
    assert "ports_frozen_install" in _events()


@pytest.mark.parametrize("call", [
    lambda: ports.install_vault(None),
    lambda: ports.install_builtin_tools(None),
    lambda: ports.install_owner_channel(None),
    lambda: ports.install_run_table(None),
    lambda: ports.register_policy("telegram_owner_send", lambda args: ""),
    lambda: ports.register_approval_kind("whatsapp.send", validate=lambda p: p),
    lambda: ports.register_tool_source("mcp", registered_tools=lambda: [], execute=lambda s, a: ""),
])
def test_every_install_and_register_is_refused_after_the_freeze(booted, call):
    before = (ports.vault(), ports.builtin_tools(), ports.owner_channel(), ports.run_table(),
              ports.policy("telegram_owner_send"), ports.approval_kind("whatsapp.send"), ports.tool_source("mcp"))
    with pytest.raises(RuntimeError, match="ports frozen"):
        call()
    after = (ports.vault(), ports.builtin_tools(), ports.owner_channel(), ports.run_table(),
             ports.policy("telegram_owner_send"), ports.approval_kind("whatsapp.send"), ports.tool_source("mcp"))
    assert all(a is b for a, b in zip(before, after))


def test_a_replacement_through_the_module_attribute_is_detected_and_not_used(booted, monkeypatch):
    fake = FakeKA()
    monkeypatch.setattr(ports, "_KEY_AUTHORITY", fake)
    assert ports.key_authority() is booted  # compared by id with the object recorded at the freeze
    assert "ports_tampered" in _events()
    monkeypatch.setattr(ports, "_POLICIES", {**ports._POLICIES, "telegram_owner_send": lambda args: ""})
    assert ports.policy("telegram_owner_send") is not None
    assert ports.policy("telegram_owner_send")({"to": "anyone"}) != ""  # the registered rule, not the planted one
