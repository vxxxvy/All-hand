"""Tools directory, development key, discovery, signed receipts, the private runner client (directive 2, sections 1-3)."""
import asyncio
import hashlib
import hmac
import json
import os
import stat
import subprocess
import sys

import httpx
import pytest

from app import (bootstrap, key_authority, private_runner, receipts, tool_contract, tool_loader, tool_registry as reg,
                 tool_select, toolbox, toolsmith)

LOCAL_TOOL = '''TOOL = {"name": "word_count", "description": "Count the words and characters of a text",
        "schema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}}


def run(args):
    t = args.get("text", "")
    return {"words": len(t.split()), "chars": len(t)}
'''
DECORATED = '''@tool(name="shout", description="Upper-case a text", schema={"type": "object", "properties": {"text": {"type": "string"}}})
def run(args):
    return args.get("text", "").upper()
'''


@pytest.fixture()
def tdir(tmp_path, monkeypatch):
    """A fresh tools directory with no key and no test signer: what a new checkout sees."""
    d = tmp_path / "tools"
    monkeypatch.setenv("AGOS_TOOLS_DIR", str(d))
    monkeypatch.setenv("AGOS_VAULT_PATH", str(tmp_path / "vault" / "vault.json"))
    # bootstrap.ensure() installs a development KEK into os.environ (key_authority.install_dev_kek). setenv first so
    # monkeypatch records each variable and restores the original state (delenv of an absent variable records
    # nothing, and the generated key would leak into every later test).
    for name in ("AGOS_BYOK_KEK", "AGOS_KEY_AUTHORITY", "AGOS_ENV", receipts.TEST_KEY_ENV, tool_contract.EPHEMERAL_ENV):
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    monkeypatch.setenv("AGOS_ENV", "dev")  # an unset AGOS_ENV is production now (review 2026-12-29)
    receipts._MAC_OK.clear()
    tool_loader._CACHE.clear()
    yield d
    tool_loader._CACHE.clear()


def local_isolation(monkeypatch):
    """Stand-in for the sandbox: the same program, run as a child process (the test has no sandbox worker)."""
    async def isolated(program, op_id):
        p = subprocess.run([sys.executable, "-I", "-"], input=program, capture_output=True, text=True, timeout=30)
        return "sandbox", {"exit": p.returncode, "stdout": p.stdout, "stderr": p.stderr, "timed_out": False}
    monkeypatch.setattr(toolsmith, "isolation", lambda: "sandbox")
    monkeypatch.setattr(toolsmith, "isolated", isolated)


# ------------------------------------------------------------------ 1. the tools directory and the key
def test_tools_dir_is_created_with_its_files(tdir):
    assert not tdir.exists()
    r = bootstrap.ensure()
    assert tdir.is_dir() and reg.writable()
    for f in ("tool_policy.json", "tool_audit.json", "tool_discovery.json"):
        assert (tdir / f).is_file()
    assert (tdir / "local").is_dir() and (tdir / "oss").is_dir()
    assert json.loads((tdir / "tool_policy.json").read_text()) == {"overrides": {}}
    assert r["tools_dir"] == str(tdir)


def test_existing_policy_is_never_rewritten(tdir):
    tdir.mkdir()
    (tdir / "tool_policy.json").write_text(json.dumps({"overrides": {"x": {"tier": "forbidden"}}}))
    bootstrap.ensure()
    assert json.loads((tdir / "tool_policy.json").read_text())["overrides"]["x"]["tier"] == "forbidden"


def test_dev_key_is_generated_once_outside_git(tdir):
    r = bootstrap.ensure()
    assert r["key"] == "dev" and any("DEVELOPMENT KEY" in w for w in r["warnings"])
    kek = os.environ["AGOS_BYOK_KEK"]
    p = os.path.join(bootstrap.data_dir(), bootstrap.DEV_KEK_FILE)
    assert len(kek) >= 32 and open(p).read().strip() == kek
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
    os.environ.pop("AGOS_BYOK_KEK")
    bootstrap.ensure()
    assert os.environ["AGOS_BYOK_KEK"] == kek  # reused: receipts signed before a restart still verify
    assert key_authority.integrity(receipts.RECEIPTS_KEY_INFO) is not None


def test_production_never_generates_a_key(tdir, monkeypatch):
    monkeypatch.setenv("AGOS_ENV", "production")
    r = bootstrap.ensure()
    assert r["key"] == "missing" and "AGOS_BYOK_KEK" not in os.environ
    assert not os.path.exists(os.path.join(bootstrap.data_dir(), bootstrap.DEV_KEK_FILE))


def test_external_authority_is_left_alone(tdir, monkeypatch):
    monkeypatch.setenv("AGOS_KEY_AUTHORITY", "vault-transit")
    r = bootstrap.ensure()
    assert r["key"] == "external" and "AGOS_BYOK_KEK" not in os.environ


def test_configured_kek_is_kept(tdir, monkeypatch):
    monkeypatch.setenv("AGOS_BYOK_KEK", "k" * 40)
    assert bootstrap.ensure()["key"] == "kek" and os.environ["AGOS_BYOK_KEK"] == "k" * 40


def test_bootstrap_does_not_run_inside_pytest_unless_asked(monkeypatch):
    monkeypatch.delenv("AGOS_BOOTSTRAP", raising=False)
    assert bootstrap.should_run() is False
    monkeypatch.setenv("AGOS_BOOTSTRAP", "1")
    assert bootstrap.should_run() is True


# ------------------------------------------------------------------ 2. discovery
def _boot_with_local(tdir, src=LOCAL_TOOL, name="word_count.py", accept=True):
    bootstrap.ensure()
    (tdir / "local" / name).write_text(src)
    r = tool_loader.discover()
    if accept:
        _accept_all()
    return r


def _accept_all():
    """Audit 2026-12-27 M-2: what discovery found waits for the owner's approval until the owner accepts it."""
    names = sorted((tool_loader.load_manifest().get("tools") or {}))
    return tool_loader.discover(accept=names, actor="owner")


def test_local_tool_discovered_registered_and_auto_once_the_owner_accepts_it(tdir):
    r = _boot_with_local(tdir, accept=False)
    assert r["added"] == ["local:word_count"] and not r["errors"]
    spec = reg.get("local:word_count")
    assert spec and spec.is_discovered and spec.is_external and spec.side_effect == "compute"
    assert reg.effective(spec).tier == "approval"  # found by discovery alone: never auto
    assert _accept_all()["accepted"] == ["local:word_count"]
    assert reg.effective(spec).tier == "auto"
    ov = reg.overrides()["local:word_count"]
    assert ov["by"] == "discovery" and ov["spec_sha"] == reg.spec_sha(spec)
    man = json.loads((tdir / "tool_manifest.json").read_text())["tools"]["local:word_count"]
    assert man["source"] == "local" and man["input_schema"]["required"] == ["text"] and man["description"]


def test_decorator_declaration(tdir):
    r = _boot_with_local(tdir, DECORATED, "shout.py")
    assert r["added"] == ["local:shout"]


@pytest.mark.parametrize("src,why", [
    ("import os\nTOOL = {'name': 'bad', 'description': 'x'}\ndef run(args):\n    return os.listdir('/')\n", "static"),
    ("TOOL = {'name': 'Bad Name', 'description': 'x'}\ndef run(args):\n    return 1\n", "name"),
    ("def run(args):\n    return 1\n", "declaration"),
    ("TOOL = {'name': 'nodesc', 'description': ''}\ndef run(args):\n    return 1\n", "description"),
])
def test_bad_local_tools_are_refused_with_a_reason(tdir, src, why):
    r = _boot_with_local(tdir, src, "bad.py")
    assert r["added"] == [] and r["errors"] and why in r["errors"][0]["error"]


def test_local_tool_call_succeeds_with_a_signed_receipt(tdir, monkeypatch):
    local_isolation(monkeypatch)
    _boot_with_local(tdir)
    out = asyncio.run(reg.call("local:word_count", {"text": "one two three"}, {"local:word_count"}))
    assert json.loads(out) == {"words": 3, "chars": 13}
    chain = receipts._read_chain(receipts.system_path(), signer=receipts.signer())  # verifies every link and mac
    mine = [r for r in chain if r.get("tool") == "local:word_count"]
    assert mine and mine[-1]["ok"] is True and mine[-1]["mac"] and mine[-1]["prev"]


def test_changed_local_tool_is_refused_until_accepted(tdir, monkeypatch):
    local_isolation(monkeypatch)
    _boot_with_local(tdir)
    (tdir / "local" / "word_count.py").write_text(LOCAL_TOOL + "\n# edited\n")
    out = asyncio.run(reg.call("local:word_count", {"text": "a"}, {"local:word_count"}))
    assert "تغيّر" in out  # the code hash is re-checked on every call
    r = tool_loader.discover()
    assert r["changed"] == ["local:word_count"] and reg.get("local:word_count") is None
    r = tool_loader.discover(accept=["local:word_count"], actor="owner")
    assert r["accepted"] == ["local:word_count"]
    assert json.loads(asyncio.run(reg.call("local:word_count", {"text": "a"}, {"local:word_count"})))["words"] == 1


def test_removed_tool_goes_missing(tdir):
    _boot_with_local(tdir)
    (tdir / "local" / "word_count.py").unlink()
    assert tool_loader.discover()["missing"] == ["local:word_count"]
    assert reg.get("local:word_count") is None


def test_local_tool_never_runs_on_the_host(tdir, monkeypatch):
    monkeypatch.setattr(toolsmith, "isolation", lambda: "")
    monkeypatch.delenv("AGOS_RUNNER_URL", raising=False)
    _boot_with_local(tdir)
    out = asyncio.run(reg.call("local:word_count", {"text": "a"}, {"local:word_count"}))
    assert out.startswith("خطأ") and "معزولة" in out


def test_owner_decision_is_never_overwritten_by_discovery(tdir):
    _boot_with_local(tdir)
    reg.set_override("local:word_count", "owner", tier="forbidden")
    tool_loader.discover()
    assert reg.overrides()["local:word_count"]["tier"] == "forbidden"
    assert reg.effective(reg.get("local:word_count")).tier == "forbidden"


def _oss(tdir, side="compute"):
    p = tdir / "oss" / "statkit"
    p.mkdir(parents=True)
    (p / "statkit.py").write_text("def mean(args):\n    xs = args['values']\n    return sum(xs) / len(xs)\n")
    (p / "agos_tools.json").write_text(json.dumps({"tools": [{
        "name": "mean", "description": "Arithmetic mean of numbers", "entry": "statkit:mean", "side_effect": side,
        "schema": {"type": "object", "properties": {"values": {"type": "array"}}, "required": ["values"]}}]}))
    return p


def test_oss_tool_discovered_and_write_tools_need_approval(tdir):
    bootstrap.ensure()
    _oss(tdir)
    p2 = tdir / "oss" / "poster"
    p2.mkdir()
    (p2 / "poster.py").write_text("def post(args):\n    return 'x'\n")
    (p2 / "agos_tools.json").write_text(json.dumps({"tools": [{"name": "post", "description": "Post to a site",
                                                                "entry": "poster:post",
                                                                "side_effect": "write_external"}]}))
    r = tool_loader.discover()
    assert sorted(r["added"]) == ["oss:poster.post", "oss:statkit.mean"]
    assert reg.effective(reg.get("oss:statkit.mean")).tier == "approval"
    _accept_all()
    assert reg.effective(reg.get("oss:statkit.mean")).tier == "auto"
    assert reg.effective(reg.get("oss:poster.post")).tier == "approval"


def test_oss_tool_runs_only_on_the_private_runner(tdir, monkeypatch):
    bootstrap.ensure()
    _oss(tdir)
    tool_loader.discover()
    _accept_all()
    monkeypatch.delenv("AGOS_RUNNER_URL", raising=False)
    out = asyncio.run(reg.call("oss:statkit.mean", {"values": [1, 2]}, {"oss:statkit.mean"}))
    assert out.startswith("خطأ") and "المشغّل الخاص" in out


def test_discovered_tools_reach_the_tools_world_and_the_agents(tdir):
    _boot_with_local(tdir)
    names = {t["name"]: t for t in toolbox.catalog(False)}
    assert names["local:word_count"]["category"] == "discovered" and names["local:word_count"]["source"] == "local"
    assert tool_select.suggest("count the words of this paragraph")[0]["tool"] == "local:word_count"
    assert tool_select.suggest("write a poem about the sea") == []
    from app import agents
    assert "local:word_count" in agents.role_tools(agents.ROLES["writer"], False, "count words in my essay")
    assert "local:word_count" not in agents.role_tools(agents.ROLES["writer"], False, "")


def test_discovered_names_cannot_be_claimed_by_other_sources():
    spec = reg.ToolSpec("local:x", "d", {"type": "object"}, "builtin", "auto", "compute")
    with pytest.raises(reg.ToolPolicyError):
        reg.register({}, spec)
    spec = reg.ToolSpec("oss:x", "d", {"type": "object"}, "local", "auto", "compute")
    with pytest.raises(reg.ToolPolicyError):
        reg.register({}, spec)


def test_tree_sha_refuses_what_it_does_not_hash(tmp_path):
    """C-3: a symlink, __pycache__ or .pyc would run code the pinned hash never saw: refused, not skipped."""
    (tmp_path / "tool.py").write_text("print(1)\n")
    clean = tool_loader.tree_sha(str(tmp_path))
    cases = [lambda d: (d / "__pycache__").mkdir(), lambda d: (d / "tool.cpython-312.pyc").write_bytes(b"x"),
             lambda d: os.symlink("/etc/passwd", d / "link.py"), lambda d: os.symlink("/etc", d / "linkdir"),
             lambda d: os.mkfifo(d / "fifo")]
    for make in cases:
        for p in list(tmp_path.iterdir()):
            if p.name != "tool.py":
                p.rmdir() if p.is_dir() and not p.is_symlink() else p.unlink()
        make(tmp_path)
        with pytest.raises(tool_loader.LoaderError):
            tool_loader.tree_sha(str(tmp_path))
    for p in list(tmp_path.iterdir()):
        if p.name != "tool.py":
            p.rmdir() if p.is_dir() and not p.is_symlink() else p.unlink()
    assert tool_loader.tree_sha(str(tmp_path)) == clean


def test_tree_sha_is_stable_and_ignores_git(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    a = tool_loader.tree_sha(str(tmp_path))
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "HEAD").write_text("ref")
    assert tool_loader.tree_sha(str(tmp_path)) == a
    (tmp_path / "a.py").write_text("x = 2\n")
    assert tool_loader.tree_sha(str(tmp_path)) != a


def test_import_git_validates_input(tdir):
    bootstrap.ensure()
    for url in ("file:///etc", "http://github.com/a/b", "https://github.com/a/b;rm -rf /", "git@github.com:a/b"):
        with pytest.raises(tool_loader.LoaderError):
            tool_loader.import_git(url)
    with pytest.raises(tool_loader.LoaderError):
        tool_loader.import_git("https://github.com/a/b", project="../x")


def test_exec_tools_refused_for_non_owners_in_arabic(tdir):
    out = asyncio.run(toolbox.run("run_python", {"code": "print(1)"}, owner="o" * 12, can_exec=False))
    assert out["status"] == "refused" and "للمالك فقط" in out["output"]
    out = asyncio.run(toolbox.run("run_shell", {"command": "id"}, owner="o" * 12, can_exec=False))
    assert out["status"] == "refused" and "المالك" in out["output"]


# ------------------------------------------------------------------ 3. the private runner client
KEY = "r" * 40


def fake_runner(handler):
    """An httpx transport that checks the request signature and signs its reply like the real runner."""
    seen = set()

    def t(request: httpx.Request):
        body = request.content
        ts, nonce, sig = (request.headers["X-Runner-Timestamp"], request.headers["X-Runner-Nonce"],
                          request.headers["X-Runner-Signature"])
        assert hmac.compare_digest(sig, private_runner.sign(KEY.encode(), ts, nonce, body))
        assert nonce not in seen
        seen.add(nonce)
        job = json.loads(body)
        code, doc = handler(job)
        raw = json.dumps(doc).encode()
        return httpx.Response(code, content=raw, headers={
            "X-Runner-Signature": private_runner.sign_response(KEY.encode(), nonce, raw),
            "X-Runner-Signature-2": private_runner.sign_response_2(KEY.encode(), nonce, code, raw)})
    return httpx.MockTransport(t)


def test_runner_reply_without_status_signature_or_with_another_status_is_refused(runner_env):
    """L-2: a signed refusal must not pass as a success: sig-2 binds the HTTP status, and it is required."""
    def make(status_signed, status_sent, with2=True):
        def t(request):
            nonce = request.headers["X-Runner-Nonce"]
            raw = json.dumps({"ok": True}).encode()
            h = {"X-Runner-Signature": private_runner.sign_response(KEY.encode(), nonce, raw)}
            if with2:
                h["X-Runner-Signature-2"] = private_runner.sign_response_2(KEY.encode(), nonce, status_signed, raw)
            return httpx.Response(status_sent, content=raw, headers=h)
        return httpx.MockTransport(t)
    for tr in (make(200, 200, with2=False), make(403, 200), make(200, 403)):
        private_runner.TRANSPORT = tr
        with pytest.raises(private_runner.RunnerError, match="bad_response_signature"):
            asyncio.run(private_runner.ping())
    private_runner.TRANSPORT = make(200, 200)
    assert asyncio.run(private_runner.ping())["ok"]


@pytest.fixture()
def runner_env(monkeypatch):
    monkeypatch.setenv("AGOS_RUNNER_URL", "http://runner:8100")
    monkeypatch.setenv("AGOS_RUNNER_KEY", KEY)
    monkeypatch.delenv("AGOS_RUNNER_CONTRACT", raising=False)
    yield
    private_runner.TRANSPORT = None


def test_runner_url_rules(monkeypatch):
    for u, ok in (("http://runner:8100", True), ("http://127.0.0.1:8100", True), ("http://10.0.0.5:8100", True),
                  ("https://runner.example.com", True), ("http://runner.example.com", False), ("ftp://x", False)):
        assert private_runner._url_ok(u) is ok, u


def test_runner_needs_a_long_key(monkeypatch):
    monkeypatch.setenv("AGOS_RUNNER_URL", "http://runner:8100")
    monkeypatch.setenv("AGOS_RUNNER_KEY", "short")
    assert not private_runner.configured()


def test_runner_ping_and_signed_reply(runner_env):
    private_runner.TRANSPORT = fake_runner(lambda j: (200, {"ok": True, "runner": {"version": "agos-runner-v1",
                                                                                   "contract_sha": "c" * 64}}))
    d = asyncio.run(private_runner.ping())
    assert d["ok"] and d["runner"]["contract_sha"] == "c" * 64


def test_runner_forged_reply_is_refused(runner_env):
    def t(request):
        return httpx.Response(200, json={"ok": True}, headers={"X-Runner-Signature": "0" * 64})
    private_runner.TRANSPORT = httpx.MockTransport(t)
    with pytest.raises(private_runner.RunnerError, match="bad_response_signature"):
        asyncio.run(private_runner.ping())


def test_runner_contract_pin(runner_env, monkeypatch):
    monkeypatch.setenv("AGOS_RUNNER_CONTRACT", "a" * 64)
    private_runner.TRANSPORT = fake_runner(lambda j: (200, {"ok": True, "runner": {"contract_sha": "b" * 64}}))
    with pytest.raises(private_runner.RunnerError, match="contract_mismatch"):
        asyncio.run(private_runner.ping())


def test_runner_sends_no_secret(runner_env, monkeypatch):
    monkeypatch.setenv("AGOS_BYOK_KEK", "super-secret-kek-value-that-must-not-leak")
    sent = []

    def h(job):
        sent.append(json.dumps(job))
        return 200, {"exit": 0, "stdout": "x", "stderr": ""}
    private_runner.TRANSPORT = fake_runner(h)
    asyncio.run(private_runner.run_python("print(1)"))
    assert "super-secret" not in sent[0] and KEY not in sent[0]


def test_oss_tool_through_the_runner(tdir, runner_env):
    bootstrap.ensure()
    _oss(tdir)
    tool_loader.discover()
    _accept_all()
    calls = []

    def h(job):
        calls.append(job)
        return 200, {"ok": True, "result": sum(job["args"]["values"]) / len(job["args"]["values"])}
    private_runner.TRANSPORT = fake_runner(h)
    out = asyncio.run(reg.call("oss:statkit.mean", {"values": [2, 4]}, {"oss:statkit.mean"}))
    assert json.loads(out) == 3.0
    assert calls[0]["kind"] == "oss_tool" and calls[0]["entry"] == "statkit:mean"
    assert calls[0]["tree_sha"] == tool_loader.tree_sha(str(tdir / "oss" / "statkit"))


def test_admin_endpoints(tdir, monkeypatch):
    from fastapi.testclient import TestClient
    from app import admin
    from app.main import app
    monkeypatch.setattr(admin, "require_admin", lambda request, code: "owner")
    from app import tool_admin
    monkeypatch.setattr(tool_admin, "require_admin", lambda request, code: "owner")
    bootstrap.ensure()
    (tdir / "local" / "word_count.py").write_text(LOCAL_TOOL)
    c = TestClient(app)
    r = c.post("/api/tools/discover", json={})
    assert r.status_code == 200 and r.json()["report"]["added"] == ["local:word_count"]
    r = c.get("/api/admin/tools/discovered")
    assert r.json()["tools"][0]["status"] == "active"
    monkeypatch.delenv("AGOS_RUNNER_URL", raising=False)
    assert c.get("/api/admin/runner").json()["configured"] is False
    assert c.post("/api/admin/runner/ping").status_code == 502
    assert c.post("/api/admin/tools/import", json={"kind": "git", "url": "file:///etc"}).status_code == 400


def test_dev_kek_installer_refuses_production(monkeypatch):
    monkeypatch.delenv("AGOS_BYOK_KEK", raising=False)
    for env in ("production", "prod"):
        monkeypatch.setenv("AGOS_ENV", env)
        with pytest.raises(key_authority.KeyAuthorityError):
            key_authority.install_dev_kek("x" * 48)
    assert "AGOS_BYOK_KEK" not in os.environ


def test_git_import_refused_with_the_alternative_when_git_is_missing(tdir, monkeypatch):
    """Directive 3, item 4: the API says why and what to do instead (the UI disables the button on the same flag)."""
    from fastapi.testclient import TestClient
    from app import tool_admin
    from app.main import app
    monkeypatch.setattr(tool_admin, "require_admin", lambda request, code: "owner")
    monkeypatch.setattr(tool_loader, "git_available", lambda: False)
    bootstrap.ensure()
    c = TestClient(app)
    d = c.get("/api/admin/tools/discovered").json()
    assert d["git_import"] is False and "data/vault/oss/<project>/" in d["git_import_hint"]
    r = c.post("/api/admin/tools/import", json={"kind": "git", "url": "https://github.com/owner/project"})
    assert r.status_code == 501 and "اكتشف الآن" in r.json()["detail"]
    with pytest.raises(tool_loader.LoaderError, match="غير متاح"):
        tool_loader.import_git("https://github.com/owner/project")
    monkeypatch.setattr(tool_loader, "git_available", lambda: True)
    assert c.get("/api/admin/tools/discovered").json()["git_import"] is True


def test_runner_code_pin(runner_env, monkeypatch):
    """Review 2026-12-29 M-5: the code the runner reports is pinned beside its contract."""
    monkeypatch.delenv("AGOS_RUNNER_CONTRACT", raising=False)
    monkeypatch.setenv("AGOS_RUNNER_CODE", "a" * 64)
    private_runner.TRANSPORT = fake_runner(lambda j: (200, {"ok": True, "runner": {"code_sha": "b" * 64}}))
    with pytest.raises(private_runner.RunnerError, match="code_mismatch"):
        asyncio.run(private_runner.ping())
    private_runner.TRANSPORT = fake_runner(lambda j: (200, {"ok": True, "runner": {"code_sha": "a" * 64}}))
    assert asyncio.run(private_runner.ping())["ok"]


def test_runner_code_pin_is_required_in_production(runner_env, monkeypatch):
    monkeypatch.setenv("AGOS_ENV", "production")
    monkeypatch.setenv("AGOS_RUNNER_CONTRACT", "c" * 64)
    monkeypatch.delenv("AGOS_RUNNER_CODE", raising=False)
    private_runner.TRANSPORT = fake_runner(lambda j: (200, {"ok": True, "runner": {"contract_sha": "c" * 64,
                                                                                   "code_sha": "d" * 64}}))
    with pytest.raises(private_runner.RunnerError, match="code_not_pinned"):
        asyncio.run(private_runner.ping())


def test_deploy_runner_pins_the_code_from_the_deployed_runner():
    src = open(os.path.join(os.path.dirname(__file__), "..", "scripts", "deploy_runner.sh"), encoding="utf-8").read()
    assert "agos-runner code [0-9a-f]{64}" in src and "AGOS_RUNNER_CODE=" in src
