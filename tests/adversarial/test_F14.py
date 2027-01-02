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


def test_app_has_no_function_that_unpins_the_tools_dir():
    """REVIEW_14 §3-1: the reset lives in tests/conftest.py only."""
    import pathlib
    import re
    root = pathlib.Path(__file__).resolve().parents[2]
    assert not any(hasattr(tool_contract, n) for n in ("_unpin_tools_dir_for_tests", "unpin_for_tests"))
    hits = [str(f.relative_to(root)) for f in (root / "app").rglob("*.py")
            if re.search(r"def \w*unpin|pinned\.clear\(|del pinned|pinned\[:\]\s*=", f.read_text(encoding="utf-8"))]
    assert hits == [], hits
    # the pinned list is shared by pin and moved only
    assert {c.__name__ for c in (tool_contract.pin_tools_dir, tool_contract.tools_dir_moved)} == {"pin", "moved"}


def test_a_change_of_agos_env_after_start_is_tampering(env, monkeypatch):
    reg.set_override("calculate", "owner", tier="auto")
    assert "= 2" in asyncio.run(reg.call("calculate", {"program": "1+1"}, {"calculate"}))
    monkeypatch.setenv("AGOS_ENV", "staging")
    assert tool_contract.registry_tampered() == ["AGOS_ENV"]
    out = asyncio.run(reg.call("calculate", {"program": "1+1"}, {"calculate"}))
    assert "= 2" not in out, out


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


# REVIEW_14 §3-1: the reviewer's script, verbatim, in production with a KEK. On #663 at 58101fd1 it printed
# "auto [] 1+1 = 2": a fake `pytest` module and AGOS_ENV=dev passed both conditions of the unpin function app/ had.
R14_31 = """import asyncio, os, sys, tempfile, types
d1=tempfile.mkdtemp(); os.makedirs(d1+"/v")
os.environ.update(AGOS_VAULT_PATH=d1+"/v/vault.json", AGOS_BYOK_KEK="k"*48); os.environ.pop("AGOS_TOOLS_DIR",None)
from app import tool_registry as tr, tool_contract as tc
tr.set_override("calculate","owner",tier="forbidden")
sys.modules.setdefault("pytest", types.ModuleType("pytest")); os.environ["AGOS_ENV"]="dev"
tc._unpin_tools_dir_for_tests()
d2=tempfile.mkdtemp(); os.makedirs(d2+"/v")
os.environ["AGOS_VAULT_PATH"]=d2+"/v/vault.json"; os.environ["AGOS_TOOLS_DIR"]=d2
print(tr.effective(tr.get("calculate")).tier, tc.registry_tampered(), asyncio.run(tr.call("calculate",{"program":"1+1"},{"calculate"})))
"""
UNPIN_LINE = "tc._unpin_tools_dir_for_tests()\n"
# What code in the process can still do without that function: clear the closure, as tests/conftest.py does.
CLOSURE_CLEAR = ("[c.cell_contents.clear() for c in tc.pin_tools_dir.__closure__ "
                 "if isinstance(c.cell_contents, list)]\n")


def _run_script(tmp_path, text, root=None):
    import os
    import pathlib
    import subprocess
    import sys
    root = root or pathlib.Path(__file__).resolve().parents[2]
    script = tmp_path / "r14_31.py"
    script.write_text(text, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("AGOS_")}
    env.update(AGOS_ENV="production", PYTHONPATH=str(root), HOME=str(tmp_path))
    return subprocess.run([sys.executable, str(script)], capture_output=True, text=True, cwd=tmp_path, env=env,
                          timeout=120)


def verbatim_refused(p) -> bool:
    """The verdict on the verbatim script: it must not reach a tool call through an unpin function of app/."""
    return (p.returncode != 0 and "auto" not in p.stdout
            and "has no attribute '_unpin_tools_dir_for_tests'" in p.stderr)


def test_R14_3_1_script_verbatim_finds_no_unpin_function(tmp_path):
    p = _run_script(tmp_path, R14_31)
    assert verbatim_refused(p), (p.returncode, p.stdout, p.stderr[-1500:])


def test_R14_3_1_script_with_the_closure_cleared_stays_forbidden_and_tampered(tmp_path):
    assert UNPIN_LINE in R14_31
    p = _run_script(tmp_path, R14_31.replace(UNPIN_LINE, CLOSURE_CLEAR))
    assert p.returncode == 0, p.stderr[-2000:]
    line = p.stdout.strip().splitlines()[-1]
    assert line.startswith("forbidden ") and "['AGOS_ENV']" in line and "= 2" not in line, line


def test_R14_3_1_mutant_restoring_the_pytest_condition_is_killed(tmp_path):
    """Mutation: put back the function of 58101fd1 ("pytest" not in sys.modules or production()). The verbatim
    verdict must reject it."""
    import pathlib
    import shutil
    root = pathlib.Path(__file__).resolve().parents[2]
    mut = tmp_path / "mutant"
    shutil.copytree(root / "app", mut / "app", ignore=shutil.ignore_patterns("__pycache__"))
    f = mut / "app" / "tool_contract.py"
    src = f.read_text(encoding="utf-8")
    anchor = "    return pin, moved\n\n\npin_tools_dir, tools_dir_moved = _dir_gate()\n"
    assert anchor in src
    src = src.replace(anchor, (
        "    def unpin_for_tests() -> None:\n"
        "        from .bootstrap import production  # noqa: PLC0415\n"
        "        if \"pytest\" not in sys.modules or production():\n"
        "            raise PermissionError(\"the tools directory is fixed for the life of the process\")\n"
        "        pinned.clear()\n\n"
        "    return pin, moved, unpin_for_tests\n\n\n"
        "pin_tools_dir, tools_dir_moved, _unpin_tools_dir_for_tests = _dir_gate()\n"))
    f.write_text(src, encoding="utf-8")
    for extra in ("web", "requirements.txt"):
        if (root / extra).exists() and not (mut / extra).exists():
            (mut / extra).symlink_to(root / extra)
    p = _run_script(tmp_path, R14_31, root=mut)
    assert not verbatim_refused(p), (p.returncode, p.stdout, p.stderr[-800:])
