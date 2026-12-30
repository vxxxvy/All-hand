"""D-0059: no request body was bounded. An anonymous POST /api/auth/request with a 60 MB body was read and parsed in
full (about 60 MB of server memory each, before any route or field limit), whether or not sign-in is configured."""
import asyncio

import httpx

from app import main

BIG = 8 * 1024 * 1024


def _post(content, headers=None):
    async def go():
        tr = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=tr, base_url="https://testserver") as c:
            return await c.post("/api/auth/request", content=content,
                                headers={"content-type": "application/json", **(headers or {})})
    return asyncio.run(go())


def test_a_declared_large_body_is_refused():
    r = _post(b'{"telegram_id":"123","pad":"' + b"A" * BIG + b'"}')
    assert r.status_code == 413


def test_a_streamed_large_body_is_refused_without_reading_it_all():
    sent = [0]

    async def chunks():
        for _ in range(64):  # 64 MiB offered, chunked (no Content-Length)
            sent[0] += 1
            yield b"A" * (1024 * 1024)
    r = _post(chunks())
    assert r.status_code == 413
    assert sent[0] < 64


def test_an_ordinary_body_still_reaches_the_route():
    r = _post(b'{"telegram_id":"123"}')
    assert r.status_code != 413
