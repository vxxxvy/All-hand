"""Abuse simulation against the exec guard with a slow fake sandbox: bursts from one visitor, many visitors at once,
quota exhaustion, a token shared across many addresses, and a load spike that trips the breaker mid-burst."""
import asyncio

import pytest

from app import exec_guard as g
from app import tools
from tests.test_exec_guard import CALM, FakeBox, guard, token_ident  # noqa: F401  (fixture)


async def call_as(ident, code="x"):
    g.IDENTITY.set(ident)  # each task has its own context, as each AGOS run does
    return await tools.run_python(code)


def reasons(outs):
    out = {}
    for o in outs:
        k = o.split("exec_guard:")[1].split()[0] if "exec_guard:" in o else ("ok" if o.startswith("exit=0") else o[:40])
        out[k] = out.get(k, 0) + 1
    return out


def test_burst_from_one_visitor(guard):
    guard.delay = 0.2
    _, ident = token_ident()

    async def go():
        return await asyncio.gather(*[call_as(ident) for _ in range(20)])
    r = reasons(asyncio.run(go()))
    assert r == {"ok": 1, "busy_identity": 19} and guard.peak == 1  # one at a time per visitor

    async def serial():
        return [await call_as(ident) for _ in range(10)]
    r = reasons(asyncio.run(serial()))
    assert r == {"ok": 5, "rate_limited": 5}  # 6 per minute, one already used by the burst


def test_many_visitors_hit_the_global_cap(guard, monkeypatch):
    monkeypatch.setenv("EXEC_QUEUE_WAIT_S", "0.5")
    guard.delay = 0.4
    idents = [token_ident()[1] for _ in range(30)]

    async def go():
        return await asyncio.gather(*[call_as(i) for i in idents])
    r = reasons(asyncio.run(go()))
    assert guard.peak <= 2 and r["ok"] >= 2 and r["ok"] + r.get("busy", 0) == 30 and r.get("busy", 0) >= 20
    assert g.STATE["active"] == 0 and g.STATE["per_identity"] == {}  # every slot released


def test_quota_exhaustion_and_global_cap(guard, monkeypatch):
    _, a = token_ident(runs_per_day=3)

    async def serial(ident, n):
        return [await call_as(ident) for _ in range(n)]
    assert reasons(asyncio.run(serial(a, 5))) == {"ok": 3, "quota_runs": 2}
    monkeypatch.setenv("EXEC_GLOBAL_CPU_S_PER_DAY", "50")
    guard.elapsed = 20
    others = [token_ident()[1] for _ in range(5)]
    r = reasons([asyncio.run(serial(i, 1))[0] for i in others])
    assert r == {"ok": 3, "quota_global": 2}  # 0.3 + 20 + 20 + 20 s > 50: the day's cap over all tokens is spent
    g.IDENTITY.set(g.Identity("owner", "owner"))
    assert asyncio.run(tools.run_python("x")).startswith("exit=0")  # the owner is not held by visitor quotas


def test_one_token_from_many_addresses_shares_one_quota(guard, monkeypatch):
    from starlette.datastructures import Headers
    tok, _ = g.issue("shared", 30, {"runs_per_day": 4})
    idents = []
    for n in range(8):
        req = type("R", (), {"headers": Headers({"cf-connecting-ip": f"198.51.100.{n}"}), "client": None})()
        idents.append(g.identify(req, "free", tok, None))
    assert len({i.id for i in idents}) == 1  # identity is the token, not the address

    async def serial():
        return [await call_as(i) for i in idents]
    assert reasons(asyncio.run(serial())) == {"ok": 4, "quota_runs": 4}


def test_load_spike_trips_breaker_mid_burst(guard, monkeypatch):
    load = dict(CALM)
    monkeypatch.setattr(g, "LOAD_READER", lambda: dict(load))
    monkeypatch.setenv("EXEC_BREAKER_COOLDOWN_S", "0")
    idents = [token_ident()[1] for _ in range(12)]

    async def wave():
        outs = []
        for n, i in enumerate(idents):
            if n == 4:
                load["load1"] = 40.0  # host saturated by something else
            if n == 9:
                load["load1"] = 0.2
            outs.append(await call_as(i))
        return outs
    outs = asyncio.run(wave())
    assert reasons(outs[:4]) == {"ok": 4} and reasons(outs[4:9]) == {"host_busy": 5} and reasons(outs[9:]) == {"ok": 3}
    assert g.STATE["breaker"]["trips"] == 1
    events = [e["event"] for e in g.audit_tail(200)]
    assert "breaker_open" in events and "breaker_close" in events


@pytest.mark.parametrize("n", [50])
def test_anonymous_flood_never_reaches_the_sandbox(guard, n):
    async def go():
        return await asyncio.gather(*[call_as(None) for _ in range(n)])
    assert reasons(asyncio.run(go())) == {"identity_required": n} and guard.calls == []
