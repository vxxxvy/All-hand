"""The new capabilities as permanent registry tools behind the Orchestrator's one gate; the operations journal:
evidence-gated success, at-most-once steps across restarts, tamper-evident receipts; the periodic sweep; the
Telegram notice guard."""
import json
import sqlite3
import time

import pytest

from app import agents, operations, telegram, tool_contract, tool_registry, vault
from ops_env import REAL_NOTIFY, run, setup

NEW = {"browser_handoff": ("read", "auto"), "account_register": ("write_external", "approval"),
       "toolsmith": ("compute", "approval")}


@pytest.fixture
def env(tmp_path, monkeypatch):
    return setup(tmp_path, monkeypatch)


def test_new_tools_are_registered_with_full_contracts(env):
    for name, (side, tier) in NEW.items():
        spec = tool_registry.get(name)
        assert spec is not None, name
        d = tool_registry.describe(name)
        assert d["risk"] and d["contract"], name
        assert spec.side_effect == side and tool_registry.effective(spec).tier == tier, name
        assert name in tool_contract.BUILTIN, name
    assert {"browser_handoff", "account_register"} <= set(agents.ROLES["researcher"].tools)
    assert "toolsmith" in agents.ROLES["analyst"].tools and "toolsmith" not in agents.ROLES["coder"].tools


def test_calls_go_through_the_gate_and_are_logged(env):
    # a role without the tool is refused and the refusal is logged
    out = run(tool_registry.call("account_register", {"service": "shop.example"}, {"web_search"}))
    assert out.startswith("خطأ")
    # bad input refused by the contract before the tool runs
    out = run(tool_registry.call("browser_handoff", {"url": "https://shop.example/", "reason": "bypass"},
                                 {"browser_handoff"}))
    assert out.startswith("خطأ")
    log = tool_contract.usage(50)
    assert any(e["tool"] == "account_register" and e["status"] == "refused" for e in log)
    assert any(e["tool"] == "browser_handoff" for e in log)


def test_success_needs_evidence_and_transitions_are_closed(env):
    op = operations.create("handoff", "t", {"x": 1})
    with pytest.raises(operations.OpError, match="bad_transition"):
        operations.transition(op["id"], "resumed")
    operations.transition(op["id"], "waiting_owner")
    operations.transition(op["id"], "owner_done")
    with pytest.raises(operations.OpError, match="no_evidence"):  # no receipt, no claim
        operations.transition(op["id"], "resumed")
    operations.transition(op["id"], "resumed", evidence={"check": "session_captured", "ok": True})
    assert operations.verify(op["id"]) == (True, None)


def test_steps_run_at_most_once_across_a_restart(env):
    op = operations.create("registration", "t", {})
    n = []

    async def effect():
        n.append(1)
        return {"made": len(n)}

    a = run(operations.step(op["id"], "create", effect))
    operations.reset()  # a new process
    b = run(operations.step(op["id"], "create", effect))
    assert a == {"replayed": False, "result": {"made": 1}} and b == {"replayed": True, "result": {"made": 1}}
    assert n == [1]

    async def crash():
        n.append(2)
        raise RuntimeError("connection dropped mid-call")

    with pytest.raises(RuntimeError):
        run(operations.step(op["id"], "send", crash))
    operations.reset()
    with pytest.raises(operations.OpError, match="in_doubt"):  # unknown whether it happened: never repeated
        run(operations.step(op["id"], "send", effect))
    assert n == [1, 2]

    async def nothing_happened():
        n.append(3)
        raise operations.OpStepFailed("refused before sending")

    with pytest.raises(operations.OpStepFailed):
        run(operations.step(op["id"], "retryable", nothing_happened))
    assert run(operations.step(op["id"], "retryable", effect))["replayed"] is False  # certain failure may retry


def test_receipts_are_tamper_evident(env):
    op = operations.create("toolsmith", "t", {})
    operations.receipt(op["id"], "a", True, facts={"n": 1})
    operations.receipt(op["id"], "b", True, facts={"n": 2})
    assert operations.verify(op["id"])[0] is True
    db = sqlite3.connect(operations.path())
    recs = json.loads(db.execute("select receipts from ops where id = ?", (op["id"],)).fetchone()[0])
    blob = json.dumps(recs)
    assert '"n": 1' in blob
    db.execute("update ops set receipts = ? where id = ?", (blob.replace('"n": 1', '"n": 9'), op["id"]))
    db.commit()
    db.close()
    operations.reset()
    ok, at = operations.verify(op["id"])
    assert ok is False and at is not None


def test_sweep_expires_and_notifies_once(env):
    _, notes = env
    vault.put("SHORT_LIVED_KEY", "value-for-test-0001", "owner", expires=int(time.time()) + 3600)
    h = operations.create("handoff", "t", {"expires": int(time.time()) - 5})
    operations.transition(h["id"], "waiting_owner")
    out = run(operations.sweep_all())
    assert out["errors"] == [] and out["handoffs"] >= 1 and operations.get(h["id"])["status"] == "expired"
    assert any("SHORT_LIVED_KEY" in n["text"] for n in notes)
    assert not any("value-for-test-0001" in n["text"] for n in notes)


def test_notice_guard_refuses_links_with_credentials(monkeypatch):
    sent = []

    async def fake(text, **kw):
        sent.append(text)

    monkeypatch.setattr(telegram, "notify_owner", fake, raising=False)
    assert REAL_NOTIFY("open https://x.example/h?token=abc", idem="t1") is False
    assert REAL_NOTIFY("open https://x.example/h?code=123456", idem="t2") is False
    assert sent == []
