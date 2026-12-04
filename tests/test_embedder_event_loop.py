"""The embedding model loads off the event loop (app/memory_hybrid.py embedder_async, loaded_embedder).

Root cause of the CI flake in tests/test_tg_restart_process.py (httpx.ReadTimeout on /api/admin/health, run
47334739648): HYBRID.status() called embedder(), which constructs the fastembed model synchronously. Without a baked
cache that is a download; with one it is seconds of CPU. Either way every other request of the process waited.
"""
import asyncio
import time

import pytest
from fastapi.testclient import TestClient

from app import memory_hybrid as mh
from app.main import app
from tests.test_approvals import H, env  # noqa: F401

SLOW = 2.0


@pytest.fixture
def slow_model(monkeypatch):
    loads = []

    class Slow:
        name, dim = mh.FAST_MODEL, mh.DIM

        def __init__(self):
            loads.append(1)
            time.sleep(SLOW)  # a download or a cold ONNX load

        def embed(self, texts):
            return [[1.0] + [0.0] * (mh.DIM - 1) for _ in texts]
    monkeypatch.setenv("AGOS_EMBEDDER", "auto")
    monkeypatch.setattr(mh, "FastEmbedder", Slow)
    mh.reset_embedder()
    yield loads
    mh.reset_embedder()


def test_status_never_loads_the_model(slow_model):
    t = time.monotonic()
    st = mh.HYBRID.status()
    assert time.monotonic() - t < 0.5 and slow_model == []
    assert st["embedder"] is None and "not loaded yet" in st["embedder_note"]


def test_loading_does_not_block_the_event_loop(slow_model):
    async def go():
        ticks, done = [], asyncio.Event()

        async def ticker():
            while not done.is_set():
                ticks.append(time.monotonic())
                await asyncio.sleep(0.05)
            ticks.append(time.monotonic())
        t = asyncio.create_task(ticker())
        await asyncio.sleep(0.1)  # the ticker is running before the load starts
        vec = await mh.embed(["اختبار"])
        done.set()
        await t
        return vec, ticks
    vec, ticks = asyncio.run(go())
    assert vec and len(vec[0]) == mh.DIM and slow_model == [1]
    gaps = [b - a for a, b in zip(ticks, ticks[1:])]
    assert len(ticks) > 10 and max(gaps) < 0.5  # the loop kept running during the 2 s load
    assert mh.HYBRID.status()["embedder"] == mh.FAST_MODEL  # loaded now: reported


def test_admin_health_answers_while_the_model_is_cold(env, slow_model):  # noqa: F811
    with TestClient(app) as c:
        t = time.monotonic()
        r = c.get("/api/admin/health", headers=H)
        assert r.status_code == 200 and time.monotonic() - t < SLOW / 2
        assert r.json()["memory"]["hybrid"]["embedder"] is None
    assert slow_model == []


def test_warm_up_is_opt_in_and_off_the_loop(env, slow_model, monkeypatch):  # noqa: F811
    monkeypatch.setenv("AGOS_EMBED_WARM", "1")
    with TestClient(app) as c:
        t = time.monotonic()
        assert c.get("/health").status_code == 200 and time.monotonic() - t < SLOW / 2
        end = time.time() + 10
        while not slow_model or not mh._EMB["tried"]:
            assert time.time() < end
            time.sleep(0.05)
        while mh.HYBRID.status()["embedder"] is None and time.time() < end:
            time.sleep(0.05)
        assert mh.HYBRID.status()["embedder"] == mh.FAST_MODEL and slow_model == [1]
