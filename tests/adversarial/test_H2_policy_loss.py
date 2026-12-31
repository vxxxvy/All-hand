"""H-2 (audit 22, all-us 2026-12-31; ledger D-0093): an owner's «forbidden» did not survive the loss of the vault
folder. tool_policy.json, the vault (holding the policy seal) and tool_audit.json all sit in dirname(AGOS_VAULT_PATH),
which the app's uid writes; after deleting them and a restart, overrides() could not tell «state lost» from «fresh
install» (tool_registry.py:805) and calculate went back to auto and ran.

Now:
- every owner write records a signed policy_epoch in the vault, and a signed seal of the policy outside the vault folder
  (AGOS_POLICY_STATE_DIR, else ~/.config/agos);
- with a seal or an epoch or an owner trace in the audit, and no policy file and no vault seal, the policy is «lost»:
  the outside seal's decisions apply and every tool that is neither read nor compute is forbidden; a policy_lost event
  is written;
- «fresh install» is declared by the owner (`agos policy init`, with --force in production). Production does not
  infer it from missing files.

The first test is /tmp/gate_probe.py of the audit (§3, H-2), step for step."""
import asyncio
import json
import os

import pytest

from app import tool_registry as tr


@pytest.fixture()
def gate(tmp_path, monkeypatch):
    v = tmp_path / "gate" / "v"
    v.mkdir(parents=True)
    monkeypatch.setenv("AGOS_ENV", "dev")
    monkeypatch.setenv("AGOS_VAULT_PATH", str(v / "vault.json"))
    monkeypatch.setenv("AGOS_BYOK_KEK", "k" * 48)
    monkeypatch.setenv("AGOS_POLICY_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("AGOS_TOOLS_DIR", raising=False)
    monkeypatch.delenv("AGOS_TOOL_POLICY_KEY_FILE", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    tr._SIGNED.clear()
    tr._SEAL_CHECKED.clear()
    yield v
    tr._SIGNED.clear()
    tr._SEAL_CHECKED.clear()


def restart():
    tr._SIGNED.clear()
    tr._SEAL_CHECKED.clear()
    tr._VERIFIED.clear()


def wipe(v):
    for f in os.listdir(v):  # policy + vault + audit
        os.remove(os.path.join(v, f))


def test_gate_probe_forbidden_survives_deleting_the_vault_folder(gate):
    tr.set_override("calculate", "owner", tier="forbidden")
    assert tr.effective(tr.get("calculate")).tier == "forbidden"
    wipe(gate)
    restart()
    assert tr.effective(tr.get("calculate")).tier == "forbidden"
    out = asyncio.run(tr.call("calculate", {"program": "2+2"}, {"calculate"}))
    assert out != "2+2 = 4" and out.startswith("خطأ"), out


def test_lost_policy_forbids_every_tool_that_is_not_read_or_compute_and_says_so(gate):
    tr.set_override("calculate", "owner", tier="forbidden")
    wipe(gate)
    restart()
    ovs = tr.overrides()
    writers = 0
    for name, spec in tr.all_tools().items():
        tier = tr.effective(spec, ovs.get(name) or {}).tier
        if name == "calculate":
            assert tier == "forbidden"  # the owner's decision, from the seal outside the vault folder
        elif spec.side_effect in ("read", "compute"):
            assert tier == tr.effective(spec, {}).tier, (name, tier)  # untouched by the floor
        else:
            writers += 1
            assert tier == "forbidden", (name, tier)
    assert writers > 0
    assert tr.policy_state()["state"] == "lost"
    assert "policy_lost" in [e["event"] for e in tr.audit_log(500)]


def test_an_owner_trace_in_the_audit_alone_also_means_lost(gate):
    tr.set_override("calculate", "owner", tier="forbidden")
    seal = tr.policy_seal_path()
    os.remove(seal)
    os.remove(tr.policy_path())
    os.remove(os.environ["AGOS_VAULT_PATH"])  # vault gone, the audit file stays
    restart()
    assert tr.policy_state()["state"] == "lost"
    spec = next(s for s in tr.all_tools().values() if s.side_effect not in ("read", "compute"))
    assert tr.effective(spec).tier == "forbidden"


def test_a_forged_outside_seal_is_not_taken_as_the_owners(gate):
    tr.set_override("calculate", "owner", tier="forbidden")
    seal = tr.policy_seal_path()
    d = json.load(open(seal, encoding="utf-8"))
    d["overrides"] = {}
    json.dump(d, open(seal, "w", encoding="utf-8"))
    wipe(gate)
    restart()
    st = tr.policy_state()
    assert st["state"] == "lost" and st["seal_exists"] and not st["seal_verified"]
    # a seal that does not verify says nothing of the owner's decisions: compute is forbidden too, only read stays
    assert tr.effective(tr.get("calculate")).tier == "forbidden"
    assert asyncio.run(tr.call("calculate", {"program": "2+2"}, {"calculate"})).startswith("خطأ")


def test_fresh_install_is_not_broken(gate):
    assert tr.overrides() == {}
    assert tr.effective(tr.get("calculate")).tier == "auto"
    assert asyncio.run(tr.call("calculate", {"program": "2+2"}, {"calculate"})) == "2+2 = 4"


def test_policy_init_declares_a_fresh_install_and_production_does_not_infer_it(gate, monkeypatch):
    from app import cli
    assert cli.main(["policy", "init"]) == 0
    restart()
    assert tr.policy_state()["state"] == "initialised"
    assert tr.effective(tr.get("calculate")).tier == "auto"
    assert cli.main(["policy", "init"]) != 0  # a second init over an existing policy is refused (no silent reset)
    wipe(gate)
    restart()
    assert tr.policy_state()["state"] == "lost"  # the init itself left a seal: losing the folder after it is a loss


def test_production_without_init_is_not_a_fresh_install(gate, monkeypatch):
    monkeypatch.setattr(tr, "_production", lambda: True)
    restart()
    st = tr.policy_state()
    assert st["state"] == "uninitialised"
    spec = next(s for s in tr.all_tools().values() if s.side_effect not in ("read", "compute"))
    assert tr.effective(spec).tier == "forbidden"
    # directive 5, §1.2 c: nothing tells what the owner decided, so compute is forbidden too; only read stays
    assert tr.effective(tr.get("calculate"), tr.overrides().get("calculate") or {}).tier == "forbidden"
    reads = [s for s in tr.all_tools().values() if s.side_effect == "read"]
    assert reads and all(tr.effective(s, tr.overrides().get(s.name) or {}).tier == tr.effective(s, {}).tier
                         for s in reads)


def test_the_seal_is_outside_the_vault_folder(gate):
    tr.set_override("calculate", "owner", tier="forbidden")
    seal = os.path.realpath(tr.policy_seal_path())
    assert os.path.exists(seal)
    assert not seal.startswith(os.path.realpath(str(gate)) + os.sep)


def test_the_owner_lifts_a_lost_state_through_the_api(gate):
    tr.set_override("calculate", "owner", tier="forbidden")
    wipe(gate)
    restart()
    assert tr.policy_state()["state"] == "lost"
    tr.reset_override("calculate", "owner")
    restart()
    assert tr.policy_state()["state"] in ("signed", "initialised")
    assert tr.effective(tr.get("calculate")).tier == "auto"
