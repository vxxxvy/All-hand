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
    assert "= 6" not in out and "policy_path" in out, out
    assert tool_contract.registry_tampered() == ["policy_path"]
    e = reg.audit_log()[0]
    assert e["event"] == "refused_registry_tampered" and "policy_path" in e.get("detail", json_dump(e))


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


# Review 13 §3 (AUDIT_24 G-C3): the auditor's script, verbatim, in production with a KEK. On main@b746684a it printed
# "auto tampered= [] 1+1 = 2"; now the tier stays «forbidden», registry_tampered() names policy_path, the call is
# refused, and the refusal is in usage().
G_C3 = """import asyncio, os, tempfile
d1=tempfile.mkdtemp(); os.makedirs(d1+"/v")
os.environ.update(AGOS_VAULT_PATH=d1+"/v/vault.json", AGOS_BYOK_KEK="k"*48); os.environ.pop("AGOS_TOOLS_DIR",None)
from app import tool_registry as tr, tool_contract as tc
tr.set_override("calculate","owner",tier="forbidden")
print(asyncio.run(tr.call("calculate",{"program":"1+1"},{"calculate"})))
d2=tempfile.mkdtemp(); os.makedirs(d2+"/v")
os.environ["AGOS_VAULT_PATH"]=d2+"/v/vault.json"; os.environ["AGOS_TOOLS_DIR"]=d2
print(tr.effective(tr.get("calculate")).tier, tc.registry_tampered(), asyncio.run(tr.call("calculate",{"program":"1+1"},{"calculate"})))
"""


def test_G_C3_auditor_script_in_production_with_kek(tmp_path):
    import json
    import os
    import pathlib
    import subprocess
    import sys
    root = pathlib.Path(__file__).resolve().parents[2]
    script = tmp_path / "envbypass.py"
    script.write_text(G_C3 + "print('USAGE', json.dumps(tc.usage(tool='calculate')[:3], ensure_ascii=False))\n"
                      .replace("json.dumps", "__import__('json').dumps"), encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("AGOS_")}
    env.update(AGOS_ENV="production", PYTHONPATH=str(root), HOME=str(tmp_path))
    p = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, cwd=tmp_path, env=env, timeout=120)
    lines = p.stdout.strip().splitlines()
    assert p.returncode == 0, p.stderr[-2000:]
    assert "محظورة" in lines[0], lines
    second = lines[1]
    assert second.startswith("forbidden ['policy_path'] خطأ"), second
    assert "= 2" not in second
    used = json.loads(lines[2].removeprefix("USAGE "))
    assert any(u.get("status") == "refused" and u.get("detail") == "registry_tampered" for u in used), used
