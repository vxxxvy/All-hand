"""D-0052 (متوسط): app/main.py:create_run checks MAX_RUNS_PER_OWNER (README: «تشغيلان متزامنان افتراضيًا») against
RUNS, then awaits (_resumable/_own_run, and launch() awaits router.decide in a thread) before the run is put in RUNS
and before _QUOTA records it. Requests sent together all pass the check: on 4418cb0b, 20 concurrent POST /api/runs
from one client key were all admitted (202) with the cap at 2. Ledger: ledger/defects.jsonl."""
import asyncio
import time

import httpx
import pytest

from app import main, router


@pytest.fixture
def no_network(monkeypatch):
    async def refuse(self, request, *a, **k):
        raise httpx.ConnectError("adversarial test: no network", request=request)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", refuse)


def test_concurrent_runs_respect_the_per_owner_cap(monkeypatch, no_network):
    monkeypatch.setattr(main, "MAX_RUNS_PER_OWNER", 2)
    real = router.decide

    def slow(goal, *a, **k):          # a realistic routing time; the check-then-act window is this await
        time.sleep(0.05)
        return real(goal, *a, **k)
    monkeypatch.setattr(router, "decide", slow)
    saved, savedq = dict(main.RUNS), dict(main._QUOTA)
    main.RUNS.clear()
    main._QUOTA.clear()

    async def go():
        tr = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=tr, base_url="http://testserver") as c:
            rs = await asyncio.gather(*(c.post("/api/runs", json={"goal": f"write a short plan number {i}"},
                                               headers={"X-Client-Key": "cli_" + "r" * 32}) for i in range(20)))
        return [r.status_code for r in rs]
    try:
        codes = asyncio.run(go())
    finally:
        for t in list(main.TASKS.values()):
            t.cancel()
        main.RUNS.clear(); main.RUNS.update(saved)
        main._QUOTA.clear(); main._QUOTA.update(savedq)
    assert codes.count(202) <= 2, codes
