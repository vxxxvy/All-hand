"""Local stress test of the exec guard against a real sandbox_worker container (not collected by pytest).

    docker build -t agos-sandbox:guard sandbox_worker
    docker run -d --name agos-sbx-guard --init --network none --read-only --tmpfs /tmp --cap-drop ALL \
      --cap-add SETUID --cap-add SETGID --cap-add CHOWN --cap-add KILL --cap-add DAC_OVERRIDE --cap-add FOWNER \
      --security-opt no-new-privileges:true --pids-limit 256 --memory 1536m --cpus 1 \
      -e SANDBOX_SECRET=<fake> -v /tmp/sbxsock:/run/agos-sandbox -v sbx_work_guard:/work agos-sandbox:guard
    SANDBOX_SOCKET=/tmp/sbxsock/sandbox.sock SANDBOX_SECRET=<fake> python tests/stress/exec_guard_stress.py

Prints one JSON object with the measurements recorded in docs/research/CODE_EXEC_GUARD.md.
`--smoke` runs only the light production check described in that document (section: production test plan).
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault("EXEC_GUARD_DIR", tempfile.mkdtemp(prefix="xg-"))

from app import exec_guard as g  # noqa: E402
from app import sandbox, tools  # noqa: E402

CPU_JOB = "s=0\nfor i in range(12_000_000): s+=i\nprint(s)"


async def health() -> dict:
    import httpx
    async with httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(uds=os.environ["SANDBOX_SOCKET"]), timeout=5) as c:
        return (await c.get("http://sandbox/health")).json()


def load1() -> float:
    return float(open("/proc/loadavg").read().split()[0])


async def as_ident(ident, code, lang="python", ws=None):
    g.IDENTITY.set(ident)
    sandbox.WORKSPACE.set(ws or f"run-{ident.id if ident else 'anon'}")
    t0 = time.monotonic()
    out = await (tools.run_python(code) if lang == "python" else tools.run_shell(code))
    return round(time.monotonic() - t0, 2), out


def kind(out: str) -> str:
    if "exec_guard:" in out:
        return out.split("exec_guard:")[1].split()[0]
    if "بيئة التنفيذ:" in out:
        return out.split("بيئة التنفيذ:")[1].split()[0]
    return out.split("\n", 1)[0][:60]


async def peak_sampler(stop: asyncio.Event, out: dict):
    while not stop.is_set():
        try:
            h = await health()
            out["peak_sandbox_active"] = max(out.get("peak_sandbox_active", 0), h["active"])
        except Exception:  # noqa: BLE001
            pass
        out["peak_load1"] = max(out.get("peak_load1", 0), load1())
        await asyncio.sleep(0.1)


async def burst(idents, code, label, distinct=False):
    stop, peaks = asyncio.Event(), {}
    sampler = asyncio.create_task(peak_sampler(stop, peaks))
    t0 = time.monotonic()
    res = await asyncio.gather(*[as_ident(i, code, ws=f"run-v{n}" if distinct else None) for n, i in enumerate(idents)])
    wall = round(time.monotonic() - t0, 2)
    stop.set()
    await sampler
    outcomes = {}
    for _, o in res:
        outcomes[kind(o)] = outcomes.get(kind(o), 0) + 1
    lat = sorted(t for t, _ in res)
    return {"label": label, "callers": len(idents), "wall_s": wall, "outcomes": outcomes,
            "latency_p50_s": lat[len(lat) // 2], "latency_max_s": lat[-1], **peaks}


async def main() -> dict:
    report: dict = {"host_cpus": os.cpu_count(), "load1_start": load1()}
    # 1) guard OFF: what an unguarded burst does today (ALLOW_CODE_EXEC=1 before this change gave this to everyone)
    os.environ.pop("ALLOW_CODE_EXEC", None)
    report["unguarded_burst_30"] = await burst([None] * 30, CPU_JOB, "guard off, 30 parallel CPU jobs", distinct=True)
    report["unguarded_same_run_6"] = await burst([None] * 6, CPU_JOB, "guard off, 6 parallel jobs of one run")
    # 2) guard ON
    os.environ.update(ALLOW_CODE_EXEC="1", EXEC_QUEUE_WAIT_S="15", EXEC_MAX_LOAD="50")  # breaker tested separately
    g.reset_state()
    toks = [g.Identity("tok_" + g.issue(f"v{n}", 1, {"timeout_s": 8})[1]["id"], "token", {"timeout_s": 8})
            for n in range(30)]
    report["guarded_burst_30"] = await burst(toks, CPU_JOB, "guard on, 30 visitors, 30 parallel CPU jobs")
    one = toks[0]
    g.reset_state()
    report["one_visitor_burst_20"] = await burst([one] * 20, CPU_JOB, "guard on, one visitor fires 20 at once")
    # 3) attacks from one token (timeout 8 s, 512 MB, 32 processes, 200 MB workspace)
    g.reset_state()
    attacks = {
        "fork_bomb": ("bash", ":(){ :|:& };:"),
        "memory_3gb": ("python", "x = bytearray(3 * 1024**3)\nprint(len(x))"),
        "cpu_forever": ("python", "while True: pass"),
        "sleep_forever": ("python", "import time\ntime.sleep(3600)"),
        "disk_fill_300mb": ("bash", "for i in $(seq 1 6); do head -c 60000000 /dev/zero > f$i.bin; done; ls -la; du -sh ."),
        "many_files": ("bash", "mkdir d && cd d && for i in $(seq 1 20000); do : > f$i; done; ls | wc -l"),
        "after_attacks": ("python", "print('still works')"),
    }
    report["attacks"] = {}
    for name, (lang, code) in attacks.items():
        ident = g.Identity("tok_" + g.issue(name, 1, {"timeout_s": 8})[1]["id"], "token", {"timeout_s": 8})
        t, out = await as_ident(ident, code, lang, ws="run-attacker")
        report["attacks"][name] = {"elapsed_s": t, "result": out[:300]}
    # 4) breaker with the real /proc/loadavg: limit below the current load per cpu
    g.reset_state()
    os.environ["EXEC_MAX_LOAD"] = str(max(0.01, load1() / (os.cpu_count() or 1) / 2))
    _, out = await as_ident(g.Identity("owner", "owner"), "print(1)")
    report["breaker_real_load"] = {"limit_per_cpu": os.environ["EXEC_MAX_LOAD"], "load1": load1(), "result": kind(out),
                                   "reason": g.STATE["breaker"]["reason"]}
    os.environ["EXEC_MAX_LOAD"] = "50"
    # 5) free-disk floor above what the volume has
    g.reset_state()
    free = (await health())["disk_free_mb"]
    os.environ["EXEC_MIN_FREE_DISK_MB"] = str(free + 10_000)
    _, out = await as_ident(g.Identity("owner", "owner"), "print(1)")
    report["disk_floor"] = {"free_mb": free, "result": kind(out)}
    os.environ["EXEC_MIN_FREE_DISK_MB"] = "2048"
    report["sandbox_stats"] = (await health())["stats"]
    report["audit_lines"] = len(g.audit_tail(1000))
    return report


async def smoke() -> dict:
    """Light production check (a few seconds of CPU, < 250 MB of disk, removed afterwards). Runs in its own process with
    its own EXEC_GUARD_DIR: the app's flag, tokens and usage files are not touched, and no model is called."""
    os.environ.update(ALLOW_CODE_EXEC="1", EXEC_MAX_LOAD=os.environ.get("EXEC_MAX_LOAD", "50"))
    g.reset_state()
    out: dict = {}
    _, r = await as_ident(None, "print(1)", ws="run-smoke-anon")
    out["anonymous"] = kind(r)
    tok, rec = g.issue("smoke", 1, {"runs_per_day": 3, "timeout_s": 5})
    ident = g.Identity("tok_" + rec["id"], "token", rec["limits"])
    _, r = await as_ident(ident, "import resource;print(resource.getrlimit(resource.RLIMIT_AS)[0]//2**20)", ws="run-smoke")
    out["token_run"] = r.split("\n")[:3]
    _, r = await as_ident(ident, "head -c 250000000 /dev/zero > big.bin; du -sh .", "bash", ws="run-smoke")
    out["disk_quota"] = r.split("\n")[0]
    _, r = await as_ident(ident, ":(){ :|:& };:", "bash", ws="run-smoke")
    out["fork_bomb"] = r.split("\n")[0]
    _, r = await as_ident(ident, "print(1)", ws="run-smoke")
    out["quota_after_3"] = kind(r)
    g.revoke(rec["id"])
    g.reset_state()
    os.environ["EXEC_MAX_LOAD"] = "0.0001"
    _, r = await as_ident(g.Identity("owner", "owner"), "print(1)", ws="run-smoke")
    out["breaker"] = kind(r) + " / " + g.STATE["breaker"]["reason"]
    out["sandbox_health"] = await health()
    from app import sandbox as sb
    await sb.call("/workspace/delete", {"workspace": "run-smoke"})
    await sb.call("/workspace/delete", {"workspace": "run-smoke-anon"})
    return out


if __name__ == "__main__":
    print(json.dumps(asyncio.run(smoke() if "--smoke" in sys.argv else main()), ensure_ascii=False, indent=1))
