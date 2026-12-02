"""Replay safety of external actions across a resume (app/effects.py, app/tool_contract.run).

A slot (chain, task, tool, n) that already acted:
  - same input  -> "replayed": the recorded answer is this call's answer, nothing runs again;
  - other input -> "replay_conflict": nothing runs again AND the recorded answer is not presented as this call's
    result; the changed fields are named (material first: recipient, amount, destination), one owner review is
    filed, and no later call of that tool by that task in the chain runs ("held") until the owner decides.
Messages, payments and external writes; without a database (SQLite ledger). Postgres concurrency is in
tests/test_run_effects_postgres.py, a real SIGKILL in tests/test_run_effects_process.py.
"""
from __future__ import annotations

import asyncio
import json
import threading

import pytest

from app import admin, approvals, effects, receipts, store, tool_contract as tc, tool_registry as reg


@pytest.fixture
def env(tmp_path, monkeypatch):
    (tmp_path / "v").mkdir()
    monkeypatch.setenv("AGOS_VAULT_PATH", str(tmp_path / "v" / "vault.json"))
    monkeypatch.delenv("AGOS_REQUESTS_PATH", raising=False)
    monkeypatch.setattr(store, "URL", "")
    monkeypatch.setattr(store, "KEY", "")
    return tmp_path


def _spec(name, side, props):
    return reg.ToolSpec(f"mcp:{name}", name, {"type": "object", "properties": {k: {"type": t} for k, t in props.items()}},
                        "mcp:ext", "auto", side, server="ext", remote_name=name)


MSG = _spec("msg.send", "message", {"to": "string", "text": "string"})
PAY = _spec("pay.transfer", "money", {"payee": "string", "amount": "number", "currency": "string", "memo": "string"})
PUT = _spec("store.put", "write_external", {"bucket": "string", "path": "string", "content": "string"})
NESTED = _spec("crm.update", "write_external", {"record": "object", "note": "string"})


class World:
    """The outside world: what really happened, per tool."""
    def __init__(self):
        self.done: list = []

    async def __call__(self, spec, args):
        self.done.append((spec.name, dict(args)))
        return f"{spec.name} ok #{len(self.done)}"


def launch(chain, run_id, calls, world, task="t1"):
    async def go():
        effects.start(chain)
        approvals.RUN_ID.set(run_id)
        receipts.TASK.set(task)
        return [await tc.run(spec, args, world) for spec, args in calls]
    return asyncio.run(go())


def last(n=1):
    return tc.usage(limit=n)


def reviews():
    return [r for r in approvals.listing("pending") if r["kind"] == "effect.review"]


CASES = [
    # (spec, first input, resumed input, the material field that changed)
    (MSG, {"to": "client@a.example", "text": "عرضنا"}, {"to": "other@b.example", "text": "عرضنا"}, "to"),
    (PAY, {"payee": "IBAN-1", "amount": 100, "currency": "SAR", "memo": "فاتورة 7"},
     {"payee": "IBAN-1", "amount": 1000, "currency": "SAR", "memo": "فاتورة 7"}, "amount"),
    (PAY, {"payee": "IBAN-1", "amount": 100, "currency": "SAR", "memo": "m"},
     {"payee": "IBAN-2", "amount": 100, "currency": "SAR", "memo": "m"}, "payee"),
    (PAY, {"payee": "IBAN-1", "amount": 100, "currency": "SAR", "memo": "m"},
     {"payee": "IBAN-1", "amount": 100, "currency": "USD", "memo": "m"}, "currency"),
    (PUT, {"bucket": "b", "path": "reports/q3.pdf", "content": "x"}, {"bucket": "b", "path": "reports/q4.pdf", "content": "x"},
     "path"),
    (PUT, {"bucket": "b", "path": "p", "content": "x"}, {"bucket": "public-b", "path": "p", "content": "x"}, "bucket"),
    (NESTED, {"record": {"id": 7, "stage": "won"}, "note": "n"}, {"record": {"id": 8, "stage": "won"}, "note": "n"},
     "record.id"),
]


@pytest.mark.parametrize("spec,first,resumed,field", CASES, ids=[f"{c[0].remote_name}-{c[3]}" for c in CASES])
def test_a_material_change_on_resume_is_a_conflict_never_a_replay_or_a_second_action(env, spec, first, resumed, field):
    world = World()
    a = launch("chainM", "run1", [(spec, first)], world)
    assert a == [f"{spec.name} ok #1"] and len(world.done) == 1
    b = launch("chainM", "run2", [(spec, resumed)], world)[0]
    assert len(world.done) == 1  # not done again
    assert b.startswith(tc.ERROR_MARK) and not b.startswith(a[0])  # not presented as this call's success
    assert f"اختلاف جوهري في: {field}" in b and "للإجراء السابق لا لهذا الطلب" in b and a[0] in b
    log = last()[0]
    assert log["status"] == "replay_conflict" and field in log["material"] and log["review"].startswith("req_")
    assert tc.stats()[spec.name]["failed"] == 1 and tc.stats()[spec.name]["ok"] == 1
    # one review for the owner, with what changed (names only, no values) and the earlier result
    [r] = reviews()
    p = r["payload"]
    assert p["kind"] == "replay_conflict" and p["tool"] == spec.name and field in p["material"] and p["known"]
    assert p["previous_result"] == a[0] and p["first_run"] == "run1"
    assert str(resumed[field.split(".")[0]]) not in str(p)  # the new value itself is not copied into the review


def test_the_same_input_is_still_a_plain_replay_for_every_kind(env):
    world = World()
    calls = [(MSG, CASES[0][1]), (PAY, CASES[1][1]), (PUT, CASES[4][1])]
    a = launch("chainS", "run1", calls, world)
    b = launch("chainS", "run2", calls, world)
    assert a == b and len(world.done) == 3
    assert [r["status"] for r in last(3)] == ["replayed"] * 3 and reviews() == []


def test_a_conflict_is_never_retried_automatically_not_even_through_the_next_slot(env):
    """The resumed agent, told about the conflict, calls the tool again (slot 2), or with the original input, or in a
    later resume: none of it reaches the outside world until the owner decides."""
    world = World()
    launch("chainH", "run1", [(PAY, CASES[1][1])], world)
    out = launch("chainH", "run2", [(PAY, CASES[1][2]), (PAY, CASES[1][2]), (PAY, CASES[1][1])], world)
    assert len(world.done) == 1
    assert [r["status"] for r in reversed(last(3))] == ["replay_conflict", "held", "held"]
    assert all(o.startswith(tc.ERROR_MARK) for o in out) and "ينتظر مراجعة المالك" in out[1]
    out = launch("chainH", "run3", [(PAY, CASES[1][1])], world)  # even the original input, on a later resume
    assert len(world.done) == 1 and last()[0]["status"] == "replay_conflict"
    assert len(reviews()) == 1 and reviews()[0]["id"] in out[0]  # reported again (with its request), filed once
    # other tools of the task, and other tasks, are not held by it
    assert launch("chainH", "run3", [(MSG, CASES[0][1])], world) == ["mcp:msg.send ok #2"]
    assert launch("chainH", "run3", [(PAY, CASES[2][1])], world, task="t2") == ["mcp:pay.transfer ok #3"]


def test_owner_review_records_the_decision_and_executes_nothing(env):
    world = World()
    launch("chainR", "run1", [(MSG, CASES[0][1])], world)
    launch("chainR", "run2", [(MSG, CASES[0][2])], world)
    [r] = reviews()
    out = asyncio.run(admin.execute_request(r["id"], "owner"))
    assert out["status"] == "done" and out["result"] == {"reviewed": True, "executed": False}
    assert len(world.done) == 1
    # reviewed is not "run it now": the slot stays held for this chain; a new task starts a new chain
    launch("chainR", "run3", [(MSG, CASES[0][2])], world)
    assert len(world.done) == 1 and last()[0]["status"] == "replay_conflict"
    assert launch("chainNew", "run9", [(MSG, CASES[0][2])], world) == ["mcp:msg.send ok #2"]


def test_an_unknown_outcome_is_reviewed_and_holds_the_tool_too(env, monkeypatch):
    world = World()

    async def dies(spec, args):
        raise ConnectionResetError("reset after the request was written")
    launch("chainU", "run1", [(PAY, CASES[1][1])], dies)
    out = launch("chainU", "run2", [(PAY, CASES[1][1]), (PAY, CASES[2][1])], world)
    assert world.done == [] and [r["status"] for r in reversed(last(2))] == ["in_doubt", "held"]
    assert "نتيجته غير معروفة" in out[0] and "اختلاف جوهري" not in out[0]  # same input: no change to name
    [r] = reviews()
    assert r["payload"]["kind"] == "in_doubt" and r["payload"]["changed"] == []


def test_wording_only_changes_are_named_as_such_and_material_ones_first(env):
    world = World()
    launch("chainW", "run1", [(PAY, {"payee": "IBAN-1", "amount": 100, "currency": "SAR", "memo": "أ"})], world)
    out = launch("chainW", "run2", [(PAY, {"payee": "IBAN-1", "amount": 250, "currency": "SAR", "memo": "ب"})],
                 world)[0]
    assert out.index("اختلاف جوهري في: amount") < out.index("واختلاف في: memo")
    log = last()[0]
    assert log["changed"] == ["amount", "memo"] and log["material"] == ["amount"]


def test_a_review_that_cannot_be_filed_still_holds_the_slot(env, monkeypatch):
    world = World()
    launch("chainF", "run1", [(MSG, CASES[0][1])], world)

    def broken(*a, **k):
        raise approvals.ApprovalError("queue_full")
    monkeypatch.setattr(approvals, "create", broken)
    out = launch("chainF", "run2", [(MSG, CASES[0][2]), (MSG, CASES[0][2])], world)
    assert len(world.done) == 1 and "يحتاج مراجعة المالك" in out[0]
    assert [r["status"] for r in reversed(last(2))] == ["replay_conflict", "held"]
    assert effects.health()["errors"] >= 1


def test_concurrent_resumes_with_another_input_file_one_review_and_act_never(env):
    """Two processes' worth of resumed launches race on the same conflicting slot."""
    world = World()
    launch("chainC", "run1", [(PAY, CASES[1][1])], world)
    outs, errs = [], []

    def one(i):
        try:
            outs.append(launch("chainC", f"run-r{i}", [(PAY, CASES[1][2])], world)[0])
        except Exception as e:  # noqa: BLE001
            errs.append(e)
    ts = [threading.Thread(target=one, args=(i,)) for i in range(6)]
    [t.start() for t in ts]
    [t.join(30) for t in ts]
    assert errs == [] and len(outs) == 6 and len(world.done) == 1
    assert all(o.startswith(tc.ERROR_MARK) for o in outs)
    assert len(reviews()) == 1


def test_a_ledger_row_from_before_field_hashes_is_a_conflict_with_unknown_fields(env):
    """A slot recorded without in_fields (an earlier version): a different input is still a conflict, never a replay,
    and the owner is told the changed fields are not known."""
    world = World()
    launch("chainO", "run1", [(MSG, CASES[0][1])], world)

    async def drop():
        b = await effects.backend()
        for r in await b.chain("chainO"):
            await b.update(r["key"], None, {"in_fields": None})
    asyncio.run(drop())
    out = launch("chainO", "run2", [(MSG, CASES[0][2])], world)[0]
    assert len(world.done) == 1 and last()[0]["status"] == "replay_conflict"
    assert "الحقول المختلفة غير معروفة" in out and reviews()[0]["payload"]["known"] is False


def test_field_hashes_hold_no_values(env):
    f = effects.fields({"to": "secret@x.example", "pay": {"amount": 12345, "iban": "SA0380000000608010167519"}})
    assert set(f) == {"to", "pay.amount", "pay.iban", effects.KEY_FIELD}
    assert all(len(v) == 32 and "secret" not in v and "12345" not in v for k, v in f.items() if k != effects.KEY_FIELD)


def test_field_hashes_are_keyed_so_a_guessable_value_cannot_be_recovered(env, monkeypatch):
    """An amount or a short code has few candidates: an unkeyed hash of it is found by hashing them all. The ledger's
    hashes are HMAC-SHA256 under a key the database does not hold."""
    import hashlib
    monkeypatch.setenv("AGOS_EFFECTS_PATH", str(env / "data" / "fx.sqlite3"))
    monkeypatch.delenv("AGOS_BYOK_KEK", raising=False)
    effects._MAC.clear()
    h = effects.fields({"amount": 12345})["amount"]
    plain = {hashlib.sha256(json.dumps(n).encode()).hexdigest()[:32] for n in range(100000)}
    plain |= {hashlib.sha256(str(n).encode()).hexdigest()[:32] for n in range(100000)}
    assert h not in plain
    kf = env / "data" / "run_effects.hmac.key"
    assert kf.exists() and (kf.stat().st_mode & 0o777) == 0o600 and len(kf.read_bytes()) == 32
    effects._MAC.clear()
    assert effects.fields({"amount": 12345})["amount"] == h  # the same key from the file across restarts
    monkeypatch.setenv("AGOS_BYOK_KEK", "q" * 48)  # with the vault key, derived from it (no key file needed)
    k1 = effects.fields({"amount": 12345})
    assert k1["amount"] != h
    monkeypatch.setenv("AGOS_BYOK_KEK", "r" * 48)
    k2 = effects.fields({"amount": 12345})
    assert k2["amount"] != k1["amount"] and k2[effects.KEY_FIELD] != k1[effects.KEY_FIELD]
    assert "12345" not in json.dumps(k2) and "q" * 8 not in json.dumps(k1)


def test_a_key_change_turns_every_resume_into_a_review_never_a_replay(env, monkeypatch):
    """Hashes made under another key do not compare: the same input after a key change is a conflict with unknown
    fields, referred to the owner. The safe direction: a key change cannot turn a conflict into a replay."""
    monkeypatch.setenv("AGOS_EFFECTS_PATH", str(env / "data" / "fx.sqlite3"))
    monkeypatch.setenv("AGOS_BYOK_KEK", "a" * 48)
    effects._MAC.clear()
    effects.reset()
    w, a = World(), {"to": "u1", "text": "hi"}
    assert launch("ck", "r1", [(MSG, a)], w)[0].endswith("ok #1")
    monkeypatch.setenv("AGOS_BYOK_KEK", "b" * 48)
    effects.reset()
    out = launch("ck", "r2", [(MSG, a)], w)[0]
    assert out.startswith(tc.ERROR_MARK) and w.done == [(MSG.name, a)]
    assert tc.usage(limit=1)[0]["status"] == "replay_conflict"
    assert reviews()[0]["payload"]["known"] is False
    effects._MAC.clear()


def test_material_classification():
    for path in ("to", "chat_id", "payment.amount", "currency", "destination", "record.id", "files[0].path", "bucket"):
        assert effects.material(MSG, path), path
    for path in ("text", "body", "subject", "memo", "note", "record.stage"):
        assert not effects.material(MSG, path), path
