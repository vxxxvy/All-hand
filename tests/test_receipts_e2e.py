"""F2, end to end: a full Orchestrator run whose receipts cannot be persisted is never "done".

The run's durable journal (app/receipts.py RunJournal) refuses one kind of receipt:
- the agent's evidence receipt (kind `tool`, written by app/agents.py after a tool ran), or
- the deliverable receipt (kind `deliverable`, written by Orchestrator.deliver).
In both cases the run must end failed (never done or partial-as-success), the task that lost its evidence must not be
done, the owner sees a clear reason, and the saved run state (persist) is that failed state.
"""
from __future__ import annotations

import json

import pytest

from app import receipts, store
from app.llm import Usage, extract_json
from app.orchestrator import Orchestrator, Run


class FakeLLM:
    """Plans one analyst task; the agent calls `calculate` once, then answers."""

    def __init__(self):
        self.usage = Usage()

    async def chat(self, messages, *a, **k):
        sys = messages[0]["content"]
        if sys.startswith("أنت المنسق الرئيسي"):
            return json.dumps({"simple": True, "summary": "s", "tasks": [
                {"id": "a", "title": "حساب", "role": "analyst", "instructions": "احسب 2+2", "acceptance": "ok",
                 "depends_on": []}]})
        if sys.startswith("أنت مدقق"):
            return json.dumps({"pass": True, "score": 9, "issues": []})
        if sys.startswith("أنت المنسق. اجمع"):
            return "الجواب 4"
        if len(messages) > 1 and str(messages[1].get("content", "")).startswith("المهمة:") and len(messages) == 2:
            return json.dumps({"action": "tool", "tool": "calculate", "input": {"program": "x = 2 + 2"},
                               "why": "الحساب"})
        return json.dumps({"action": "final", "output": "الناتج 4"})

    async def chat_json(self, messages, *a, **k):
        return extract_json(await self.chat(messages))


@pytest.fixture
def data(tmp_path, monkeypatch):
    d = tmp_path / "data"
    d.mkdir()
    monkeypatch.setenv("AGOS_VAULT_PATH", str(d / "vault.json"))
    monkeypatch.setenv("AGOS_EFFECTS_PATH", str(d / "run_effects.sqlite3"))
    monkeypatch.setattr(store, "URL", "")
    monkeypatch.setattr(store, "KEY", "")
    monkeypatch.delenv(receipts.TEST_AUTO_LEDGER_ENV, raising=False)
    return d


def refuse_kind(monkeypatch, kind):
    real = receipts.RunJournal.append
    refused = []

    def append(self, rec):
        if rec.get("kind") == kind:
            refused.append(rec["seq"])
            raise OSError("disk full")
        return real(self, rec)
    monkeypatch.setattr(receipts.RunJournal, "append", append)
    return refused


async def run_once():
    run = Run(goal="احسب 2+2", llm_public={}, clarify=False)
    saved = []

    async def persist(*a, **k):
        saved.append(json.loads(json.dumps(run.full(), default=str)))
        return True
    orch = Orchestrator(run, FakeLLM(), persist=persist)
    assert orch.ledger.durable  # the run's ledger is backed by its journal on the data directory
    await orch.execute()
    return run, saved


async def test_control_the_same_run_is_done_when_every_receipt_is_kept(data):
    run, saved = await run_once()
    assert run.status == "done", (run.status, run.error, [e.get("type") for e in run.events])
    kinds = [r["kind"] for r in receipts.RunJournal(run.id).load()]
    assert "tool" in kinds and "deliverable" in kinds and "tool_call" in kinds
    assert saved[-1]["status"] == "done"


@pytest.mark.parametrize("kind", ["tool", "deliverable"])
async def test_a_receipt_not_persisted_ends_the_run_failed_with_the_reason_saved(data, monkeypatch, kind):
    refused = refuse_kind(monkeypatch, kind)
    run, saved = await run_once()
    assert refused  # the receipt was attempted and refused by the durable store
    assert run.status == "failed", (run.status, run.error)
    issues = run.verdict.get("issues") or []
    assert any("لم يُحفظ إيصال" in i for i in issues), issues  # the owner sees why
    assert run.verdict.get("pass") is False and run.verdict.get("receipts_not_persisted")
    assert not run.deliverable and not any(f.get("verified") for f in run.files)  # nothing delivered as verified
    if kind == "tool":  # the task whose evidence was lost is not done
        assert run.tasks["a"]["status"] == "failed"
    assert any(e.get("type") == "receipts_not_persisted" for e in run.events)
    last = saved[-1]  # the state stored for the run is the failed one, with its reason
    assert last["status"] == "failed" and any("لم يُحفظ إيصال" in i for i in last["verdict"]["issues"])
    disk = receipts.RunJournal(run.id).load()  # the journal stays a valid chain, without the refused receipt
    assert all(r["kind"] != kind for r in disk)
