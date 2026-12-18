"""Vault: per-principal read policy, audit of every access (fail-closed), rotate / revoke / expiry, and secret
masking in receipts, Telegram, model traffic and tool results."""
import json
import os
import time

import pytest
from fastapi.testclient import TestClient

from app import receipts, telegram, tool_contract, vault
from app.main import app
from ops_env import H, setup

VALUE = "sk-live-VALUE-0123456789abcdef"


@pytest.fixture(autouse=True)
def _model_hosts(monkeypatch):
    """The fictitious model hosts these tests talk to (through mock transports) are on the owner's server-side list,
    exactly as a real extra provider would be (app/llm.py model_destination)."""
    monkeypatch.setenv("MODEL_EGRESS_HOSTS", "example.invalid")



@pytest.fixture
def env(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    return tmp_path


def _audit_lines(env):
    p = env / "v" / "vault_audit.jsonl"
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


def test_read_policy_by_principal_and_every_access_audited(env):
    vault.put("SUPPLIER_API_KEY", VALUE, "owner", service="supplier", readers=["server:mail_otp"])
    assert vault.access("SUPPLIER_API_KEY", "server:mail_otp", "check") == VALUE
    assert vault.access("SUPPLIER_API_KEY", "owner", "reveal") == VALUE
    with pytest.raises(vault.VaultError, match="forbidden"):
        vault.access("SUPPLIER_API_KEY", "role:researcher", "agent wants it")
    with pytest.raises(vault.VaultError, match="bad_principal"):
        vault.access("SUPPLIER_API_KEY", "anyone", "x")
    log = _audit_lines(env)
    reads = [e for e in log if e["name"] == "SUPPLIER_API_KEY" and e["action"].startswith("read")]
    assert [(e["actor"], e["action"]) for e in reads] == [("server:mail_otp", "read"), ("owner", "read"),
                                                          ("role:researcher", "read_refused")]
    assert reads[-1]["reason"] == "forbidden"
    raw = (env / "v" / "vault_audit.jsonl").read_text() + (env / "v" / "vault.json").read_text()
    assert VALUE not in raw  # neither the audit nor the store holds the value in clear


def test_audit_unwritable_fails_closed(env, monkeypatch):
    vault.put("SUPPLIER_API_KEY", VALUE, "owner")
    os.makedirs(env / "blocked", exist_ok=True)
    monkeypatch.setenv("AGOS_VAULT_AUDIT_PATH", str(env / "blocked"))  # a directory: every append fails
    with pytest.raises(vault.VaultError, match="audit_unavailable"):
        vault.access("SUPPLIER_API_KEY", "owner", "reveal")  # no audit, no value
    with pytest.raises(vault.VaultError, match="audit_unavailable"):
        vault.put("OTHER_KEY", "another-value-123", "owner")  # no audit, no change
    monkeypatch.setenv("AGOS_VAULT_AUDIT_PATH", str(env / "v" / "vault_audit.jsonl"))
    assert vault.read("OTHER_KEY", "owner", "test") is None


def test_rotate_revoke_expiry(env):
    vault.put("SUPPLIER_API_KEY", VALUE, "owner")
    d = vault.rotate("SUPPLIER_API_KEY", VALUE + "-v2", "owner")
    assert d["version"] == 2 and vault.read("SUPPLIER_API_KEY", "owner", "test") == VALUE + "-v2"
    with pytest.raises(vault.VaultError, match="same_value"):
        vault.rotate("SUPPLIER_API_KEY", VALUE + "-v2", "owner")
    assert vault.revoke("SUPPLIER_API_KEY", "owner", "leaked") is True
    assert vault.read("SUPPLIER_API_KEY", "owner", "test") is None
    with pytest.raises(vault.VaultError, match="revoked"):
        vault.access("SUPPLIER_API_KEY", "owner", "x")
    stored = json.loads((env / "v" / "vault.json").read_text())["secrets"]["SUPPLIER_API_KEY"]
    assert "ct" not in stored and stored["status"] == "revoked"  # tombstone: no ciphertext left
    vault.put("SHORT_LIVED", "short-lived-value-1", "owner", expires=int(time.time()) + 60)
    assert [e["name"] for e in vault.expiring(3600)] == ["SHORT_LIVED"]
    vault.set_policy("SHORT_LIVED", "owner", expires=int(time.time()) + 1)
    time.sleep(1.2)
    assert vault.read("SHORT_LIVED", "owner", "test") is None
    with pytest.raises(vault.VaultError, match="expired"):
        vault.access("SHORT_LIVED", "owner", "x")


def test_admin_rotate_revoke_policy_never_echo(env):
    c = TestClient(app)
    assert c.put("/api/admin/secrets/SUPPLIER_API_KEY", json={"value": VALUE}, headers=H).status_code == 200
    r = c.post("/api/admin/secrets/SUPPLIER_API_KEY/rotate", json={"value": VALUE + "-v2"}, headers=H)
    assert r.status_code == 200 and VALUE not in r.text and r.json()["secret"]["version"] == 2
    r = c.put("/api/admin/secrets/SUPPLIER_API_KEY/policy", json={"readers": ["server:mail_otp"]}, headers=H)
    assert r.status_code == 200 and r.json()["secret"]["readers"] == ["server:mail_otp"]
    assert c.put("/api/admin/secrets/SUPPLIER_API_KEY/policy", json={"readers": ["everyone"]},
                 headers=H).status_code == 400
    r = c.post("/api/admin/secrets/SUPPLIER_API_KEY/revoke", json={"reason": "test"}, headers=H)
    assert r.status_code == 200 and r.json()["secret"]["status"] == "revoked"
    log = c.get("/api/admin/vault/access-log", headers=H)
    assert log.status_code == 200 and VALUE not in log.text
    assert {"rotate", "policy", "revoke"} <= {e["action"] for e in log.json()["log"]}
    assert c.post("/api/admin/secrets/SUPPLIER_API_KEY/rotate", json={"value": "x" * 10}).status_code == 401


def test_values_masked_in_receipts_telegram_model_and_tool_output(env, monkeypatch):
    vault.put("SUPPLIER_API_KEY", VALUE, "owner")
    vault.read("SUPPLIER_API_KEY", "owner", "test")
    led = receipts.Ledger("r1")
    rec = led.add("tool", "fetch_url", True, input={"url": f"https://x.example/?k={VALUE}"}, output=f"echo {VALUE}")
    assert VALUE not in json.dumps(dict(rec), default=str) and VALUE not in json.dumps(led.export(), default=str)
    assert VALUE not in vault.redact(f"the key is {VALUE}") and "[vault:SUPPLIER_API_KEY]" in vault.redact(VALUE)

    import asyncio

    import httpx

    from app import tg_state
    sent = []

    async def enqueue(idem, owner, chat_id, run_id, method, payload):
        sent.append(json.dumps(payload, ensure_ascii=False))

    async def send_out(key, retry=True):
        return {"ok": True}
    monkeypatch.setattr(tg_state, "enqueue", enqueue)
    monkeypatch.setattr(telegram, "_send_out", send_out)
    monkeypatch.setenv("AGOS_OWNER_TELEGRAM_ID", "1")  # F3: a Telegram message goes to the owner's chat only
    asyncio.run(telegram.send(1, f"leaked? {VALUE}"))
    assert sent and all(VALUE not in x for x in sent) and "[vault:SUPPLIER_API_KEY]" in sent[0]

    from app import llm as L
    seen = []

    def handler(req):
        seen.append(req.content.decode())
        return httpx.Response(200, json={"choices": [{"message": {"content": f"the key is {VALUE}"}}]})

    async def go():
        c = L.LLM(L.LLMConfig("free", "https://example.invalid", "m", None, concurrency=1))
        c._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            return await c.chat([{"role": "user", "content": f"use {VALUE} please"}])
        finally:
            await c.close()
    out = asyncio.run(go())
    assert seen and VALUE not in seen[0] and VALUE not in out  # neither sent to the provider nor returned

    from app import tool_registry
    spec = tool_registry.get("calculate")

    async def leaky(s, a):
        return f"result {VALUE}"
    res = asyncio.run(tool_contract.run(spec, {"program": "1+1"}, leaky))
    assert VALUE not in res


def test_notice_with_credential_link_refused(env):
    from ops_env import REAL_NOTIFY
    assert REAL_NOTIFY("open https://x.example/cb?access_token=abc", "i1") is False
    assert REAL_NOTIFY("open https://x.example/cb?code=abc", "i2") is False


# ------------------------------------------------------------------ no read outside access()/read()
def _app_files():
    root = os.path.join(os.path.dirname(__file__), "..", "app")
    for d, _, fs in os.walk(root):
        for f in fs:
            if f.endswith(".py"):
                yield os.path.join(d, f)


def test_there_is_no_unchecked_read_path():
    """Decryption is private: no public get(), and no module but app/vault.py touches _decrypt, the ciphertext
    store, or a vault function other than the checked ones. Static (AST) and runtime."""
    import ast
    assert not hasattr(vault, "get")
    allowed = {"access", "read", "exists", "put", "rotate", "revoke", "delete", "set_policy", "describe", "listing",
               "audit", "access_log", "status", "expiring", "configured", "fingerprint", "path", "subkey", "subkeys", "redact",
               "readers_of", "remember", "VaultError", "MAX_VALUE", "KNOWN", "PRINCIPAL",
               # maintenance (app/key_migration.py only): re-encrypt in place, audited, return counts, never values
               # (tests/test_key_authority.py::test_maintenance_paths_return_no_values)
               "migrate_to_envelope", "rewrap_all",
               # read-only key inventory (app/key_migration.py only): classifies entries, returns counts and names
               "inventory", "file_mark",
               # rollback anchor (app/anchor.py CLI only, ADR-0002): seal now / the owner's explicit acceptance of
               # a restore; audited, return the anchor head or a receipt, never a value
               "anchor_init", "accept_restore"}
    for p in _app_files():
        if p.endswith(os.path.join("app", "vault.py")):
            src = open(p, encoding="utf-8").read()
            tree = ast.parse(src)
            callers = {f.name for f in ast.walk(tree) if isinstance(f, ast.FunctionDef)
                       and any(isinstance(n, ast.Call) and getattr(n.func, "id", "") == "_decrypt" for n in ast.walk(f))}
            assert callers == {"access"}, callers  # read() goes through access()
            continue
        tree = ast.parse(open(p, encoding="utf-8").read())
        for n in ast.walk(tree):
            if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id in ("vault", "_vault"):
                assert n.attr in allowed, f"{p}: vault.{n.attr}"
            if isinstance(n, ast.ImportFrom) and (n.module or "").endswith("vault"):
                assert all(a.name in allowed for a in n.names), f"{p}: from vault import {[a.name for a in n.names]}"
        parent = {c: n for n in ast.walk(tree) for c in ast.iter_child_nodes(n)}
        for n in ast.walk(tree):  # the vault file's location is used only for its directory, never opened
            is_path = (isinstance(n, ast.Call) and getattr(n.func, "attr", "") == "path"
                       and getattr(n.func.value, "id", "") == "vault")
            is_env = (isinstance(n, ast.Call) and getattr(n.func, "attr", "") == "get" and n.args
                      and isinstance(n.args[0], ast.Constant) and n.args[0].value == "AGOS_VAULT_PATH")
            if is_path or is_env:
                up = parent.get(n)
                assert isinstance(up, ast.Call) and getattr(up.func, "attr", "") == "dirname", f"{p}:{n.lineno}"


def test_system_secret_readable_only_by_its_component(env):
    vault.put("GOOGLE_REFRESH_TOKEN", "1//refresh-value-xyz", "oauth")
    assert vault.access("GOOGLE_REFRESH_TOKEN", "server:google", "refresh") == "1//refresh-value-xyz"
    for who in ("server:telegram", "server:providers", "server:mcp", "role:researcher", "server:accounts"):
        with pytest.raises(vault.VaultError, match="forbidden"):
            vault.read("GOOGLE_REFRESH_TOKEN", who, "not mine")  # read() still raises on a refusal
    log = [e for e in _audit_lines(env) if e["name"] == "GOOGLE_REFRESH_TOKEN" and e["action"].startswith("read")]
    assert [e["action"] for e in log] == ["read"] + ["read_refused"] * 5
    assert vault.describe("GOOGLE_REFRESH_TOKEN")["effective_readers"] == ["server:google"]
    assert vault.exists("GOOGLE_REFRESH_TOKEN") and len(_audit_lines(env)) == len(_audit_lines(env))


def test_revoke_cannot_complete_while_a_read_is_between_check_and_decrypt(env, monkeypatch):
    """A read that has passed the policy check and written its audit entry is paused; revoke() runs meanwhile.
    revoke() must wait for the read to finish (the read is ordered before it), and once revoke() has returned no
    read can decrypt. Without one lock around check + decrypt, revoke() would finish first and the paused read
    would still decrypt the old ciphertext afterwards."""
    import threading

    vault.put("SUPPLIER_API_KEY", VALUE, "owner", readers=["role:researcher"])
    checked, release = threading.Event(), threading.Event()
    real_audit = vault._append_audit
    order = []

    def audit(entry):
        real_audit(entry)
        if entry.get("action") == "read" and entry.get("actor") == "role:researcher" and not checked.is_set():
            checked.set()
            release.wait(10)  # the reader holds here: policy checked, audit written, not yet decrypted

    monkeypatch.setattr(vault, "_append_audit", audit)
    got = {}

    def reader():
        got["value"] = vault.access("SUPPLIER_API_KEY", "role:researcher", "race")
        order.append("read_done")

    def revoker():
        vault.revoke("SUPPLIER_API_KEY", "owner", "race")
        order.append("revoke_done")

    t1 = threading.Thread(target=reader)
    t1.start()
    assert checked.wait(10)
    t2 = threading.Thread(target=revoker)
    t2.start()
    t2.join(0.5)
    assert t2.is_alive() and order == []  # revoke() waits for the read in progress
    release.set()
    t1.join(10)
    t2.join(10)
    assert order == ["read_done", "revoke_done"] and got["value"] == VALUE
    with pytest.raises(vault.VaultError, match="revoked"):
        vault.access("SUPPLIER_API_KEY", "role:researcher", "after revoke")
    assert vault.read("SUPPLIER_API_KEY", "owner", "after revoke") is None


def test_the_vault_lock_holds_across_processes(env):
    """The lock is also a flock on <vault>.lock: a revoke from another process waits for a read in progress here,
    and a read here after that revoke returned is refused."""
    import os
    import subprocess
    import sys
    import time

    vault.put("SUPPLIER_API_KEY", VALUE, "owner")
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    script = ("import sys\nfrom app import vault\nprint('start', flush=True)\n"
              "print(vault.revoke('SUPPLIER_API_KEY', 'owner', 'other process'), flush=True)\n")
    with vault._locked():  # what access() holds from its check to its decryption
        p = subprocess.Popen([sys.executable, "-c", script], cwd=root, env={**os.environ, "PYTHONPATH": root},
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        assert p.stdout.readline().strip() == "start"
        time.sleep(0.7)
        assert p.poll() is None  # blocked on the flock
        assert vault.access("SUPPLIER_API_KEY", "owner", "inside the lock") == VALUE
    out, err = p.communicate(timeout=30)
    assert out.strip() == "True", err[-400:]
    assert vault.read("SUPPLIER_API_KEY", "owner", "after the other process revoked") is None
