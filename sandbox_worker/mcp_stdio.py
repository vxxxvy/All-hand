"""One MCP stdio session inside the sandbox: start the server, handshake, run the requested operations, stop it.

Pure stdlib (asyncio + json) so the sandbox image needs no MCP SDK. Follows the MCP stdio transport: newline-delimited
JSON-RPC 2.0 messages on the child's stdin/stdout, stderr is logging only. The lifecycle is the spec's: `initialize`
request, `notifications/initialized` notification, operations, then close stdin and terminate the process.

Why here and not in the app container: a stdio MCP server is arbitrary code chosen by the owner. In the app container
it would run next to the vault, the KEK and the admin code. In the sandbox it runs as a per-workspace uid, with no
network and no secrets, under CPU/memory/process limits, and nothing outlives the session.
"""
from __future__ import annotations

import asyncio
import json
import os

PROTOCOL_VERSION = "2025-11-25"
SUPPORTED = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
METHODS = ("tools/list", "tools/call")
MAX_LINE = 4 * 2**20
MAX_TOTAL = 8 * 2**20
MAX_PAGES = 10
CLIENT_INFO = {"name": "agos", "version": "1.0"}


class StdioError(Exception):
    pass


async def run_session(argv: list[str], ops: list[dict], env: dict | None = None, cwd: str | None = None,
                      timeout_s: float = 30, spawn_kw: dict | None = None) -> dict:
    """ops: [{"method": "tools/list"} | {"method": "tools/call", "params": {"name", "arguments"}}].
    Returns {"ok", "protocol", "server_info", "results": [{"result"} | {"error"}], "stderr", "failure"?}."""
    if not argv or not all(isinstance(a, str) and a and "\x00" not in a for a in argv):
        return {"ok": False, "failure": "bad_command"}
    for op in ops:
        if op.get("method") not in METHODS:
            return {"ok": False, "failure": "bad_method"}
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, cwd=cwd, env=env if env is not None else {"PATH": "/usr/local/bin:/usr/bin:/bin"},
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            limit=MAX_LINE, **(spawn_kw or {}))
    except (OSError, ValueError) as e:
        return {"ok": False, "failure": "spawn_failed", "error": type(e).__name__}
    sess = _Session(proc)
    err_task = asyncio.create_task(sess.drain_stderr())
    try:
        out = await asyncio.wait_for(sess.run(ops), timeout=timeout_s)
    except asyncio.TimeoutError:
        out = {"ok": False, "failure": "timeout"}
    except StdioError as e:
        out = {"ok": False, "failure": str(e)}
    finally:
        await sess.stop()
        err_task.cancel()
    out["stderr"] = sess.stderr[-2000:]
    return out


class _Session:
    def __init__(self, proc):
        self.proc, self.next_id, self.total, self.stderr = proc, 0, 0, ""

    async def drain_stderr(self):
        try:
            while True:
                chunk = await self.proc.stderr.read(4096)
                if not chunk:
                    return
                self.stderr = (self.stderr + chunk.decode(errors="replace"))[-8000:]
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            return

    async def send(self, msg: dict):
        self.proc.stdin.write((json.dumps(msg, ensure_ascii=False, separators=(",", ":")) + "\n").encode())
        await self.proc.stdin.drain()

    async def request(self, method: str, params: dict | None = None) -> dict:
        self.next_id += 1
        rid = self.next_id
        msg = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            msg["params"] = params
        await self.send(msg)
        while True:
            try:
                line = await self.proc.stdout.readline()
            except (asyncio.LimitOverrunError, ValueError) as e:
                raise StdioError("message_too_large") from e
            if not line:
                raise StdioError("server_exited")
            self.total += len(line)
            if self.total > MAX_TOTAL:
                raise StdioError("output_too_large")
            try:
                m = json.loads(line)
            except ValueError:
                continue  # stray non-protocol output: ignored, not trusted
            if not isinstance(m, dict):
                continue
            if "method" in m and "id" in m:  # a request from the server (ping, roots/list, sampling...)
                if m["method"] == "ping":
                    await self.send({"jsonrpc": "2.0", "id": m["id"], "result": {}})
                else:
                    await self.send({"jsonrpc": "2.0", "id": m["id"],
                                     "error": {"code": -32601, "message": "AGOS client does not support this"}})
                continue
            if m.get("id") != rid:
                continue  # notifications and unrelated responses
            if "error" in m:
                return {"error": _err(m["error"])}
            return {"result": m.get("result") if isinstance(m.get("result"), dict) else {}}

    async def run(self, ops: list[dict]) -> dict:
        init = await self.request("initialize", {"protocolVersion": PROTOCOL_VERSION, "capabilities": {},
                                                 "clientInfo": CLIENT_INFO})
        if "error" in init:
            return {"ok": False, "failure": "initialize_failed", "error": init["error"]}
        res = init["result"]
        ver = res.get("protocolVersion")
        if ver not in SUPPORTED:
            return {"ok": False, "failure": "unsupported_protocol", "protocol": str(ver)[:40]}
        await self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        results = []
        for op in ops:
            if op["method"] == "tools/list":
                tools, cursor = [], None
                for _ in range(MAX_PAGES):
                    r = await self.request("tools/list", {"cursor": cursor} if cursor else {})
                    if "error" in r:
                        break
                    tools += list(r["result"].get("tools") or [])
                    cursor = r["result"].get("nextCursor")
                    if not cursor:
                        break
                results.append(r if "error" in r else {"result": {"tools": tools}})
            else:
                results.append(await self.request("tools/call", op.get("params") or {}))
        info = res.get("serverInfo") if isinstance(res.get("serverInfo"), dict) else {}
        return {"ok": True, "protocol": ver, "server_info": {k: str(info.get(k, ""))[:100] for k in ("name", "version")},
                "results": results}

    async def stop(self):
        try:
            if self.proc.stdin and not self.proc.stdin.is_closing():
                self.proc.stdin.close()
            await asyncio.wait_for(self.proc.wait(), timeout=2)
        except (asyncio.TimeoutError, Exception):  # noqa: BLE001
            for sig in (15, 9):
                try:
                    self.proc.send_signal(sig)
                    await asyncio.wait_for(self.proc.wait(), timeout=2)
                    break
                except (asyncio.TimeoutError, ProcessLookupError, OSError):
                    continue


def _err(e) -> dict:
    if not isinstance(e, dict):
        return {"code": -32603, "message": "bad error"}
    return {"code": e.get("code") if isinstance(e.get("code"), int) else -32603, "message": str(e.get("message", ""))[:500]}


def clean_env(base: dict, extra: dict | None) -> dict:
    """The child's environment: the sandbox's own minimal env plus the owner's non-secret variables."""
    env = dict(base)
    for k, v in (extra or {}).items():
        if isinstance(k, str) and isinstance(v, str) and k not in ("PATH", "HOME", "TMPDIR") and k.isupper():
            env[k] = v[:1024]
    return env


if __name__ == "__main__":  # manual check: python mcp_stdio.py <command...>
    import sys
    print(json.dumps(asyncio.run(run_session(sys.argv[1:], [{"method": "tools/list"}], env=dict(os.environ))), indent=1))
