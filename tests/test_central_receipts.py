"""F2: the Receipt is written centrally, by tool_contract.run, for every tool call and every outcome (app/receipts.py).

Covered: builtin, MCP (mcp:) and generated (gen:) tools; the registry entries call / call_data / execute_approved /
run_owner_action; the outcomes success, failure, denial, timeout, approval_pending and in_doubt; the receipt fields;
fail-closed when no ledger can take the receipt (a run without its ledger, a sink that cannot persist); and crashes
before the effect, after the effect, before the receipt is persisted and after it. A side effect whose outcome is
unknown is never executed again automatically.
"""
from __future__ import annotations

import asyncio
import json

import pytest

from app import approvals, effects, receipts, store, tool_contract as tc, tool_registry as reg, tools

ALL = set(tools.TOOLS)
SEND = reg.ToolSpec("mcp:mail.send", "send", {"type": "object", "required": ["to"], "properties": {
    "to": {"type": "string"}, "body": {"type": "string"}}}, "mcp:mail", "auto", "message", server="mail",
    remote_name="send")
READ = reg.ToolSpec("mcp:mail.list", "list", {"type": "object", "properties": {}}, "mcp:mail", "auto", "read",
                    server="mail", remote_name="list")
GEN = reg.ToolSpec("gen:adder", "adds", {"type": "object", "properties": {"a": {"type": "integer"}}}, "generated",
                   "auto", "compute")
FIELDS = ("v", "phase", "call_id", "run_id", "agent_id", "task", "tool", "source", "spec_sha", "contract_version",
          "policy", "started_at", "outcome", "status", "ended_at", "attempts", "effect_key", "scope")


class Crash(BaseException):
    """A process death (kill -9) at a chosen point: nothing in the contract catches it."""


@pytest.fixture
def env(tmp_path, monkeypatch):
    (tmp_path / "v").mkdir()
    monkeypatch.setenv("AGOS_VAULT_PATH", str(tmp_path / "v" / "vault.json"))
    monkeypatch.setattr(store, "URL", "")
    monkeypatch.setattr(store, "KEY", "")
    monkeypatch.delenv(receipts.TEST_AUTO_LEDGER_ENV, raising=False)  # the fail-closed rule as in production
    receipts._SYS_MEM.clear()
    yield tmp_path
    receipts._SYS_MEM.clear()


class Remote:
    """A fake external service: counts what really happened."""
    def __init__(self, mode=None):
        self.sent, self.mode = [], mode

    async def __call__(self, spec, args):
        if self.mode == "crash_before":
            raise Crash()
        if self.mode == "hang":
            await asyncio.sleep(60)
        if self.mode == "refuse":
            return "خطأ: المستلم مرفوض"
        if self.mode == "raise":
            raise ConnectionResetError("reset")
        self.sent.append(dict(args))
        if self.mode == "crash_after":
            raise Crash()
        return f"sent #{len(self.sent)}"


def launch(chain, led, calls, runner, task="t1", agent="agent-a"):
    """One launch of a run with its ledger. A Crash ends the launch like a dead process: returns what ran before."""
    out = []

    async def go():
        effects.start(chain)
        approvals.RUN_ID.set(led.run_id)
        receipts.LEDGER.set(led)
        receipts.TASK.set(task)
        receipts.AGENT.set(agent)
        for spec, args in calls:
            out.append(await tc.run(spec, args, runner))
    try:
        asyncio.run(go())
    except Crash:
        out.append("CRASH")
    return out


def calls_of(led, phase=None):
    rs = [dict(r) for r in led.all() if r["kind"] == receipts.CALL_KIND]
    return [r for r in rs if phase is None or r["facts"]["phase"] == phase]


# ------------------------------------------------------------------ fields and outcomes
def test_end_receipt_has_every_field(env):
    led = receipts.Ledger("run1")
    assert launch("c1", led, [(SEND, {"to": "x@y", "body": "b"})], Remote()) == ["sent #1"]
    start, end = calls_of(led, "start"), calls_of(led, "end")
    assert len(start) == 1 and len(end) == 1
    f = end[0]["facts"]
    assert set(FIELDS) <= set(f)
    assert f["outcome"] == "success" and end[0]["ok"] is True and f["status"] == "ok"
    assert f["run_id"] == "run1" and f["agent_id"] == "agent-a" and f["task"] == "t1" and f["tool"] == "mcp:mail.send"
    assert f["spec_sha"] == tc.spec_sha(SEND) and len(f["spec_sha"]) == 64
    assert f["contract_version"] == "server" and f["scope"] == "run" and f["effect_key"]
    assert f["started_at"] <= f["ended_at"] and f["call_id"] == start[0]["facts"]["call_id"]
    assert end[0]["input_sha256"] == receipts._sha(receipts._canon({"to": "x@y", "body": "b"}))
    assert end[0]["output_sha256"] == receipts._sha("sent #1")
    assert end[0]["input"] == "" and end[0]["output"] == ""  # hashes only; excerpts stay on the agent's receipt
    assert led.verify() == (True, None)


def test_spec_hash_matches_the_573_document_and_changes_with_the_spec():
    a = tc.spec_sha(SEND)
    assert a == tc.spec_sha(reg.ToolSpec(**{**SEND.__dict__}))
    assert a != tc.spec_sha(reg.ToolSpec(**{**SEND.__dict__, "side_effect": "read"}))
    assert a != tc.spec_sha(reg.ToolSpec(**{**SEND.__dict__, "remote_name": "send2"}))
    assert a != tc.spec_sha(reg.ToolSpec(**{**SEND.__dict__, "tier": "approval"}))


@pytest.mark.parametrize("spec,mode,outcome", [(GEN, "refuse", "failure"), (GEN, "raise", "in_doubt"),
                                               (SEND, "refuse", "in_doubt")])  # an MCP error answer is ambiguous
def test_failure_and_ambiguous_failure(env, spec, mode, outcome):
    led = receipts.Ledger("run1")
    launch("c1", led, [(spec, {"a": 1} if spec is GEN else {"to": "x@y"})], Remote(mode))
    [end] = calls_of(led, "end")
    assert end["facts"]["outcome"] == outcome and end["ok"] is False


def test_timeout_of_a_read_is_timeout_and_of_an_action_is_in_doubt(env, monkeypatch):
    monkeypatch.setattr(tc, "mcp_contract", lambda spec: tc.Contract("server", timeout_s=0.05, idempotent=False))
    led = receipts.Ledger("run1")
    launch("c1", led, [(SEND, {"to": "x@y"})], Remote("hang"))
    assert calls_of(led, "end")[0]["facts"]["outcome"] == "in_doubt"
    c = tc.BUILTIN["web_search"][1]
    monkeypatch.setitem(tc.BUILTIN, "web_search", (tc.BUILTIN["web_search"][0], tc.Contract(
        "1", timeout_s=0.05, idempotent=True, limits=c.limits, output=c.output)))
    spec = reg.get("web_search")

    async def hang(s, a):
        await asyncio.sleep(60)
    led2 = receipts.Ledger("run2")
    launch("c2", led2, [(spec, "q")], hang)
    [end] = calls_of(led2, "end")
    assert end["facts"]["outcome"] == "timeout" and not calls_of(led2, "start")  # idempotent: no intent receipt


def test_denial_and_approval_pending_through_the_registry(env, monkeypatch):
    led = receipts.Ledger("run1")

    async def go():
        approvals.RUN_ID.set("run1")
        receipts.LEDGER.set(led)
        await tools.call_tool("calculate", {"program": "1" * 30_000}, ALL)  # invalid input: denial
        reg.set_override("calculate", "owner", tier="approval")
        monkeypatch.setattr(approvals, "enabled", lambda: True)
        await tools.call_tool("calculate", {"program": "1+1"}, ALL)  # approval tier: a request is filed
    asyncio.run(go())
    ends = calls_of(led, "end")
    assert [e["facts"]["outcome"] for e in ends] == ["denial", "approval_pending"]
    assert ends[0]["facts"]["policy"]["decision"] == "allow"
    assert ends[1]["facts"]["policy"]["decision"] == "approval_required"


def test_builtin_and_generated_tools_get_central_receipts(env, monkeypatch):
    led = receipts.Ledger("run1")

    async def fake_gen(spec, args):
        return "3"
    from app import toolsmith
    monkeypatch.setattr(toolsmith, "execute", fake_gen)

    async def go():
        approvals.RUN_ID.set("run1")
        receipts.LEDGER.set(led)
        await tools.call_tool("calculate", {"program": "1+1"}, ALL)
    asyncio.run(go())
    builtins = reg.builtins
    monkeypatch.setattr(reg, "get", lambda n: GEN if n == GEN.name else builtins().get(n))
    monkeypatch.delenv("AGOS_LOCAL_EXEC", raising=False)  # report 7, H-4: with same-uid exec the dev key only tightens
    reg.set_override(GEN.name, "owner", tier="auto")  # the owner's grant (bound to the spec hash under #573)

    async def go2():
        approvals.RUN_ID.set("run1")
        receipts.LEDGER.set(led)
        return await reg.call(GEN.name, {"a": 1}, {GEN.name})
    assert asyncio.run(go2()) == "3"
    tools_seen = [(e["tool"], e["facts"]["outcome"], e["facts"]["source"]) for e in calls_of(led, "end")]
    assert ("calculate", "success", "builtin") in tools_seen and (GEN.name, "success", "generated") in tools_seen
    assert [s["tool"] for s in calls_of(led, "start")] == [GEN.name]  # generated: not idempotent, intent first


def test_call_data_path_records_a_receipt(env, monkeypatch):
    async def wb(v, mode):
        return {"rows": 1}, "World Bank: 1"
    monkeypatch.setitem(tools.DATA, "world_bank", wb)
    led = receipts.Ledger("run1")

    async def go():
        approvals.RUN_ID.set("run1")
        receipts.LEDGER.set(led)
        return await reg.call_data("world_bank", "SAU SP.POP.TOTL", {"world_bank"}, caller="research_manager")
    text, data, status = asyncio.run(go())
    assert status == "ok" and data == {"rows": 1}
    [end] = calls_of(led, "end")
    assert end["facts"]["caller"] == "research_manager" and end["facts"]["outcome"] == "success"


def test_out_of_run_calls_go_to_the_durable_system_ledger(env, monkeypatch, tmp_path):
    monkeypatch.setenv("AGOS_TOOLS_DIR", str(tmp_path / "tools"))
    (tmp_path / "tools").mkdir()
    assert reg.writable()
    out = asyncio.run(tools.call_tool("calculate", {"program": "2+2"}, ALL))
    assert out.strip().endswith("4")
    rows = [json.loads(x) for x in open(receipts.system_path(), encoding="utf-8")]
    assert [r["facts"]["outcome"] for r in rows] == ["success"] and rows[0]["facts"]["scope"] == "adhoc"
    assert receipts.SystemLedger(receipts.system_path()).verify() == (True, None)
    asyncio.run(tools.call_tool("calculate", {"program": "3+3"}, ALL))
    rows = receipts.SystemLedger(receipts.system_path()).all()
    assert [r["seq"] for r in rows] == [1, 2] and rows[1]["prev"] == rows[0]["hash"]
    with open(receipts.system_path(), "r+", encoding="utf-8") as f:  # an edit breaks the chain: the next call refuses
        body = f.read().replace('"success"', '"failure"', 1)
        f.seek(0)
        f.write(body)
        f.truncate()
    seen = []

    async def fn(v):
        seen.append(v)
        return "9"
    monkeypatch.setitem(tools.TOOLS, "calculate", {**tools.TOOLS["calculate"], "fn": fn})
    asyncio.run(tools.call_tool("calculate", {"program": "4+5"}, ALL))
    assert receipts.SystemLedger(receipts.system_path()).verify()[0] is False


def sys_rows():
    if receipts._SYS_MEM:
        return [dict(x) for x in receipts._SYS_MEM[0].all()]
    return receipts.SystemLedger(receipts.system_path()).all()


def test_system_ledger_unavailable_outside_tests_refuses(env, monkeypatch):
    monkeypatch.setattr(reg, "writable", lambda: False)
    assert isinstance(receipts.system_ledger(), receipts.Ledger)  # the test suite's ephemeral mode only
    monkeypatch.delenv(tc.EPHEMERAL_ENV, raising=False)
    with pytest.raises(receipts.ReceiptUnavailable):
        receipts.system_ledger()


# ------------------------------------------------------------------ fail closed
def test_a_run_without_its_ledger_runs_nothing(env):
    remote = Remote()

    async def go():
        effects.start("c1")
        approvals.RUN_ID.set("run1")  # a run id, but no ledger
        return await tc.run(SEND, {"to": "x@y"}, remote)
    out = asyncio.run(go())
    assert out.startswith(tc.ERROR_MARK) and remote.sent == [] and tc.LAST_STATUS.get() in ("", "refused")
    assert tc.usage(1)[0]["status"] == "refused"
    assert [r["facts"]["scope"] for r in sys_rows()] == ["missing_run_ledger"]


def test_a_ledger_of_another_run_is_refused(env):
    remote = Remote()

    async def go():
        approvals.RUN_ID.set("run2")
        receipts.LEDGER.set(receipts.Ledger("run1"))  # left in the context by an earlier run
        return await tc.run(SEND, {"to": "x@y"}, remote)
    assert asyncio.run(go()).startswith(tc.ERROR_MARK) and remote.sent == []


def failing_sink(fail_on: str):
    def sink(rec):
        if rec["kind"] == receipts.CALL_KIND and rec["facts"]["phase"] == fail_on:
            raise OSError("disk full")
    return sink


def test_start_receipt_not_persisted_runs_nothing_and_may_run_later(env):
    remote = Remote()
    led = receipts.Ledger("run1", sink=failing_sink("start"))
    out = launch("c1", led, [(SEND, {"to": "x@y"})], remote)
    assert out[0].startswith(tc.ERROR_MARK) and remote.sent == [] and calls_of(led, "start") == []
    led2 = receipts.Ledger("run2")  # nothing happened: a later launch may do it (exactly once)
    assert launch("c1", led2, [(SEND, {"to": "x@y"})], remote) == ["sent #1"] and len(remote.sent) == 1


def test_end_receipt_not_persisted_is_never_a_success_and_is_not_repeated(env):
    remote = Remote()
    led = receipts.Ledger("run1", sink=failing_sink("end"))
    out = launch("c1", led, [(SEND, {"to": "x@y"})], remote)
    assert len(remote.sent) == 1  # it happened
    assert out[0].startswith(tc.ERROR_MARK) and "sent #1" not in out[0]  # but no success is claimed
    assert tc.usage(1)[0]["status"] == "in_doubt" and tc.usage(1)[0]["receipt_error"]
    assert len(receipts.unfinished(led.all())) == 1  # start on record, no end: reconciliation sees it
    led2 = receipts.Ledger("run2")
    assert launch("c1", led2, [(SEND, {"to": "x@y"})], remote) == ["sent #1"]  # replayed from the effects ledger
    assert len(remote.sent) == 1 and calls_of(led2, "end")[0]["facts"]["status"] == "replayed"


def test_read_tool_end_receipt_not_persisted_is_an_error_not_in_doubt(env):
    async def ok(s, a):
        return "rows"
    led = receipts.Ledger("run1", sink=failing_sink("end"))
    out = launch("c1", led, [(READ, {})], ok)
    assert out[0].startswith(tc.ERROR_MARK)
    assert tc.usage(1)[0]["status"] in ("error", "in_doubt")  # never "ok"


# ------------------------------------------------------------------ crashes (kill -9 at four points)
def test_crash_before_the_effect(env):
    remote = Remote("crash_before")
    led = receipts.Ledger("run1")
    assert launch("c1", led, [(SEND, {"to": "x@y"})], remote) == ["CRASH"]
    assert remote.sent == [] and len(receipts.unfinished(led.all())) == 1  # whether it acted is unknown
    remote.mode = None
    led2 = receipts.Ledger("run2", led.export())  # the resumed run continues the chain
    out = launch("c1", led2, [(SEND, {"to": "x@y"})], remote)
    assert out[0].startswith(tc.ERROR_MARK) and remote.sent == []  # in doubt: not executed automatically
    assert calls_of(led2, "end")[-1]["facts"]["outcome"] == "in_doubt"


def test_crash_after_the_effect(env):
    remote = Remote("crash_after")
    led = receipts.Ledger("run1")
    assert launch("c1", led, [(SEND, {"to": "x@y"})], remote) == ["CRASH"]
    assert len(remote.sent) == 1 and len(receipts.unfinished(led.all())) == 1
    remote.mode = None
    led2 = receipts.Ledger("run2", led.export())
    out = launch("c1", led2, [(SEND, {"to": "x@y"})], remote)
    assert out[0].startswith(tc.ERROR_MARK) and len(remote.sent) == 1  # never twice
    assert calls_of(led2, "end")[-1]["facts"]["outcome"] == "in_doubt"


def test_crash_before_the_receipt_is_persisted(env):
    remote = Remote()

    def sink(rec):
        if rec["kind"] == receipts.CALL_KIND and rec["facts"]["phase"] == "end":
            raise Crash()  # the process dies while writing the end receipt
    led = receipts.Ledger("run1", sink=sink)
    assert launch("c1", led, [(SEND, {"to": "x@y"})], remote) == ["CRASH"]
    assert len(remote.sent) == 1 and calls_of(led, "end") == [] and len(receipts.unfinished(led.all())) == 1
    led2 = receipts.Ledger("run2", led.export())
    assert launch("c1", led2, [(SEND, {"to": "x@y"})], remote) == ["sent #1"]  # the recorded answer, not a resend
    assert len(remote.sent) == 1


def test_crash_after_the_receipt_is_persisted(env):
    remote = Remote()
    led = receipts.Ledger("run1")
    calls = [(SEND, {"to": "x@y"})]

    async def crash_runner(spec, args):
        raise Crash()
    out = launch("c1", led, calls + [(SEND, {"to": "z@w"})], lambda s, a: remote(s, a) if a["to"] == "x@y"
                 else crash_runner(s, a))
    assert out == ["sent #1", "CRASH"] and len(remote.sent) == 1
    assert calls_of(led, "end")[0]["facts"]["outcome"] == "success"
    led2 = receipts.Ledger("run2", led.export())
    assert launch("c1", led2, calls, remote) == ["sent #1"] and len(remote.sent) == 1


# ------------------------------------------------------------------ registry entries out of a run
def test_approved_call_is_recorded_in_the_system_ledger(env, monkeypatch):
    seen = []

    async def fn(v):
        seen.append(v)
        return "2"
    monkeypatch.setitem(tools.TOOLS, "calculate", {**tools.TOOLS["calculate"], "fn": fn})
    args = {"program": "1+1"}
    req = {"id": "req_abc123", "run_id": "run9", "decided_by": "owner",
           "payload": {"tool": "calculate", "args": args, "args_sha": approvals.args_sha(args)}}
    if hasattr(reg, "spec_sha"):  # #573: an approval is bound to the exact registered spec
        req["payload"]["spec_sha"] = reg.spec_sha(reg.get("calculate"))
    ok, out = asyncio.run(reg.execute_approved(req))
    assert ok and seen == ["1+1"]
    [r] = sys_rows()
    f = r["facts"]
    assert f["scope"] == "approved_call" and f["run_id"] == "run9" and f["policy"]["decision"] == "owner_approved"
    assert f["outcome"] == "success"


def test_receipt_spec_sha_is_the_registered_specs_with_an_owner_override_active(env):
    """Convergence with #573: approvals and receipts hash the same (registered) spec; the override is in policy."""
    reg.set_override("calculate", "owner", tier="approval")
    eff = reg.effective(reg.get("calculate"))
    assert eff.tier == "approval" and reg.get("calculate").tier == "auto"
    led = receipts.Ledger("run1")

    async def go():
        approvals.RUN_ID.set("run1")
        receipts.LEDGER.set(led)
        await tools.call_tool("calculate", {"program": "1+1"}, ALL)
    asyncio.run(go())
    [end] = calls_of(led, "end")
    registry_sha = getattr(reg, "spec_sha", tc.spec_sha)  # tool_registry.spec_sha once #573 is merged
    assert end["facts"]["spec_sha"] == registry_sha(reg.get("calculate"))
    assert end["facts"]["spec_sha"] != tc.spec_sha(eff)
    assert end["facts"]["policy"]["tier"] == "approval" and end["facts"]["policy"]["decision"] == "approval_required"


def test_the_receipt_spec_sha_has_one_definition_the_registrys():
    """Review 581-L1: no local copy in tool_contract that could drift from the hash #573 binds approvals to."""
    import inspect
    assert tc.spec_sha(SEND) == reg.spec_sha(SEND)
    assert "json.dumps" not in inspect.getsource(tc.spec_sha)
