import os
import pytest

from app import tools


@pytest.fixture(autouse=True)
def _fresh_search_state(monkeypatch):
    """Search results are cached and DuckDuckGo is gated process-wide; tests must not see each other's."""
    tools._cache.clear()
    monkeypatch.setitem(tools._ddg_gate, "cool_until", 0.0)
    monkeypatch.setitem(tools._ddg_gate, "next", 0.0)
    monkeypatch.setitem(tools._ddg_gate, "lock", None)
    monkeypatch.setattr(tools, "AUTO_READ", 0)

    async def no_news(query):  # no network in tests; a test that needs news results patches this itself
        return []
    monkeypatch.setattr(tools, "_gnews", no_news)
    monkeypatch.setattr(tools, "_real_tavily", tools._tavily, raising=False)
    monkeypatch.setattr(tools, "_tavily", no_news)
    monkeypatch.setitem(tools._tavily_gate, "cool_until", 0.0)
    for p in tools.registry.REGISTRY.values():  # circuit breakers and counters are process-wide too
        p.fails, p.open_until, p.last_error = 0, 0.0, ""
        p.stats = {k: 0 for k in p.stats}
    from app import tool_contract
    with tool_contract._LOCK:  # per-run tool call counts: tests without a run id share "adhoc"; each test is its own run
        tool_contract._CALLS.clear()
    yield
    tools._cache.clear()


@pytest.fixture(autouse=True)
def _ephemeral_tool_log(monkeypatch):
    """Most tests have no data directory: the tool usage log may stay in memory here, and only here (the flag is
    honoured inside a pytest process only; app/tool_contract.py ephemeral_log_allowed). Tests of the fail-closed
    rule delete it."""
    from app import receipts, tool_contract
    monkeypatch.setenv(tool_contract.EPHEMERAL_ENV, "1")
    # durable receipts are keyed (review 581-H2): without an integrity key none is written (fail closed). Tests that
    # do not configure a key sign with a fixed test key (app/receipts.py _test_signer: honoured only together with
    # tool_contract.ephemeral_log_allowed()); tests of a missing key unset this.
    monkeypatch.setenv(receipts.TEST_KEY_ENV, "1")
    receipts._MAC_OK.clear()
    # unit tests that set a run id without an orchestrator run get an in-memory run ledger (app/receipts.py
    # _test_run_ledger); tests/test_central_receipts.py unsets this to test the fail-closed rule itself
    monkeypatch.setenv(receipts.TEST_AUTO_LEDGER_ENV, "1")
    receipts._TEST_RUN_LEDGERS.clear()
    from app import approvals
    # no run ledger or run id left over from an earlier test (it would be another run's)
    ltok, rtok = receipts.LEDGER.set(None), approvals.RUN_ID.set("")
    yield
    approvals.RUN_ID.reset(rtok)
    receipts.LEDGER.reset(ltok)
    receipts._TEST_RUN_LEDGERS.clear()


@pytest.fixture(autouse=True)
def _research_manager_off(monkeypatch):
    """Older tests drive agents with scripted models; the research manager is enabled only by tests that test it."""
    from app.research import manager
    monkeypatch.setattr(manager, "ENABLED", False)
    yield


@pytest.fixture(autouse=True)
def _own_run_effects(tmp_path, monkeypatch):
    """The side-effect ledger (app/effects.py) and the in-process continuation claims are per test."""
    from app import effects, store
    monkeypatch.setenv("AGOS_EFFECTS_PATH", str(tmp_path / "effects" / "run_effects.sqlite3"))
    effects.reset()
    store._CLAIMS.clear()
    yield
    effects.reset()
    store._CLAIMS.clear()


@pytest.fixture(autouse=True)
def _no_fake_server_outlives_its_test():
    """Fake Telegram servers of the process tests (tests/test_tg_restart_process.py, also used by the Postgres
    tests) are shut down after each test, even a failed one; none may be left serving."""
    yield
    import sys
    # pytest loads the module as `test_tg_restart_process` (no tests/__init__.py); the Postgres tests import it again
    # as `tests.test_tg_restart_process`: two module objects, two LIVE lists, both are cleaned
    for name in ("test_tg_restart_process", "tests.test_tg_restart_process"):
        mod = sys.modules.get(name)
        if mod is None:
            continue
        for app_ in mod.App.LIVE:  # a test that failed before its kill9(): its process must not reach the next test
            if app_.proc and app_.proc.poll() is None:
                app_.proc.kill()
                app_.proc.wait(10)
        mod.App.LIVE.clear()
        for fake in list(mod.FakeTelegram.LIVE):
            fake.close()
    import threading
    assert not [t.name for t in threading.enumerate() if t.name.startswith("fake-telegram:")]


@pytest.fixture(autouse=True)
def _own_telegram_state(tmp_path, monkeypatch):
    """Durable Telegram state (app/tg_state.py) goes to this test's own file, never to /data or another test's."""
    from app import telegram, tg_state
    monkeypatch.setenv("AGOS_TG_STATE_PATH", str(tmp_path / "tg-state" / "telegram_state.sqlite3"))
    tg_state.reset()
    telegram._WAITERS.clear()
    telegram._WATCH.clear()
    telegram._PRIOR.clear()
    yield
    tg_state.reset()


@pytest.fixture(autouse=True)
def _hybrid_memory_isolated(monkeypatch):
    """Vector/graph memory (app/memory_hybrid.py): the deterministic hash embedder and a fresh in-process backend per
    test. Tests of the neural model opt in themselves (tests/test_memory_hybrid.py, AGOS_REQUIRE_EMBED)."""
    from app import memory_hybrid
    monkeypatch.setenv("AGOS_EMBEDDER", "hash")
    memory_hybrid.reset_embedder()
    monkeypatch.setattr(memory_hybrid.HYBRID, "_local", memory_hybrid.LocalBackend())
    memory_hybrid.HYBRID._probe.update(at=0.0, ok=False, reason="not checked")
    yield
    memory_hybrid.reset_embedder()
def _tool_contract_isolated(monkeypatch):
    """Per-run call counters and the in-memory usage log are process-wide; retries do not sleep in tests."""
    from app import tool_contract
    monkeypatch.setenv("AGOS_TOOL_BACKOFF_SCALE", "0")
    tool_contract.reset_counts()
    yield
    tool_contract.reset_counts()
