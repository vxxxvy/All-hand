"""Directive 11 B4 (D-0156): a time bound in a test is measured in CPU seconds, not on the wall clock.

A wall-clock bound («finished in under 1 s») also measures the machine: on a shared CI runner, or under
`pytest -n 2` on two cores, a linear scan can wait on the scheduler longer than its bound and fail although it
did no more work (tests/test_o4b_obfuscated_crisis.py::test_bounded_time, D-0156). The CPU time of this process
and of the child processes it waited for grows only with the work done, so the bound keeps its meaning: a quadratic
scan or a huge integer still spends its seconds in CPU and still fails.

Only for bounds on work done in this process (or in a child it waits for). A bound on waiting (an event loop that
must stay free, a timeout that must fire, calls that must overlap) is not CPU time and is not measured with this.
tests/test_no_wall_clock_thresholds.py keeps the list of those."""
from __future__ import annotations

import resource
import time


def cpu_seconds() -> float:
    """CPU seconds (user + system) of this process, all its threads, and its waited-for children."""
    ch = resource.getrusage(resource.RUSAGE_CHILDREN)
    return time.process_time() + ch.ru_utime + ch.ru_stime
