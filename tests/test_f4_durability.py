"""F4 durable run state: a run is recorded in the durable store or it does not run; it never finishes "done" on a
state that was not saved; repeated save failures suspend it with an explicit reason; the service is not ready while
runs cannot be recorded. Crash / restart / resume and continuation claims go through the real app/store.py code
against an in-process PostgREST stand-in (httpx.MockTransport): no network, deterministic."""
import asyncio
import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app import main, store
from app.llm import Usage, extract_json
from app.orchestrator import Orchestrator, Run

OWNER = "o" * 64
A = {"X-Client-Key": "cli_" + "a" * 32}


class FakeLLM:
    def __init__(self, hang: float = 0.0):
        self.usage, self.hang = Usage(), hang

    async def chat(self, messages, *a, **k):
        sys = messages[0]["content"]
        if self.hang:
            await asyncio.sleep(self.hang)
        if sys.startswith("أنت المنسق الرئيسي"):
            return json.dumps({"simple": True, "summary": "s", "tasks": [
                {"id": "a", "title": "a", "role": "writer", "instructions": "x", "acceptance": "ok", "depends_on": []}]})
        if sys.startswith("أنت مدقق"):
            return json.dumps({"pass": True, "score": 9, "issues": []})
        if sys.startswith("أنت المنسق. اجمع"):
            return "جواب"
        return json.dumps({"action": "final", "output": "ناتج"})

    async def chat_json(self, messages, *a, **k):
        return extract_json(await self.chat(messages))

    async def close(self):
        pass


class PostgREST:
    """The `runs` table as PostgREST serves it: upsert (POST), read by id / ping (GET), conditional PATCH.
    `down`: connection refused; `write_status` / `read_status`: the HTTP answer of writes / reads."""

    def __init__(self):
        self.rows: dict[str, dict] = {}
        self.down = False
        self.write_status = 201
        self.read_status = 200
        self.writes: list[tuple[str, str]] = []
        self.drop_writes = False  # answers 2xx to a write but does not store it (lost write)
        self.posts = 0
        self.probes: list[dict] = []  # every probe row written (its data)
        self.delete_status = 204

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("refused", request=request)
        p = dict(request.url.params)
        if request.method == "POST":
            if self.write_status >= 300:
                return httpx.Response(self.write_status, json={"message": "write refused"})
            row = json.loads(request.content)
            self.posts += 1
            if row["id"] == store.PROBE_ID:
                self.probes.append(row["data"])
            if self.drop_writes:
                return httpx.Response(201)
            self.rows[row["id"]] = row
            self.writes.append((row["id"], row["status"]))
            return httpx.Response(201)
        if request.method == "GET":
            if self.read_status != 200:
                return httpx.Response(self.read_status, json={"message": "read refused"})
            if "id" in p:
                rid = p["id"].removeprefix("eq.")
                if rid not in self.rows:
                    return httpx.Response(200, json=[])
                if p.get("select", "").startswith("rev:"):  # store.save reads the stored rev first
                    return httpx.Response(200, json=[{"rev": self.rows[rid]["data"].get("rev")}])
                return httpx.Response(200, json=[{"data": self.rows[rid]["data"]}])
            return httpx.Response(200, json=[{"id": k} for k in list(self.rows)[:1]])
        if request.method == "PATCH":
            if self.write_status >= 300:
                return httpx.Response(self.write_status, json={})
            rid = p["id"].removeprefix("eq.")
            row = self.rows.get(rid)
            if not row:
                return httpx.Response(200, json=[])
            if "data->>resumed_by" in p and row["data"].get("resumed_by") is not None:
                return httpx.Response(200, json=[])
            stored = row["data"].get("rev")  # PostgREST's data->>rev filter, as text
            want = p.get("data->>rev")
            if want == "is.null" and stored is not None:
                return httpx.Response(200, json=[])
            if want and want != "is.null" and str(stored) != want.removeprefix("eq."):
                return httpx.Response(200, json=[])
            body = json.loads(request.content)
            if "goal" in body:  # a whole-row conditional write (store.save)
                self.rows[rid] = body
                self.writes.append((rid, body["status"]))
            else:
                row["data"] = body["data"]
            return httpx.Response(200, json=[{"id": rid}])
        if request.method == "DELETE":
            if self.delete_status >= 300:
                return httpx.Response(self.delete_status, json={})
            self.rows.pop(p["id"].removeprefix("eq."), None)
            return httpx.Response(204)
        return httpx.Response(405)


@pytest.fixture
def db(monkeypatch):
    """A configured durable store (Supabase settings present) backed by the stand-in; ephemeral mode off."""
    monkeypatch.delenv(store.EPHEMERAL_ENV, raising=False)
    fake = PostgREST()
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(fake), **kw))
    monkeypatch.setattr(store, "URL", "https://db.example")
    monkeypatch.setattr(store, "KEY", "k")
    main.RUNS.clear()
    main.TASKS.clear()
    yield fake
    main.RUNS.clear()
    main.TASKS.clear()


def _why(run) -> str:
    return (run.transitions or [{}])[-1].get("reason") or ""


CFG = type("C", (), {"provider": "free", "owner": True, "public": lambda s: {"provider": "free"}})()


async def _launch(llm=None, prior=None, **kw):
    run = await main.launch(main.RunRequest(goal="هدف"), OWNER, CFG, prior=prior,
                            llm_factory=lambda c: llm or FakeLLM(), **kw)
    return run


# --- mode and readiness -------------------------------------------------------------------------------------

def test_mode_is_none_without_store_and_ephemeral_only_in_tests(monkeypatch):
    monkeypatch.setattr(store, "URL", "")
    assert store.mode() == "ephemeral"  # conftest flag + pytest + dev AGOS_ENV
    monkeypatch.setenv("AGOS_ENV", "production")
    assert store.mode() == "none" and not store.ephemeral_allowed()  # production can never be ephemeral
    monkeypatch.setenv("AGOS_ENV", "dev")
    monkeypatch.delenv(store.EPHEMERAL_ENV)
    assert store.mode() == "none"


async def test_save_without_store_fails_and_is_counted(monkeypatch):
    monkeypatch.setattr(store, "URL", "")
    assert await store.save({"id": "x", "goal": "g", "status": "running", "result": "", "agents_spawned": 0}) is False
    assert store.STATE["consecutive_write_failures"] == 1 and store.STATE["last_write_error"] == "not_configured"


def test_ready_endpoint_not_ready_without_durable_store(monkeypatch):
    monkeypatch.delenv(store.EPHEMERAL_ENV)
    monkeypatch.setattr(store, "URL", "")
    with TestClient(main.app) as c:
        r = c.get("/ready")
    assert r.status_code == 503 and r.json() == {"status": "not_ready"}  # public: no reasons, no config


def test_ready_endpoint_not_ready_in_ephemeral_mode(monkeypatch):
    monkeypatch.setattr(store, "URL", "")
    with TestClient(main.app) as c:
        assert c.get("/ready").status_code == 503
    r = asyncio.run(store.readiness())
    assert r["backend"] == "ephemeral" and not r["durable"] and "ephemeral" in r["reasons"][0]


def test_ready_endpoint_ready_with_reachable_store(db):
    with TestClient(main.app) as c:
        r = c.get("/ready")
    assert r.status_code == 200 and r.json() == {"status": "ready"}


async def test_readiness_read_failure(db):
    db.read_status = 500
    r = await store.readiness()
    assert not r["ready"] and "read failed (http_500)" in r["reasons"][0]


async def test_readiness_connection_failure(db):
    db.down = True
    r = await store.readiness()
    assert not r["ready"] and "ConnectError" in r["reasons"][0]


async def test_readiness_after_repeated_write_failures(db):
    db.write_status = 503
    row = {"id": "x", "goal": "g", "status": "running", "result": "", "agents_spawned": 0}
    for _ in range(store.FAIL_LIMIT):
        assert await store.save(row) is False
    r = await store.readiness()
    assert not r["ready"] and f"last {store.FAIL_LIMIT} run saves failed (http_503)" in r["reasons"]
    db.write_status = 201
    assert await store.save(row) is True  # one good write: the store accepts writes again
    assert (await store.readiness())["ready"]


# --- /ready requires a real durable write + read-back -----------------------------------------------------------

def test_ready_is_503_when_store_reads_but_refuses_writes(db):
    """Owner rule: a read/connect alone is not evidence. Reads answer 200, writes are refused: not ready."""
    db.write_status = 403  # e.g. a read-only key or a permission change
    assert asyncio.run(store.ping()) is True  # the read side is healthy
    with TestClient(main.app) as c:
        r = c.get("/ready")
    assert r.status_code == 503 and r.json() == {"status": "not_ready"}
    d = asyncio.run(store.readiness())
    assert d["reasons"] == ["run store write probe failed (write http_403)"] and d["probe_ok"] is False


def test_ready_is_503_when_write_is_acknowledged_but_not_stored(db):
    db.drop_writes = True  # 2xx on write, nothing stored: only the read-back catches it
    with TestClient(main.app) as c:
        assert c.get("/ready").status_code == 503
    assert "read-back mismatch" in asyncio.run(store.readiness())["reasons"][0]


async def test_ready_probe_writes_and_reads_back_a_fresh_nonce(db):
    assert (await store.readiness())["ready"]
    assert (await store.readiness())["ready"]
    assert len(db.probes) == 2 and db.probes[0]["nonce"] != db.probes[1]["nonce"]  # a new write each time (TTL 0)
    assert sorted(db.probes[1]) == sorted(store.PROBE_DATA_KEYS)  # never an owner: never in any history
    assert db.probes[1]["status"] == store.PROBE_STATUS
    assert store.PROBE_ID not in db.rows and store.STATE["probe_cleanup_error"] == ""  # deleted after the check
    assert not main._RUN_ID.fullmatch(store.PROBE_ID)  # not reachable as a run through the API


async def test_ready_probe_cleanup_failure_keeps_one_row_and_stays_ready(db):
    """The delete is cleanup, not evidence: a failed delete leaves this instance's one row and is recorded."""
    db.delete_status = 403
    for _ in range(3):
        assert (await store.readiness())["ready"]
    assert [k for k in db.rows if k == store.PROBE_ID] == [store.PROBE_ID]
    assert store.STATE["probe_cleanup_error"] == "delete http_403"
    db.delete_status = 204
    assert (await store.readiness())["ready"] and store.PROBE_ID not in db.rows


async def test_ready_probe_outcome_is_reused_within_ttl(db, monkeypatch):
    monkeypatch.setattr(store, "PROBE_TTL", 60)
    assert (await store.readiness())["ready"] and db.posts == 1
    assert (await store.readiness())["ready"] and db.posts == 1  # no write per poll
    await asyncio.gather(*[store.readiness() for _ in range(5)])
    assert db.posts == 1


async def test_ready_stays_503_while_run_saves_fail_even_though_the_probe_succeeds(db, monkeypatch):
    """Review 580-L1: the probe once reset the streak, so "run saves are not failing" held only for PROBE_TTL. Now
    FAIL_LIMIT failed run saves keep /ready at 503 for SAVE_FAIL_WINDOW, every probe succeeding meanwhile."""
    db.write_status = 500
    for i in range(store.FAIL_LIMIT):
        assert await store.save({"id": f"abcabcabc00{i}", "status": "running", "goal": "g", "result": "", "agents_spawned": 0}) is False
    assert store.STATE["last_write_error"] == "http_500"  # real store refusals, not an encode error
    db.write_status = 201
    for _ in range(5):  # PROBE_TTL is 0 in tests: every check is a fresh, successful probe
        r = await store.readiness()
        assert r["ready"] is False and r["probe_ok"] is True
        assert any("run saves failed" in x for x in r["reasons"])
    assert store.STATE["consecutive_write_failures"] == store.FAIL_LIMIT  # the probe does not touch it


async def test_a_successful_run_save_ends_the_failure_streak(db):
    store.STATE.update(consecutive_write_failures=store.FAIL_LIMIT, last_write_failed_at=time.time())
    assert (await store.readiness())["ready"] is False
    assert await store.save({"id": "abcabcabcabc", "status": "running", "goal": "g", "result": "", "agents_spawned": 0}) is True
    assert (await store.readiness())["ready"] and store.STATE["consecutive_write_failures"] == 0


async def test_a_drained_instance_is_ready_again_after_the_window(db, monkeypatch):
    """A drained instance gets no runs, so no run save can end the streak: after SAVE_FAIL_WINDOW the probe decides."""
    store.STATE.update(consecutive_write_failures=store.FAIL_LIMIT,
                       last_write_failed_at=time.time() - store.SAVE_FAIL_WINDOW - 1)
    assert (await store.readiness())["ready"]
    db.write_status = 500  # ... and only if the probe write really works
    assert (await store.readiness())["ready"] is False


async def test_conflicts_are_not_store_failures(db):
    """Review 580-L1: a stale writer's refused saves are conflicts (write_conflicts), not a down store."""
    for i in range(store.FAIL_LIMIT + 2):
        store._conflict(f"abcabcabc00{i}", "test")
    assert store.STATE["consecutive_write_failures"] == 0 and store.STATE["write_conflicts"] == store.FAIL_LIMIT + 2
    assert (await store.readiness())["ready"]


def test_admin_health_reports_durability(db, monkeypatch):
    monkeypatch.setattr(main.admin_api, "require_admin", lambda *a, **k: None)
    with TestClient(main.app) as c:
        d = c.get("/api/admin/health").json()["durability"]
    assert d["backend"] == "supabase" and d["ready"] is True and "KEY" not in json.dumps(d) and "db.example" not in json.dumps(d)


# --- a run is recorded or it does not run ---------------------------------------------------------------------

@pytest.mark.parametrize("failure", ["absent", "connection", "write"])
async def test_run_refused_when_first_save_fails(db, monkeypatch, failure):
    if failure == "absent":
        monkeypatch.setattr(store, "URL", "")
    elif failure == "connection":
        db.down = True
    else:
        db.write_status = 500
    started = []
    monkeypatch.setattr(main.Orchestrator, "execute", lambda self: started.append(1))
    run = await _launch()
    t = main.TASKS.get(run.id)
    if t:
        await t
    assert not started  # nothing executed
    assert run.status == "failed" and run.saved is False and run.error == "durable_store_unavailable"
    assert "nothing was executed" in _why(run)
    types = [e["type"] for e in run.events]
    assert types[-2:] == ["run_refused", "run_finished"] and run.events[-1]["saved"] is False
    assert store.STATE["consecutive_write_failures"] == store.FAIL_LIMIT  # retried before refusing


async def test_run_refused_when_store_reads_but_write_fails_at_start(db, monkeypatch):
    """Owner rule: the run store answers reads, but the first write of a new run fails: refuse to start."""
    db.rows["abcabcabcabc"] = {"id": "abcabcabcabc", "data": {"id": "abcabcabcabc", "owner": OWNER, "status": "done"}}
    db.write_status = 500
    assert await store.ping() is True and (await store.load_checked("abcabcabcabc"))["status"] == "done"
    started = []
    monkeypatch.setattr(main.Orchestrator, "execute", lambda self: started.append(1))
    run = await _launch()
    t = main.TASKS.get(run.id)
    if t:
        await t
    assert not started  # fail closed: nothing executed
    assert run.status == "failed" and run.saved is False and run.error == "durable_store_unavailable"
    assert "http_500" in _why(run) and "nothing was executed" in _why(run)
    assert [e["type"] for e in run.events][-2:] == ["run_refused", "run_finished"]
    assert run.id not in db.rows and store.STATE["reads_failed"] == 0  # reads never failed; the write did


async def test_run_saved_at_start_heartbeat_and_end(db, monkeypatch):
    monkeypatch.setattr(store, "HEARTBEAT", 0.01)
    run = await _launch(llm=FakeLLM(hang=0.02))
    await main.TASKS[run.id]
    assert run.status == "done" and run.saved is True
    statuses = [s for rid, s in db.writes if rid == run.id]
    assert statuses[0] == "running" and statuses[-1] == "done"
    stored = db.rows[run.id]["data"]
    assert stored["status"] == "done" and stored["result"] and stored["receipts"] == run.full()["receipts"]
    assert stored["heartbeat_at"] and stored["owner"] == OWNER


async def test_heartbeat_keeps_a_live_run_from_reading_as_interrupted(db, monkeypatch):
    monkeypatch.setattr(store, "HEARTBEAT", 0.01)
    monkeypatch.setattr(store, "STALE", 0.2)
    run = await _launch(llm=FakeLLM(hang=0.15))
    await asyncio.sleep(0.3)  # longer than STALE: only heartbeats keep the stored row fresh
    beat = db.rows[run.id]["data"]["heartbeat_at"]
    assert store.effective_status({"status": "running", "heartbeat_at": beat}, live=False) == "running"
    main.TASKS[run.id].cancel()
    await asyncio.gather(*[t for t in [main.TASKS.get(run.id)] if t], return_exceptions=True)


# --- no "done" on an unsaved state ------------------------------------------------------------------------------

async def test_final_save_failure_downgrades_done_to_partial():
    r = Run(goal="سؤال", llm_public={})

    async def persist(final=False):
        return not final  # every progress save works; the final one fails (write failure)
    await Orchestrator(r, FakeLLM(), persist=persist).execute()
    assert r.status == "partial" and r.saved is False
    assert r.verdict["persisted"] is False and r.verdict["pass"] is False
    assert "المخزن الدائم" in r.verdict["issues"][0] and "could not be saved" in _why(r)
    assert r.events[-1]["type"] == "run_finished" and r.events[-1]["status"] == "partial"


async def test_final_save_failure_through_launch_is_not_done(db, monkeypatch):
    real_save = store.save

    async def save(data):  # the store stops accepting writes just before the end: every final save fails
        return False if data["status"] != "running" else await real_save(data)
    monkeypatch.setattr(store, "save", save)
    run = await _launch()
    await main.TASKS[run.id]
    assert run.status != "done" and run.saved is False
    assert db.rows[run.id]["data"]["status"] == "running"  # what is stored never claims done


# --- repeated save failure suspends the run -----------------------------------------------------------------

async def test_repeated_heartbeat_failures_suspend_the_run(db, monkeypatch):
    monkeypatch.setattr(store, "HEARTBEAT", 0.01)
    run = await _launch(llm=FakeLLM(hang=5))
    await asyncio.sleep(0.05)
    db.down = True  # connection failure mid-run
    await asyncio.wait_for(main.TASKS[run.id], 3)
    assert run.status == "interrupted" and "consecutive saves failed" in _why(run) and "ConnectError" in _why(run)
    sus = [e for e in run.events if e["type"] == "run_suspended"]
    assert sus and sus[0]["failures"] == store.FAIL_LIMIT
    assert not any(e["type"] == "run_cancelled" for e in run.events)  # not a user cancel
    assert run.saved is False and run.events[-1]["type"] == "run_finished"
    assert db.rows[run.id]["data"]["status"] == "running"  # stored row goes stale -> read as interrupted



async def test_a_conflicting_save_suspends_the_run_at_once_without_overwriting(db, monkeypatch):
    """580-M2: another writer moved the stored rev on; the very next save of this run is refused (one conflict, not
    FAIL_LIMIT failures), the run stops as interrupted with an explicit stale-writer reason, and the newer stored
    state is never overwritten by this process."""
    monkeypatch.setattr(store, "HEARTBEAT", 0.01)
    run = await _launch(llm=FakeLLM(hang=5))
    await asyncio.sleep(0.05)
    db.rows[run.id]["data"]["rev"] = 10_000
    db.rows[run.id]["data"]["note"] = "newer"
    await asyncio.wait_for(main.TASKS[run.id], 3)
    assert run.status == "interrupted" and "stale writer" in _why(run)
    sus = [e for e in run.events if e["type"] == "run_suspended"]
    assert sus and sus[0]["failures"] == 1  # the first conflict stops it, not FAIL_LIMIT failed saves
    assert db.rows[run.id]["data"]["note"] == "newer" and db.rows[run.id]["data"]["rev"] == 10_000
    assert store.STATE["write_conflicts"] >= 1 and run.id in store.conflicted()

# --- read failure ---------------------------------------------------------------------------------------------

def test_unreadable_store_is_503_not_404(db):
    db.read_status = 500
    with TestClient(main.app) as c:
        r = c.get("/api/runs/abcabcabcabc", headers=A)
        r2 = c.post("/api/runs", json={"goal": "x", "resume_from": "abcabcabcabc"}, headers=A)
    assert r.status_code == 503 and r2.status_code == 503


def test_missing_run_is_still_404(db):
    with TestClient(main.app) as c:
        assert c.get("/api/runs/abcabcabcabc", headers=A).status_code == 404


# --- crash / restart / resume ------------------------------------------------------------------------------------

async def test_crash_restart_resume_from_store(db, monkeypatch):
    """Process 1 starts a run and dies without any final save (crash). Process 2 (fresh memory) reads the stored
    row, sees it interrupted, claims the continuation once, resumes, and the continuation ends done and stored."""
    monkeypatch.setattr(store, "HEARTBEAT", 0.01)
    first = await _launch(llm=FakeLLM(hang=5))
    await asyncio.sleep(0.05)
    assert db.rows[first.id]["data"]["status"] == "running"
    task = main.TASKS[first.id]
    db.down = True  # crash: from here nothing of process 1 reaches the store (no final save, no shutdown save)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    main.RUNS.clear()
    main.TASKS.clear()
    db.down = False
    assert db.rows[first.id]["data"]["status"] == "running"  # the last durable write before the crash
    db.rows[first.id]["data"]["heartbeat_at"] = time.time() - store.STALE - 1  # ...and time passes

    # process 2
    prior = await store.load_checked(first.id)
    assert prior and store.effective_status(prior, live=False) == "interrupted"
    prior = {**prior, "status": "interrupted"}
    second = await _launch(prior=prior)
    await main.TASKS[second.id]
    assert second.status == "done" and second.saved is True and second.resumed_from == first.id
    assert db.rows[second.id]["data"]["status"] == "done"
    assert db.rows[first.id]["data"]["resumed_by"] == second.id  # claim recorded durably
    with pytest.raises(main.ContinuationTaken):  # a second process cannot continue it again
        await _launch(prior=prior)


async def test_claim_continuation_is_exclusive_and_fails_closed(db):
    db.rows["p1"] = {"id": "p1", "data": {"id": "p1", "status": "interrupted", "resumed_by": None}}
    assert await store.claim_continuation("p1", "n1") is True
    assert await store.claim_continuation("p1", "n2") is False  # taken
    assert await store.claim_continuation("p1", "n1") is True  # relaunch of the same continuation
    db.rows["p2"] = {"id": "p2", "data": {"id": "p2", "status": "interrupted", "resumed_by": None}}
    db.write_status = 500
    assert await store.claim_continuation("p2", "n3") is False  # unrecorded claim is no claim
    db.write_status, db.down = 201, True
    assert await store.claim_continuation("p2", "n3") is False  # store unreachable: no claim
    db.down = False
    assert db.rows["p2"]["data"]["resumed_by"] is None


async def test_shutdown_saves_interrupted_runs(db):
    run = await _launch(llm=FakeLLM(hang=5))
    await asyncio.sleep(0.05)
    await main.shutdown_runs(wait=2)
    assert run.status == "interrupted" and run.saved is True
    assert db.rows[run.id]["data"]["status"] == "interrupted"


# --- 580-M3: no external side effect between a failed save and the next good one ----------------------------------

def _spec(side):
    from app import tool_registry as reg
    return reg.ToolSpec(f"mcp:f4.{side}", "f4", {"type": "object", "properties": {"x": {"type": "string"}}},
                        "mcp:f4", "auto", side, frozenset({"researcher"}), server="f4", remote_name=side)


def _call(spec, run_id):
    from app import approvals, tool_contract
    calls = []

    async def runner(s, a):
        calls.append(s.name)
        return "ok"

    async def go():
        tok = approvals.RUN_ID.set(run_id)
        try:
            return await tool_contract.run(spec, {"x": "y"}, runner), tool_contract.LAST_STATUS.get()
        finally:
            approvals.RUN_ID.reset(tok)
    return asyncio.run(go()), calls


@pytest.fixture
def tools_dir(tmp_path, monkeypatch):
    from app import tool_contract
    monkeypatch.setenv("AGOS_TOOLS_DIR", str(tmp_path))
    tool_contract.reset_counts()
    yield
    tool_contract.reset_counts()


@pytest.mark.parametrize("side", ["write_external", "message", "money"])
def test_external_effect_refused_while_the_run_state_is_unsaved(side, db, tools_dir):
    rid = "f4m3unsaved1"
    store.begin_writer(rid)
    store.mark_unsaved(rid)
    (text, status), calls = _call(_spec(side), rid)
    assert calls == [] and status == "refused" and "غير محفوظة" in text  # the runner never ran
    store.begin_writer(rid)  # cleared (as by a good save): the same call now reaches the runner
    (text, status), calls = _call(_spec(side), rid)
    assert calls == [f"mcp:f4.{side}"]


@pytest.mark.parametrize("side", ["read", "compute"])
def test_read_and_compute_tools_are_not_blocked_by_an_unsaved_state(side, db, tools_dir):
    rid = "f4m3unsaved2"
    store.begin_writer(rid)
    store.mark_unsaved(rid)
    (_, status), calls = _call(_spec(side), rid)
    assert calls == [f"mcp:f4.{side}"] and status != "refused"
    store.begin_writer(rid)


def test_a_failed_save_blocks_effects_at_once_and_a_good_save_unblocks(db, tools_dir):
    rid = "f4m3saves001"
    row = {"id": rid, "goal": "g", "status": "running", "result": "", "agents_spawned": 0}
    store.begin_writer(rid)
    assert asyncio.run(store.save(row)) is True and store.effects_blocked(rid) == ""
    db.write_status = 503
    assert asyncio.run(store.save(row)) is False
    assert store.effects_blocked(rid)  # the FIRST failed save blocks: not after FAIL_LIMIT
    (_, status), calls = _call(_spec("message"), rid)
    assert calls == [] and status == "refused"
    db.write_status = 201
    assert asyncio.run(store.save(row)) is True and store.effects_blocked(rid) == ""
    (_, status), calls = _call(_spec("message"), rid)
    assert calls == ["mcp:f4.message"]


def test_a_conflicted_run_stays_blocked_and_never_writes_again(db, tools_dir):
    rid = "f4m3confl001"
    row = {"id": rid, "goal": "g", "status": "running", "result": "", "agents_spawned": 0}
    store.begin_writer(rid)
    assert asyncio.run(store.save(row)) is True
    db.rows[rid]["data"]["rev"] = 99  # another writer moved the stored rev on
    assert asyncio.run(store.save(row)) is False and rid in store.conflicted()
    n = len(db.writes)
    assert asyncio.run(store.save(row)) is False and len(db.writes) == n  # no request overwrites the newer state
    assert "another writer" in store.effects_blocked(rid)
    (_, status), calls = _call(_spec("write_external"), rid)
    assert calls == [] and status == "refused"
    store.begin_writer(rid)


def test_ephemeral_test_mode_is_not_blocked_and_production_cannot_reach_it(monkeypatch):
    """The test-only ephemeral mode (no store) tolerates failed saves as before; with a store configured it never
    applies, so an unsaved durable run is always blocked."""
    rid = "f4m3ephem001"
    store.mark_unsaved(rid)
    if store.mode() == "ephemeral":
        assert store.effects_blocked(rid) == ""
    monkeypatch.setattr(store, "enabled", lambda: True)
    assert store.mode() == "supabase" and store.effects_blocked(rid)
