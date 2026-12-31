"""H-2 (audit 22; ledger D-0093), directive 5 §1.2: the reviewer's scenario (c) on 8fcde20a, verbatim.

The production image runs as uid 10001 with HOME=/nonexistent (Dockerfile:39) and no AGOS_POLICY_STATE_DIR, so the
outside seal was never written. After deleting the vault folder, with AGOS_POLICY_REQUIRE_INIT=1 (production
behaviour), the owner's «forbidden» on calculate (a compute tool) fell to auto, and policy_init("someone") declared a
fresh install without --force and without policy_init_forced. Declaring a fresh install must not be easier than
deleting the folder.

Now, in production (or AGOS_POLICY_REQUIRE_INIT=1):
- AGOS_POLICY_STATE_DIR is required: unset, not writable, or inside dirname(AGOS_VAULT_PATH) is a problem; there is
  no fallback to ~ and /ready answers 503;
- «uninitialised» forbids every tool that is not read (compute too: nothing tells what the owner decided);
- policy init over «uninitialised» is refused without --force, and --force is audited as policy_init_forced.
"""
import asyncio
import os

import pytest
from fastapi.testclient import TestClient

from app import tool_registry as tr


@pytest.fixture()
def prodlike(tmp_path, monkeypatch):
    v = tmp_path / "data" / "vault"
    v.mkdir(parents=True)
    monkeypatch.setenv("AGOS_ENV", "dev")
    monkeypatch.setenv("AGOS_POLICY_REQUIRE_INIT", "1")
    monkeypatch.setenv("HOME", "/nonexistent")
    monkeypatch.delenv("AGOS_POLICY_STATE_DIR", raising=False)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setenv("AGOS_VAULT_PATH", str(v / "vault.json"))
    monkeypatch.setenv("AGOS_BYOK_KEK", "k" * 48)
    monkeypatch.delenv("AGOS_TOOLS_DIR", raising=False)
    monkeypatch.delenv("AGOS_TOOL_POLICY_KEY_FILE", raising=False)
    restart()
    yield v
    restart()


def restart():
    tr._SIGNED.clear()
    tr._SEAL_CHECKED.clear()
    tr._VERIFIED.clear()
    tr._LOST.clear()
    tr._ABSENT.clear()
    tr._STALE_SEEN.clear()


def wipe(v):
    for f in os.listdir(v):
        os.remove(os.path.join(v, f))


def test_scenario_c_the_owners_forbidden_does_not_fall_to_auto(prodlike):
    tr.set_override("calculate", "owner", tier="forbidden")
    assert tr.effective(tr.get("calculate")).tier == "forbidden"
    wipe(prodlike)
    restart()
    st = tr.policy_state()
    assert st["state"] in ("uninitialised", "lost"), st
    assert tr.effective(tr.get("calculate"), tr.overrides().get("calculate") or {}).tier == "forbidden"
    assert asyncio.run(tr.call("calculate", {"program": "2+2"}, {"calculate"})) != "2+2 = 4"


def test_scenario_c_init_without_force_is_refused_and_force_is_audited(prodlike, tmp_path, monkeypatch):
    tr.set_override("calculate", "owner", tier="forbidden")
    wipe(prodlike)
    restart()
    ok, msg = tr.policy_init("someone")
    assert not ok and "--force" in msg, msg
    assert tr.effective(tr.get("calculate"), tr.overrides().get("calculate") or {}).tier == "forbidden"
    # --force still needs a usable state directory: a fresh install whose seal cannot be written is the same hole
    ok, msg = tr.policy_init("someone", force=True)
    assert not ok and "AGOS_POLICY_STATE_DIR" in msg, msg
    monkeypatch.setenv("AGOS_POLICY_STATE_DIR", str(tmp_path / "policy-state"))
    ok, msg = tr.policy_init("someone", force=True)
    assert ok, msg
    events = [e["event"] for e in tr.audit_log(500)]
    assert "policy_init_forced" in events and "policy_init" not in events


def test_no_fallback_to_home_in_production(prodlike):
    assert tr.policy_state_dir_problem() != ""
    tr.set_override("calculate", "owner", tier="forbidden")
    assert not os.path.exists("/nonexistent/.config/agos")
    assert "policy_seal_failed" in [e["event"] for e in tr.audit_log(500)]


@pytest.mark.parametrize("where", ["unset", "inside_vault_dir", "not_writable"])
def test_state_dir_problems_are_named(prodlike, tmp_path, monkeypatch, where):
    if where == "inside_vault_dir":
        monkeypatch.setenv("AGOS_POLICY_STATE_DIR", str(prodlike / "seal"))
    elif where == "not_writable":
        d = tmp_path / "ro"
        d.mkdir()
        os.chmod(d, 0o500)
        if os.access(d, os.W_OK):  # root ignores the mode
            pytest.skip("running as root: a 0500 directory is still writable")
        monkeypatch.setenv("AGOS_POLICY_STATE_DIR", str(d))
    assert tr.policy_state_dir_problem() != ""


def test_ready_is_503_in_production_without_the_state_dir(prodlike, monkeypatch):
    from app import main, store
    async def ok():
        return {"ready": True}
    monkeypatch.setattr(store, "readiness", ok)
    with TestClient(main.app) as c:
        assert c.get("/ready").status_code == 503
    monkeypatch.setenv("AGOS_POLICY_STATE_DIR", str(prodlike.parent.parent / "policy-state"))
    with TestClient(main.app) as c:
        assert c.get("/ready").status_code == 200
