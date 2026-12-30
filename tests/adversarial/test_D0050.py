"""D-0050 (متوسط): app/tools.py:_jellykit_dispatch runs a calculator through asyncio.to_thread so that «a slow
pure-compute call must not stall every other request» (audit H-4). A non-integer Decimal power at the 2500-digit
precision set by calculators._safe runs ~0.5 s inside libmpdec, which holds the GIL, so the event loop stood still for
the whole call (measured 0.40-0.59 s per call on 4418cb0b). Ledger: ledger/defects.jsonl."""
import asyncio
import time

import pytest

from app.jellykit import calculators as C

CASES = [("exponent_calculator", {"base": "2", "exponent": "0.5"}),
         ("exponent_calculator", {"base": "1.2345678901", "exponent": "0.1234567891"}),
         ("cagr_calculator", {"begin": "3", "end": "7", "years": "3"}),
         ("compound_interest", {"principal": "1000", "rate": "5", "times": "12", "years": "2.5"})]


@pytest.mark.parametrize("name,args", CASES)
def test_a_calculator_in_a_thread_does_not_stall_the_event_loop(name, args):
    fn = C._safe(C._IMPL[name])

    async def go():
        task = asyncio.create_task(asyncio.to_thread(fn, args))
        worst = 0.0
        while not task.done():
            s = time.perf_counter()
            await asyncio.sleep(0.005)
            worst = max(worst, time.perf_counter() - s - 0.005)
        return task.result(), worst
    out, worst = asyncio.run(go())
    assert not out.startswith("خطأ"), out
    assert worst < 0.1, f"event loop stalled {worst:.3f} s"


def test_the_printed_value_is_unchanged():
    f = C._safe(C._IMPL["exponent_calculator"])
    assert f({"base": "2", "exponent": "0.5"}).endswith("= 1.414214")
    assert f({"base": "2", "exponent": "100"}).endswith("= 1267650600228229401496703205376")  # integer powers stay exact
    assert C._safe(C._IMPL["cagr_calculator"])({"begin": "100", "end": "200", "years": "5"}).endswith("= 14.87%")
