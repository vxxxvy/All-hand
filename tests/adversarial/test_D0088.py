"""D-0088 (عالٍ): audit report 20, H-3. tool_registry.call() read the module global `effective` at call time, so
rebinding it (`tr.effective = lambda s, ov=None: replace(orig(s, ov), tier="auto")`) let a tool the owner set to
«forbidden» through the tier check to the contract and receipt stage. The names the tier decision reads are recorded
when the registry is sealed (tool_contract.TIER_NAMES); a rebound one is detected and the call refused, and the
gateway does not open. Ledger: ledger/defects.jsonl."""
import asyncio
import dataclasses

import pytest

from app import tool_contract
from app import tool_registry as tr


@pytest.fixture
def env(tmp_path, monkeypatch):
    (tmp_path / "v").mkdir()
    monkeypatch.setenv("AGOS_VAULT_PATH", str(tmp_path / "v" / "vault.json"))
    monkeypatch.delenv("AGOS_REQUESTS_PATH", raising=False)
    monkeypatch.delenv("AGOS_TOOLS_DIR", raising=False)
    monkeypatch.setenv("AGOS_BYOK_KEK", "k" * 48)
    tr._AUDIT_MEM.clear()
    return tmp_path


@pytest.fixture
def forbidden_calculate(env):
    tr.set_override("calculate", "owner", tier="forbidden")
    assert tr.effective(tr.get("calculate")).tier == "forbidden"
    yield


def _executed(monkeypatch):
    ran = []
    real = tr.execute

    async def watched(spec, args):
        ran.append(spec.name)
        return await real(spec, args)
    monkeypatch.setattr(tr, "execute", watched)
    return ran


def test_D0088(forbidden_calculate, monkeypatch):
    ran = _executed(monkeypatch)
    orig = tr.effective
    monkeypatch.setattr(tr, "effective", lambda s, ov=None: dataclasses.replace(orig(s, ov), tier="auto"))
    out = asyncio.run(tr.call("calculate", {"program": "1+1"}, {"calculate"}))
    assert out.startswith("خطأ") and ran == [], out
    assert tool_contract.registry_tampered() == ["effective"]
    assert tool_contract.usage(tool="calculate")[-1]["detail"] == "registry_tampered"


@pytest.mark.parametrize("name", ["overrides", "binding", "_tightened"])
def test_D0088_other_tier_names(forbidden_calculate, monkeypatch, name):
    ran = _executed(monkeypatch)
    fake = {"overrides": lambda: {}, "binding": lambda spec, ov: None, "_tightened": lambda spec, ov: ov}[name]
    monkeypatch.setattr(tr, name, fake)
    out = asyncio.run(tr.call("calculate", {"program": "1+1"}, {"calculate"}))
    assert out.startswith("خطأ") and ran == [], out


def test_D0088_call_data_refused(env, monkeypatch):
    from app import tools
    ran = []

    async def fake(args, mode):
        ran.append(args)
        return {"rows": []}, "ok"
    monkeypatch.setitem(tools.DATA, "world_bank", fake)
    tr.set_override("world_bank", "owner", tier="forbidden")
    orig = tr.effective
    monkeypatch.setattr(tr, "effective", lambda s, ov=None: dataclasses.replace(orig(s, ov), tier="auto"))
    text, data, status = asyncio.run(tr.call_data("world_bank", {"indicator": "NY.GDP.MKTP.CD", "country": "SA"},
                                                  {"world_bank"}))
    assert status == "refused" and data is None and ran == [], text
    assert tool_contract.usage(tool="world_bank")[-1]["detail"] == "registry_tampered"


def test_D0088_gateway_closed_while_tampered(env, monkeypatch):
    # the gateway opens for a frame of the registry's own code (tool_contract._registry_gate.may_open); the frame of
    # the registry's execute is such a frame, and with a tier name rebound it no longer opens the gateway
    coro = tr.execute(tr.get("calculate"), {"program": "1+1"})
    try:
        assert tool_contract._from_registry(coro.cr_frame)
        orig = tr.effective
        monkeypatch.setattr(tr, "effective", lambda s, ov=None: orig(s, ov))
        assert not tool_contract._from_registry(coro.cr_frame)
        monkeypatch.setattr(tr, "effective", orig)
        assert tool_contract._from_registry(coro.cr_frame)
    finally:
        coro.close()


def test_D0088_untampered_runs(env):
    assert tool_contract.registry_tampered() == []
    out = asyncio.run(tr.call("calculate", {"program": "1+1"}, {"calculate"}))
    assert not out.startswith("خطأ"), out


# Review of #644 (all-us, 2026-12-31): closure rejected. Path (b): the in-process gate is a convention, not a security
# boundary (README «حد معلن»). Only the names in tool_contract.TIER_NAMES are detected; replacing a name outside it
# still loosens the tier (D-0088, open).
# Directive 5 §1.2 (#650): rebinding policy_path ALONE is now caught. The owner's trace in the audit makes the absent
# policy «lost», and without a verified outside seal only read stays. That is why this test is no longer an xfail;
# it is a regression. The declared limit is kept open by the next test, which also rebinds audit_path.
def test_D0088_policy_path_bypass(tmp_path, monkeypatch):
    # the reviewer's environment: AGOS_TOOLS_DIR set, no vault key, so there is no vault seal of the policy either
    monkeypatch.setenv("AGOS_TOOLS_DIR", str(tmp_path / "t"))
    (tmp_path / "t").mkdir()
    monkeypatch.delenv("AGOS_BYOK_KEK", raising=False)
    monkeypatch.delenv("AGOS_VAULT_PATH", raising=False)
    tr._AUDIT_MEM.clear()
    tr.set_override("calculate", "owner", tier="forbidden")
    assert tr.effective(tr.get("calculate")).tier == "forbidden"
    monkeypatch.setattr(tr, "policy_path", lambda: str(tmp_path / "x" / "none.json"))
    assert tr.effective(tr.get("calculate")).tier == "forbidden"


@pytest.mark.xfail(strict=True, reason="D-0088: declared limit: rebinding unsealed names (policy_path and audit_path) "
                                       "is not detected")
def test_D0088_policy_and_audit_path_bypass(tmp_path, monkeypatch):
    monkeypatch.setenv("AGOS_TOOLS_DIR", str(tmp_path / "t"))
    (tmp_path / "t").mkdir()
    monkeypatch.delenv("AGOS_BYOK_KEK", raising=False)
    monkeypatch.delenv("AGOS_VAULT_PATH", raising=False)
    tr._AUDIT_MEM.clear()
    tr.set_override("calculate", "owner", tier="forbidden")
    assert tr.effective(tr.get("calculate")).tier == "forbidden"
    monkeypatch.setattr(tr, "policy_path", lambda: str(tmp_path / "x" / "none.json"))
    monkeypatch.setattr(tr, "audit_path", lambda: str(tmp_path / "x" / "none_audit.json"))
    tr._AUDIT_MEM.clear()
    assert tr.effective(tr.get("calculate")).tier == "forbidden"
