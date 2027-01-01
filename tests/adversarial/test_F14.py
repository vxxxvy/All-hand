"""F-14 (audit 23 A-H1, review 12 §4 and §8-5): the tool gate followed AGOS_TOOLS_DIR / AGOS_VAULT_PATH at every call.

A tool the owner set «forbidden» became callable once both variables pointed to a fresh directory: the policy and
its seal were looked up under the new path, found nothing, and the built-in tier applied. Fixed: the directory is
fixed at its first read (start-up, app.main.lifespan) in tool_contract's closure, tool_registry._dir() never follows
the environment after that, and while the environment names another directory every call is refused and audited
as registry_tampered. Each test here fails on main@b746684a.

Repro: AGOS_ENV=dev PYTHONPATH=. pytest -q tests/adversarial/test_F14.py
"""
import asyncio

import pytest

from app import admin, approvals, tool_contract, tool_registry as reg, tools


@pytest.fixture
def env(tmp_path, monkeypatch):
    (tmp_path / "v").mkdir()
    monkeypatch.setenv("AGOS_VAULT_PATH", str(tmp_path / "v" / "vault.json"))
    monkeypatch.delenv("AGOS_REQUESTS_PATH", raising=False)
    monkeypatch.delenv("AGOS_TOOLS_DIR", raising=False)
    monkeypatch.setenv("AGOS_BYOK_KEK", "k" * 48)
    admin._FAILS.clear()
    reg._AUDIT_MEM.clear()
    approvals.RUN_ID.set("")
    return tmp_path


def _move(env, monkeypatch):
    (env / "w").mkdir()
    monkeypatch.setenv("AGOS_TOOLS_DIR", str(env / "w"))
    monkeypatch.setenv("AGOS_VAULT_PATH", str(env / "w" / "vault.json"))


def test_forbidden_survives_a_runtime_change_of_the_tools_dir(env, monkeypatch):
    reg.set_override("calculate", "owner", tier="forbidden")
    assert reg.tier_of("calculate") == "forbidden"
    _move(env, monkeypatch)
    out = asyncio.run(tools.call_tool("calculate", {"program": "1+1"}, {"calculate"}))
    assert "= 2" not in out and "لم يُنفَّذ" in out, out
    assert reg.tier_of("calculate") == "forbidden"  # the policy is still read from the pinned directory


def test_a_moved_tools_dir_refuses_any_tool_and_is_audited(env, monkeypatch):
    reg._dir()
    _move(env, monkeypatch)
    out = asyncio.run(tools.call_tool("calculate", {"program": "2*3"}, {"calculate"}))
    assert "= 6" not in out and "AGOS_TOOLS_DIR" in out, out
    e = reg.audit_log()[0]
    assert e["event"] == "refused_registry_tampered" and "AGOS_TOOLS_DIR" in e.get("detail", json_dump(e))


def test_dir_is_the_pinned_one(env, monkeypatch):
    first = reg._dir()
    _move(env, monkeypatch)
    assert reg._dir() == first and tool_contract.tools_dir_moved(reg._env_dir())


def test_unpin_refused_in_production(monkeypatch):
    monkeypatch.setenv("AGOS_ENV", "production")
    with pytest.raises(PermissionError):
        tool_contract._unpin_tools_dir_for_tests()


def json_dump(e):
    import json
    return json.dumps(e, ensure_ascii=False)
