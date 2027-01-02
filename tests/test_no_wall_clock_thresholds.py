"""Directive 11 B4 (D-0156): no test compares a wall-clock duration with a fixed bound, except the ones listed
below, each of which bounds waiting rather than work. A bound on work uses tests/cpu_clock.py cpu_seconds().

The scan: every test function that reads time.time(), time.perf_counter() or time.monotonic(), and every assert in
it that compares (<, <=, >, >=) a clock reading, or a name assigned from one, with a numeric constant."""
from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CLOCKS = {"time", "perf_counter", "monotonic"}

# file :: function -> why the bound is on the wall clock (the thing tested is waiting, or a clock value, not work)
WAITING = {
    "tests/adversarial/test_D0050.py::test_a_calculator_in_a_thread_does_not_stall_the_event_loop":
        "the event loop's largest gap while a calculator runs in a thread: a stall is wall time, not CPU",
    "tests/test_embedder_event_loop.py::test_status_never_loads_the_model":
        "the model load is a sleep in the test double: CPU time would not see it",
    "tests/test_embedder_event_loop.py::test_admin_health_answers_while_the_model_is_cold":
        "/health must answer while a cold load sleeps in another thread: a wait",
    "tests/test_embedder_event_loop.py::test_warm_up_is_opt_in_and_off_the_loop":
        "/health must answer while a warm-up sleeps in another thread: a wait",
    "tests/test_pg_stack_settle.py::test_settled_waits_for_a_reload_that_a_lock_holds_back_although_the_table_already_answers":
        "settled() must wait for a lock held for seconds (a lower bound) and return soon after it is released",
    "tests/test_pg_stack_settle.py::test_settled_returns_quickly_when_nothing_is_pending":
        "a poll loop that must not wait out its timeout: a wait",
    "tests/test_toolsmith_runtime.py::test_timeout_reports_and_leaves_no_container":
        "the container timeout must fire: a wait",
    # a clock value compared with the clock, not a duration
    "tests/test_approvals_recovery_all_kinds.py::test_start_lease_covers_the_execution_budget":
        "lease_until >= (clock read before the call) + budget: a lower bound that load cannot break",
    "tests/test_f4_probe_postgres.py::test_probe_row_holds_exactly_the_documented_non_sensitive_fields":
        "the probe's timestamp is within 60 s of now",
    "tests/test_jellykit_calculators.py::test_unix_timestamp_with_empty_date_reads_the_clock":
        "the tool's timestamp lies between two clock reads around the call",
    "tests/test_providers_router.py::test_all_providers_spent_pauses_with_the_earliest_return":
        "resume_after is an epoch within 3 h of now",
}


def _clock_call(node) -> bool:
    return any(isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute) and c.func.attr in CLOCKS
               and isinstance(c.func.value, ast.Name) and c.func.value.id == "time" for c in ast.walk(node))


def _uses(node, names) -> bool:
    return _clock_call(node) or any(isinstance(x, ast.Name) and x.id in names for x in ast.walk(node))


def wall_clock_bounds(root: Path = ROOT) -> dict[str, list[int]]:
    found: dict[str, list[int]] = {}
    for p in sorted((root / "tests").rglob("*.py")):
        tree = ast.parse(p.read_text(encoding="utf-8"))
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) or not _clock_call(fn):
                continue
            timed: set[str] = set()
            for _ in range(3):  # t = clock(); took = clock() - t; ...
                for a in ast.walk(fn):
                    if isinstance(a, ast.Assign) and _uses(a.value, timed):
                        timed |= {x.id for t in a.targets for x in ast.walk(t) if isinstance(x, ast.Name)}
            for a in ast.walk(fn):
                if not isinstance(a, ast.Assert):
                    continue
                for c in ast.walk(a.test):
                    if not (isinstance(c, ast.Compare)
                            and any(isinstance(o, (ast.Lt, ast.LtE, ast.Gt, ast.GtE)) for o in c.ops)):
                        continue
                    sides = [c.left, *c.comparators]
                    if any(_uses(s, timed) for s in sides) and any(
                            isinstance(x, ast.Constant) and type(x.value) in (int, float) for s in sides for x in ast.walk(s)):
                        key = f"{p.relative_to(root).as_posix()}::{fn.name}"
                        found.setdefault(key, []).append(a.lineno)
                        break
    return found


def test_every_wall_clock_bound_is_a_listed_wait():
    found = wall_clock_bounds()
    unlisted = {k: v for k, v in found.items() if k not in WAITING}
    assert unlisted == {}, ("a wall-clock bound on work: measure it with tests.cpu_clock.cpu_seconds()", unlisted)


def test_every_listed_wait_still_exists():
    found = wall_clock_bounds()
    assert sorted(set(WAITING) - set(found)) == []


def test_the_scan_sees_each_form(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_x.py").write_text(
        "import time\n"
        "def test_a():\n    t = time.perf_counter()\n    assert time.perf_counter() - t < 1.0\n"
        "def test_b():\n    t0 = time.time()\n    took = time.time() - t0\n    assert took < 0.5, took\n"
        "def test_c():\n    s = time.monotonic()\n    assert 'x' and time.monotonic() - s < 10\n"
        "def test_cpu():\n    from tests.cpu_clock import cpu_seconds\n    t = cpu_seconds()\n    assert cpu_seconds() - t < 1.0\n"
        "def test_no_bound():\n    t = time.time()\n    assert t\n",
        encoding="utf-8")
    assert sorted(wall_clock_bounds(tmp_path)) == ["tests/test_x.py::test_a", "tests/test_x.py::test_b",
                                                   "tests/test_x.py::test_c"]


def test_cpu_seconds_counts_work_and_not_sleep():
    import time
    from tests.cpu_clock import cpu_seconds
    t = cpu_seconds()
    time.sleep(0.3)
    slept = cpu_seconds() - t
    t = cpu_seconds()
    n = 0
    while cpu_seconds() - t < 0.2:
        n += 1
    assert slept < 0.1 and n > 0
