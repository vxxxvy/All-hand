import os
import pytest

# An unset AGOS_ENV now means production (app/bootstrap.py, review 2026-12-29). The suite names its environment
# explicitly; tests of production behaviour set AGOS_ENV=production themselves.
os.environ.setdefault("AGOS_ENV", "dev")

# REVIEW_19 R19-3 (D-0180): the suite does not read the state or the key of whoever runs it. Before app/ is imported,
# every process (each xdist worker is one) gets its own data directory, whatever AGOS_VAULT_PATH the caller set, and
# AGOS_BYOK_KEK is dropped. A test that needs another directory or a KEK sets it itself (monkeypatch), as before;
# tests/test_suite_env_isolation.py checks this with all-us's command (a directory as AGOS_VAULT_PATH, a 48-char KEK).
import tempfile as _tempfile  # noqa: E402

_WORKER_DATA = _tempfile.mkdtemp(prefix=f"agos-test-{os.environ.get('PYTEST_XDIST_WORKER', 'main')}-")
os.environ["AGOS_VAULT_PATH"] = os.path.join(_WORKER_DATA, "vault.json")
os.environ.pop("AGOS_BYOK_KEK", None)

from app import tools  # noqa: E402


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


def reset_tool_pins() -> None:
    """F-14 / REVIEW_14 §3-1: app/ fixes the tools directory at its first read and AGOS_ENV at import, for the life of
    the process, and has no function to undo either. Each test names its own data directory and environment, so the
    tests reset the two closures here, and only here (tests/adversarial/test_F14.py checks app/ has no such function)."""
    import os
    from app import tool_contract
    for cell in tool_contract.pin_tools_dir.__closure__ or ():
        if isinstance(cell.cell_contents, list):
            cell.cell_contents.clear()
    for cell in tool_contract.agos_env_changed.__closure__ or ():
        if isinstance(cell.cell_contents, tuple):
            cell.cell_contents = (os.environ.get("AGOS_ENV", ""),)


@pytest.fixture
def tool_pins_reset():
    """For a test that names another tools directory or AGOS_ENV after it started: call it after the change."""
    return reset_tool_pins


@pytest.fixture(autouse=True)
def _fresh_tools_dir():
    """F-14: the tools directory is fixed at its first read; each test names its own (AGOS_VAULT_PATH in tmp_path)."""
    reset_tool_pins()


@pytest.fixture(autouse=True)
def _fresh_admin_failures():
    """The global wrong-admin-code window (report 9, H-4) is process-wide; tests must not see each other's."""
    from app import admin
    admin._FAILS_ALL.clear()


@pytest.fixture(autouse=True)
def _open_mode_opt_in(monkeypatch):
    """Without sign-in configured the API is closed (audit 2026-12-27 H-4). Most tests exercise the API without the
    Telegram sign-in and opt in to the development open mode here; tests/test_auth.py checks the closed default."""
    monkeypatch.setenv("AGOS_OPEN_MODE", "1")
    # one test key starts many runs; tests/test_audit_2026_12_27.py checks the per-owner cap itself
    from app import main
    monkeypatch.setattr(main, "MAX_RUNS_PER_OWNER", 10**6)
    monkeypatch.setattr(main, "SEARCH_PER_MIN", 10**6)
    main._SEARCH_RATE.clear()
    main._SEARCH_ACTIVE.clear()


@pytest.fixture(autouse=True)
def _local_exec_opt_in(monkeypatch):
    """The local run_python fallback is off by default (audit C-6/H-5). Tests that run code without a sandbox opt
    in here; tests/test_audit_regressions.py checks the default."""
    monkeypatch.setenv("AGOS_LOCAL_EXEC", "1")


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
def _ephemeral_runs(monkeypatch):
    """Most tests have no run store: runs may stay in memory here, and only here, labelled "ephemeral"
    (app/store.py ephemeral_allowed: flag + pytest + non-production AGOS_ENV). Tests of the fail-closed rule
    (tests/test_f4_durability.py) delete it. Store health counters start clean for every test."""
    from app import store
    monkeypatch.setenv(store.EPHEMERAL_ENV, "1")
    monkeypatch.setattr(store, "RETRY_DELAY", 0)
    monkeypatch.setattr(store, "PROBE_TTL", 0)  # every readiness check probes; tests of the cache set it
    monkeypatch.setattr(store, "STATE", {**store.STATE, "writes_ok": 0, "writes_failed": 0,
                                         "consecutive_write_failures": 0, "last_write_ok_at": None,
                                         "last_write_error": "", "last_write_failed_at": None,
                                         "stale_probes_removed": 0, "reads_failed": 0, "last_read_error": "",
                                         "probe_ok": None, "probe_at": None, "probe_error": "", "probe_failures": 0,
                                         "probe_cleanup_error": ""})
    yield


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
    store.reset_writers()
    yield
    effects.reset()
    store._CLAIMS.clear()
    store.reset_writers()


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


@pytest.fixture
def manifest_lists_external_tools(monkeypatch):
    """For tests of the layers AFTER registration (MCP protocol, grant binding, toolsmith lifecycle): their MCP and
    generated tools count as listed in app/tool_manifest.json, as if a reviewed PR had added them. Builtins are still
    checked against the real manifest. The manifest itself is tested without this, in tests/test_tool_manifest.py."""
    from app import tool_registry as reg
    orig = reg.listed
    monkeypatch.setattr(reg, "listed", lambda spec: None if spec.is_external else orig(spec))
