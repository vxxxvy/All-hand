"""D-0049 (متوسط): app/auth.py verify() checks the per-network fail window (10) and the per-challenge try count
(CODE_TRIES=5) *before* it awaits the in-flight delivery of the code, then compares the guess after the wait. Requests
that arrive while the code is still being sent all pass both checks, so the documented guessing budget
(module docstring: «DAY_MAX × CODE_TRIES guesses a day against 10^8») does not hold: every concurrent request gets
one comparison. Ledger: ledger/defects.jsonl."""
import asyncio

import pytest
from fastapi import BackgroundTasks, HTTPException, Response
from starlette.requests import Request

from app import auth, telegram, vault


def _req(ip="203.0.113.5"):
    return Request({"type": "http", "method": "POST", "path": "/api/auth/verify", "headers": [],
                    "client": (ip, 1234), "scheme": "https", "server": ("testserver", 443), "query_string": b""})


@pytest.fixture()
def owner(tmp_path, monkeypatch):
    monkeypatch.setenv("AGOS_VAULT_PATH", str(tmp_path / "v.json"))
    monkeypatch.setenv("AGOS_BYOK_KEK", "k" * 40)
    vault.put("TELEGRAM_BOT_TOKEN", "123456:" + "A" * 35, "t")
    vault.put("OWNER_TELEGRAM_ID", "555000111", "t")
    for t in (auth._CODE, auth._REQS, auth._FAILS, auth._IP_SENT, auth._LAST):
        t.clear()
    auth._SENT.clear()
    sent = []

    async def send(chat, text, **k):
        sent.append(text)
        await asyncio.sleep(0.5)          # Telegram answering in half a second: a normal delivery time
        return {"ok": True}
    monkeypatch.setattr(telegram, "send", send)
    return sent


def test_concurrent_guesses_during_delivery_exceed_the_try_budget(owner):
    async def go():
        bg = BackgroundTasks()
        rq = await auth.request_code(auth.RequestIn(telegram_id="555000111"), _req(), bg)
        deliver = asyncio.create_task(bg())               # the response is gone; the code is being sent
        await asyncio.sleep(0)

        async def guess(i):
            body = auth.VerifyIn(telegram_id="555000111", code=f"{i:08d}", challenge=rq["challenge"])
            try:
                await auth.verify(body, _req(), Response())
                return "ok"
            except HTTPException as e:
                return str(e.detail)
        out = await asyncio.gather(*(guess(i) for i in range(200)))
        await deliver
        return out
    out = asyncio.run(go())
    compared = [o for o in out if o == "ok" or o.startswith("الرمز غير صحيح")]
    # one challenge may be tried CODE_TRIES times, and a network at most 10 times in the window
    assert len(compared) <= auth.CODE_TRIES, f"{len(compared)} guesses compared against one code"
