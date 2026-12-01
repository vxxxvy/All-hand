"""The external side-effect ledger (app/effects.py) through the tool contract (app/tool_contract.run), the run
transition log and the continuation claim (app/store.claim_continuation), without a database (SQLite ledger)."""
from __future__ import annotations

import asyncio

import pytest

from app import approvals, effects, receipts, store, tool_contract as tc, tool_registry as reg
from app.orchestrator import Run


@pytest.fixture
def env(tmp_path, monkeypatch):
    (tmp_path / "v").mkdir()
    monkeypatch.setenv("AGOS_VAULT_PATH", str(tmp_path / "v" / "vault.json"))
    monkeypatch.setattr(store, "URL", "")
    monkeypatch.setattr(store, "KEY", "")
    return tmp_path


SEND = reg.ToolSpec("mcp:mail.send", "send", {"type": "object", "required": ["to"], "properties": {
    "to": {"type": "string"}, "body": {"type": "string"}}}, "mcp:mail", "auto", "message", server="mail",
    remote_name="send")
MAIL = {"to": "owner@example.com", "subject": "s", "body": "b"}
READ = reg.ToolSpec("mcp:mail.list", "list", {"type": "object", "properties": {}}, "mcp:mail", "auto", "read",
                    server="mail", remote_name="list")


class Remote:
    """A fake external service: counts what really happened."""
    def __init__(self, fail=None):
        self.sent, self.fail = [], fail

    async def __call__(self, spec, args):
        if self.fail == "raise":
            raise ConnectionResetError("peer reset after the request was written")
        if self.fail == "hang":
            await asyncio.sleep(60)
        if self.fail == "refuse":
            return "خطأ: المستلم مرفوض"
        self.sent.append(dict(args))
        return f"sent #{len(self.sent)}"


def attempt(chain, run_id, calls, runner, task="t1"):
    """One launch of a run (fresh, resumed or relaunched): its own contextvars, its own slot numbering."""
    async def go():
        effects.start(chain)
        approvals.RUN_ID.set(run_id)
        receipts.TASK.set(task)
        return [await tc.run(spec, args, runner) for spec, args in calls]
    return asyncio.run(go())


def test_an_action_done_before_a_resume_is_replayed_not_repeated(env):
    remote = Remote()
    a = attempt("chain1", "run1", [(SEND, {"to": "x@y", "body": "مرحبًا"})], remote)
    b = attempt("chain1", "run2", [(SEND, {"to": "x@y", "body": "مرحبًا"})], remote)  # the same call on resume
    assert a == ["sent #1"] and b == ["sent #1"] and len(remote.sent) == 1
    log = tc.usage(limit=5)
    assert log[0]["status"] == "replayed" and log[1]["status"] == "ok"
    assert approvals.listing("pending") == []  # an exact replay needs no review


def test_a_reworded_action_on_resume_is_not_repeated_and_not_presented_as_its_result(env):
    """Only the wording changed: still not sent twice, but the earlier answer is not this call's success either."""
    remote = Remote()
    attempt("chain1", "run1", [(SEND, {"to": "x@y", "body": "مرحبًا"})], remote)
    b = attempt("chain1", "run2", [(SEND, {"to": "x@y", "body": "أهلًا وسهلًا"})], remote)  # reworded on resume
    assert len(remote.sent) == 1
    assert b[0].startswith(tc.ERROR_MARK) and not b[0].startswith("sent #1")
    assert "للإجراء السابق لا لهذا الطلب" in b[0] and "sent #1" in b[0]
    log = tc.usage(limit=1)[0]
    assert log["status"] == "replay_conflict" and log["changed"] == ["body"] and log["material"] == []
    assert "اختلاف جوهري" not in b[0] and "واختلاف في: body" in b[0]


def test_two_actions_of_one_task_are_two_slots(env):
    remote = Remote()
    calls = [(SEND, {"to": "a@y"}), (SEND, {"to": "b@y"})]
    assert attempt("chain2", "run1", calls, remote) == ["sent #1", "sent #2"]
    assert attempt("chain2", "run2", calls, remote) == ["sent #1", "sent #2"]  # replayed, in order
    assert len(remote.sent) == 2
    # a third email the resumed task adds is new: it is done once
    assert attempt("chain2", "run3", calls + [(SEND, {"to": "c@y"})], remote)[2] == "sent #3"
    assert len(remote.sent) == 3


def test_other_chains_and_tasks_are_independent(env):
    remote = Remote()
    attempt("chain3", "run1", [(SEND, {"to": "a@y"})], remote)
    attempt("chain3", "run1", [(SEND, {"to": "a@y"})], remote, task="t2")
    attempt("chain4", "run9", [(SEND, {"to": "a@y"})], remote)
    assert len(remote.sent) == 3


@pytest.mark.parametrize("fail", ["raise", "hang"])
def test_an_ambiguous_failure_is_never_retried_by_a_resume(env, monkeypatch, fail):
    monkeypatch.setattr(tc, "contract_of", lambda s, _o=tc.contract_of: __import__("dataclasses").replace(
        _o(s), timeout_s=0.2))
    out = attempt("chain5", "run1", [(SEND, {"to": "a@y"})], Remote(fail))
    assert out[0].startswith(tc.ERROR_MARK)
    good = Remote()
    again = attempt("chain5", "run2", [(SEND, {"to": "a@y"})], good)
    assert good.sent == [] and "نتيجته غير معروفة" in again[0]
    assert tc.usage(limit=1)[0]["status"] == "in_doubt"
    rows = asyncio.run(effects.chain_effects("chain5"))
    assert [r["status"] for r in rows] == ["unknown"]


def test_a_refused_builtin_action_may_run_again(env):
    filer = reg.ToolSpec("request_email", "file", {"type": "object", "properties": {"to": {"type": "string"}}},
                         "builtin", "approval", "message", arg="to")
    out = attempt("chain6", "run1", [(filer, MAIL)], Remote("refuse"))
    assert out[0] == "خطأ: المستلم مرفوض" and tc.usage(limit=1)[0]["status"] == "error"  # it ran and said no
    ok = Remote()
    assert attempt("chain6", "run2", [(filer, MAIL)], ok) == ["sent #1"]
    assert asyncio.run(effects.chain_effects("chain6"))[0]["attempts"] == 2


def test_a_process_that_died_mid_call_leaves_an_unknown_action(env, monkeypatch):
    """kill -9 between "started" and the answer: the row stays started under the dead holder."""
    async def die(spec, args):
        raise SystemExit  # not caught by the contract: the "process" stops here
    with pytest.raises(SystemExit):
        attempt("chain7", "run1", [(SEND, {"to": "a@y"})], die)
    monkeypatch.setattr(effects, "HOLDER", "new-process")
    remote = Remote()
    out = attempt("chain7", "run2", [(SEND, {"to": "a@y"})], remote)
    assert remote.sent == [] and "نتيجته غير معروفة" in out[0]


def test_reads_and_calls_outside_a_run_are_not_guarded(env):
    remote = Remote()

    async def go():
        approvals.RUN_ID.set("run1")
        return [await tc.run(SEND, {"to": "a@y"}, remote) for _ in range(2)]  # no chain: no ledger
    assert asyncio.run(go()) == ["sent #1", "sent #2"]
    reads = attempt("chain8", "run1", [(READ, {}), (READ, {})], remote)
    assert reads == ["sent #3", "sent #4"] and asyncio.run(effects.chain_effects("chain8")) == []


def test_a_ledger_that_cannot_be_written_stops_the_action(env, monkeypatch):
    async def broken(*a, **k):
        raise effects.LedgerUnavailable("down")
    monkeypatch.setattr(effects, "begin", broken)
    remote = Remote()
    out = attempt("chain9", "run1", [(SEND, {"to": "a@y"})], remote)
    assert remote.sent == [] and "لم يُنفَّذ" in out[0] and tc.usage(limit=1)[0]["status"] == "refused"


def test_the_ledger_survives_a_restart_of_the_process(env):
    remote = Remote()
    attempt("chainA", "run1", [(SEND, {"to": "a@y"})], remote)
    effects.reset()  # new process: nothing in memory, same data volume
    assert attempt("chainA", "run2", [(SEND, {"to": "a@y"})], remote) == ["sent #1"] and len(remote.sent) == 1
    assert effects.health()["backend"] == "sqlite"


def test_every_status_change_is_logged_with_time_and_reason():
    r = Run(id="r1", goal="g", llm_public={})
    r.set_status("interrupted", "server shutdown")
    r.status = "running"
    r.set_status("failed", "error: X")
    tr = r.full()["transitions"]
    assert [(t["from"], t["to"]) for t in tr] == [(None, "running"), ("running", "interrupted"),
                                                  ("interrupted", "running"), ("running", "failed")]
    assert tr[0]["reason"] == "created" and tr[1]["reason"] == "server shutdown" and tr[2]["reason"] == ""
    assert all(isinstance(t["at"], float) for t in tr)
    for i in range(300):
        r.status = "x" if i % 2 else "y"
    assert len(r.transitions) == 200


def test_continuation_claim_without_a_database_has_one_winner(monkeypatch):
    monkeypatch.setattr(store, "URL", "")
    assert asyncio.run(store.claim_continuation("p1", "n1")) is True
    assert asyncio.run(store.claim_continuation("p1", "n1")) is True  # its own relaunch
    assert asyncio.run(store.claim_continuation("p1", "n2")) is False


def test_a_resumed_run_does_not_file_the_owner_approval_request_twice(env, monkeypatch):
    """request_email (message, approval tier) through the real tool path: the stopped run filed it; the run that
    continues it gets the same request back, and the owner sees one request, not two."""
    from app import tools
    monkeypatch.delenv("AGOS_REQUESTS_PATH", raising=False)
    monkeypatch.setenv("AGOS_BYOK_KEK", "k" * 48)
    mail = {"spec": {"to": "client@example.org", "subject": "عرض سعر", "body": "مرحبًا"}}

    def launch_once(run_id, body):
        async def go():
            effects.start("chainMail")
            approvals.RUN_ID.set(run_id)
            receipts.TASK.set("t3")
            return await tools.call_tool("request_email", {"spec": {**mail["spec"], "body": body}}, {"request_email"})
        return asyncio.run(go())
    a = launch_once("run-1", "مرحبًا")
    same = launch_once("run-2", "مرحبًا")  # the resumed agent asks the same: the same request back
    assert "بانتظار موافقة المالك" in a and same == a
    b = launch_once("run-3", "مرحبًا بكم")  # it rewrote the body: not filed again, not presented as filed
    assert b.startswith(tc.ERROR_MARK) and not b.startswith(a)
    mails = [r for r in approvals.listing("pending") if r["kind"] == "mail.send"]
    reviews = [r for r in approvals.listing("pending") if r["kind"] == "effect.review"]
    assert len(mails) == 1 and len(reviews) == 1 and reviews[0]["payload"]["changed"] == ["spec.body"]


def test_resumer_continues_interrupted_and_dead_runs_only_when_enabled(monkeypatch):
    from app import resumer
    now = 1_900_000_000.0
    base = {"id": "r", "llm": {"provider": "free"}, "source": "web"}
    stopped = {**base, "status": "interrupted", "heartbeat_at": now - 600}
    dead = {**base, "status": "running", "heartbeat_at": now - 600}  # process killed: no heartbeat for 10 minutes
    live = {**base, "status": "running", "heartbeat_at": now - 10}
    monkeypatch.setenv("AGOS_AUTO_RESUME", "1")
    monkeypatch.delenv("AGOS_AUTO_RESUME_INTERRUPTED", raising=False)
    assert resumer.due(stopped, now) == (False, "interrupted_off")  # opt-in
    monkeypatch.setenv("AGOS_AUTO_RESUME_INTERRUPTED", "1")
    assert resumer.due(stopped, now) == (True, "interrupted")
    assert resumer.due(dead, now) == (True, "interrupted")
    assert resumer.due(live, now) == (False, "live")
    assert resumer.due(dead, now, live=True) == (False, "live")  # still running in this process
    assert resumer.due({**stopped, "heartbeat_at": now - 30}, now) == (False, "not_yet")  # grace period
    assert resumer.due({**stopped, "source": "telegram"}, now) == (False, "telegram_watch")
    assert resumer.due({**stopped, "resumed_by": "x"}, now) == (False, "already_resumed")
    assert resumer.due({**stopped, "llm": {"provider": "byok"}}, now) == (False, "needs_user_key")
    assert resumer.due({**stopped, "status": "done"}, now) == (False, "not_paused")
