"""Generated tools (الأدوات المولّدة): an agent writes a small Python tool, AGOS tests it in isolation, the owner
decides whether it becomes a registered tool.

Lifecycle (one operation of kind "toolsmith", app/operations.py):

  draft --test--> tested --request--> awaiting_approval --owner approves--> promoted --source changes--> draft
     \\__ AST refused / tests failed: stays draft (results recorded)                    \\-- owner revokes --> revoked

1. draft(): the source and its tests are kept in the operation (never on the host's import path). A static check
   (AST) refuses what is clearly outside a pure computation: imports outside ALLOWED_IMPORTS, eval/exec/open/
   __import__ and friends, any dunder attribute, global/nonlocal. This is a filter, not the boundary.
2. test(): the boundary is isolation. The tests run either in the sandbox worker (sandbox_worker/: separate
   container, no network, no secrets, own uid) or in a one-shot Docker container started with --network none,
   --read-only, --cap-drop ALL, no-new-privileges, a non-root uid, memory/pids/cpu limits, no volume and no
   environment from the host; the code arrives on stdin. If neither is available nothing runs (never on the host).
   The result line carries a per-run nonce, and the sha256 of exactly what was tested is recorded.
3. request_promotion(): files an AGOS Request (kind "tool.promote") with the name, the sha256 and the test
   result. The owner sees them (and the source) before deciding.
4. promote() (the approval): the sha256 is recomputed from the stored source and must equal both the tested one
   and the approved one; any difference cancels the approval (back to draft). The tool is then registered as
   "gen:<name>" in the tool registry, default tier "approval", side effect "compute", and runs only in the same
   isolation as its tests. Every run recomputes the sha256 first; a changed tool is demoted, not run.

Every stage is a receipt in the operation's hash-chained ledger. Test results come from inside the isolated run:
a deliberately malicious tool could print a fake result, which is why promotion needs the owner, the source is
shown to him, and a promoted tool still has no network, no files and no secrets.
"""
from __future__ import annotations

import ast
import asyncio
import hashlib
import json
import os
import re
import secrets
import shutil

from . import operations

NAME_RE = re.compile(r"^[a-z][a-z0-9_]{2,40}$")
PREFIX = "gen:"
MAX_SOURCE, MAX_TESTS = 40_000, 40_000
ALLOWED_IMPORTS = frozenset({"math", "json", "re", "statistics", "datetime", "decimal", "fractions", "itertools",
                             "functools", "collections", "string", "textwrap", "typing", "dataclasses", "hashlib",
                             "base64", "unicodedata", "csv", "io", "heapq", "bisect", "operator", "calendar",
                             "uuid", "zlib", "difflib", "html", "enum", "random"})
FORBIDDEN_CALLS = frozenset({"eval", "exec", "compile", "open", "__import__", "globals", "locals", "vars", "getattr",
                             "setattr", "delattr", "input", "breakpoint", "memoryview", "exit", "quit", "help",
                             "classmethod", "staticmethod", "super", "type", "object"})
# The one-shot isolation image: agos-toolsmith, built locally from toolsmith_runtime/Dockerfile (owner decision
# 2026-12-18; docs/security/TOOLSMITH_RUNTIME.md): the digest-pinned python:3.12-slim interpreter with the Debian
# packages of the same snapshot as all-hand, pip and perl-base removed. The host builds it
# (`docker build -t agos-toolsmith -f toolsmith_runtime/Dockerfile .`); `--pull never` makes a missing image fail
# closed instead of fetching anything named agos-toolsmith from a registry.
DEFAULT_IMAGE = "agos-toolsmith"
DOCKER_FLAGS = ("--rm", "--pull", "never", "-i", "--network", "none", "--read-only", "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges", "--pids-limit", "64", "--memory", "256m", "--memory-swap", "256m", "--cpus", "1",
                "--user", "65534:65534", "--tmpfs", "/tmp:rw,noexec,nosuid,size=16m", "--ipc", "none")
TIMEOUT_S = 60
SANDBOX_TRANSPORT = None  # tests: a stand-in for the sandbox worker


class ToolsmithError(Exception):
    pass


# ------------------------------------------------------------------ static check (a filter, not the boundary)
def check_source(src: str, *, tests: bool = False) -> list[str]:
    """Problems found by the AST check, in words; [] = accepted. The tool must define run(args)."""
    try:
        tree = ast.parse(src)
    except SyntaxError as e:
        return [f"syntax: line {e.lineno}: {e.msg}"]
    bad: list[str] = []
    allowed = ALLOWED_IMPORTS | ({"tool"} if tests else set())
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            bad += [f"import {a.name}" for a in n.names if a.name.split(".")[0] not in allowed]
        elif isinstance(n, ast.ImportFrom):
            if n.level or (n.module or "").split(".")[0] not in allowed:
                bad.append(f"from {n.module} import")
        elif isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in FORBIDDEN_CALLS:
            bad.append(f"call {n.func.id}()")
        elif isinstance(n, ast.Name) and n.id in FORBIDDEN_CALLS and isinstance(n.ctx, ast.Load):
            bad.append(f"name {n.id}")
        elif isinstance(n, ast.Name) and n.id.startswith("__") and n.id != "__name__":
            bad.append(f"name {n.id}")
        elif isinstance(n, ast.Attribute) and n.attr.startswith("_"):
            bad.append(f"attribute .{n.attr}")
        elif isinstance(n, (ast.Global, ast.Nonlocal)):
            bad.append("global/nonlocal")
        elif isinstance(n, (ast.AsyncFunctionDef, ast.Await, ast.AsyncFor, ast.AsyncWith)):
            bad.append("async code")
    if not tests and not any(isinstance(n, ast.FunctionDef) and n.name == "run" and n.args.args
                             for n in tree.body):
        bad.append("no top-level def run(args)")
    if tests and not any(isinstance(n, ast.FunctionDef) and n.name.startswith("test_") for n in tree.body):
        bad.append("no test_* function")
    return sorted(set(bad))[:30]


def sha_of(name: str, source: str, tests: str) -> str:
    body = json.dumps({"name": name, "source": source, "tests": tests}, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(body.encode()).hexdigest()


# ------------------------------------------------------------------ isolation
def _program(source: str, tests: str | None, args: dict | None, nonce: str) -> str:
    """The one program that runs inside the isolation: our runner, the tool as data."""
    return f"""import json, sys, types
NONCE = {json.dumps(nonce)}
mod = types.ModuleType("tool")
exec(compile({json.dumps(source)}, "tool.py", "exec"), mod.__dict__)
sys.modules["tool"] = mod
TESTS = json.loads({json.dumps(json.dumps(tests))})
if TESTS is not None:
    tm = types.ModuleType("test_tool")
    exec(compile(TESTS, "test_tool.py", "exec"), tm.__dict__)
    res = {{"passed": 0, "failed": 0, "errors": []}}
    for name in sorted(k for k, v in tm.__dict__.items() if k.startswith("test_") and callable(v)):
        try:
            tm.__dict__[name]()
            res["passed"] += 1
        except Exception as e:
            res["failed"] += 1
            res["errors"].append(name + ": " + type(e).__name__ + ": " + str(e)[:200])
    print("AGOS_RESULT_" + NONCE + " " + json.dumps(res))
else:
    out = mod.run(json.loads({json.dumps(json.dumps(args or {}))}))
    print("AGOS_RESULT_" + NONCE + " " + json.dumps({{"output": out}}, default=str))
"""


def isolation() -> str:
    """Which isolation is available: "sandbox", "docker" or "" (none: nothing may run)."""
    from . import sandbox  # noqa: PLC0415
    if sandbox.configured() or SANDBOX_TRANSPORT is not None:
        return "sandbox"
    if os.environ.get("AGOS_TOOLSMITH_DOCKER") == "1" and shutil.which("docker"):
        return "docker"
    return ""


def docker_cmd(name: str | None = None) -> list[str]:
    image = os.environ.get("AGOS_TOOLSMITH_IMAGE", DEFAULT_IMAGE)
    named = ["--name", name] if name else []
    return ["docker", "run", *DOCKER_FLAGS, *named, image, "python", "-I", "-"]


async def _docker_rm(name: str) -> None:
    """Remove the container itself. Killing the docker client does not stop the container it started: measured in CI
    run 49757589561 (a timed-out `while True` tool was still running 20 s after the timeout)."""
    p = await asyncio.create_subprocess_exec("docker", "rm", "-f", name, stdout=asyncio.subprocess.DEVNULL,
                                             stderr=asyncio.subprocess.DEVNULL,
                                             env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")})
    await p.wait()


async def _run_docker(program: str) -> dict:
    name = "agos-tool-" + secrets.token_hex(8)
    p = await asyncio.create_subprocess_exec(*docker_cmd(name), stdin=asyncio.subprocess.PIPE,
                                             stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                                             env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")})
    try:
        out, err = await asyncio.wait_for(p.communicate(program.encode()), TIMEOUT_S)
    except asyncio.TimeoutError:
        p.kill()
        await p.wait()
        await _docker_rm(name)
        return {"exit": -1, "stdout": "", "stderr": "timeout", "timed_out": True}
    return {"exit": p.returncode, "stdout": out.decode("utf-8", "replace")[-60_000:],
            "stderr": err.decode("utf-8", "replace")[-4_000:], "timed_out": False}


async def _run_sandbox(program: str, op_id: str) -> dict:
    from . import sandbox  # noqa: PLC0415
    tok = sandbox.WORKSPACE.set("tool-" + re.sub(r"[^a-zA-Z0-9]", "", op_id)[:40])
    try:
        d = await sandbox.call("/exec", {"language": "python", "code": program, "timeout_s": TIMEOUT_S},
                               transport=SANDBOX_TRANSPORT)
    finally:
        sandbox.WORKSPACE.reset(tok)
    if d.get("failure"):
        raise ToolsmithError("sandbox_" + str(d["failure"]))
    return {"exit": d.get("exit"), "stdout": d.get("stdout", ""), "stderr": d.get("stderr", "")[-4000:],
            "timed_out": bool(d.get("timed_out"))}


async def isolated(program: str, op_id: str) -> tuple[str, dict]:
    kind = isolation()
    if not kind:
        raise ToolsmithError("no_isolation")  # never on the host
    return kind, await (_run_sandbox(program, op_id) if kind == "sandbox" else _run_docker(program))


def _result(stdout: str, nonce: str) -> dict | None:
    mark = "AGOS_RESULT_" + nonce + " "
    for line in reversed((stdout or "").splitlines()):
        if line.startswith(mark):
            try:
                return json.loads(line[len(mark):])
            except ValueError:
                return None
    return None


# ------------------------------------------------------------------ lifecycle
def _op(op_id: str) -> dict:
    op = operations.get(op_id)
    if not op or op["kind"] != "toolsmith":
        raise ToolsmithError("not_found")
    return op


def _cancel_request(req_id: str | None) -> None:
    """A pending promotion decision about content that no longer exists is withdrawn."""
    from . import approvals  # noqa: PLC0415
    r = approvals.get(req_id or "") if req_id else None
    if r and r["status"] == "pending":
        try:
            approvals.reject(req_id, "system", "content changed after the request: approval cancelled")
        except approvals.ApprovalError:
            pass


def draft(name: str, description: str, source: str, tests: str, *, schema: dict | None = None, run_id: str = "",
          roles: list[str] | None = None, actor: str = "agent") -> dict:
    """A new draft, or a new version of an existing one with this name (which cancels any approval it had)."""
    from .agents import ROLES  # noqa: PLC0415
    if not NAME_RE.match(name or ""):
        raise ToolsmithError("bad_name")
    if not source or len(source) > MAX_SOURCE or not tests or len(tests) > MAX_TESTS:
        raise ToolsmithError("bad_size")
    roles = sorted({r for r in (roles or ["analyst", "coder"]) if r in ROLES}) or ["coder"]
    schema = schema if isinstance(schema, dict) else {"type": "object"}
    problems = check_source(source) + [f"tests: {p}" for p in check_source(tests, tests=True)]
    sha = sha_of(name, source, tests)
    data = {"name": name, "description": " ".join(str(description).split())[:600], "source": source, "tests": tests,
            "schema": schema, "roles": roles, "sha256": sha, "static": problems, "tested_sha": None,
            "approved_sha": None, "results": None}
    cur = next(iter(operations.find("toolsmith", name=name)), None)
    if cur and cur["status"] != "revoked":
        if cur["data"].get("sha256") == sha:
            return operations.get(cur["id"])  # the same content again: nothing changes
        if cur["status"] != "draft":
            operations.transition(cur["id"], "draft", reason="source changed: approval and test results cancelled",
                                  data=data)
            _cancel_request(cur["data"].get("request_id"))
        else:
            operations.update_data(cur["id"], data, note="new version")
        operations.receipt(cur["id"], "toolsmith.version", True, input={"sha256": sha},
                           facts={"static_problems": len(problems), "by": actor[:24]})
        return operations.get(cur["id"])
    op = operations.create("toolsmith", f"أداة مولّدة {name}", data, owner="owner", run_id=run_id)
    operations.receipt(op["id"], "toolsmith.draft", True, input={"sha256": sha, "name": name},
                       facts={"static_problems": len(problems), "by": actor[:24]})
    return operations.get(op["id"])


async def test(op_id: str) -> dict:
    """Run the tests in isolation. tested only if the AST check passed, every test passed and at least one ran."""
    op = _op(op_id)
    d = op["data"]
    if op["status"] not in ("draft", "tested"):
        raise ToolsmithError("not_draft")
    if sha_of(d["name"], d["source"], d["tests"]) != d["sha256"]:
        raise ToolsmithError("hash_mismatch")
    if d["static"]:
        operations.receipt(op_id, "toolsmith.static_refused", False, facts={"problems": d["static"][:10]})
        return {"ok": False, "status": op["status"], "static": d["static"], "sha256": d["sha256"]}
    nonce = secrets.token_hex(12)
    kind, raw = await isolated(_program(d["source"], d["tests"], None, nonce), op_id)
    res = _result(raw["stdout"], nonce) or {"passed": 0, "failed": 0, "errors": [
        "no result (" + ("timeout" if raw.get("timed_out") else f"exit {raw.get('exit')}") + "): "
        + (raw.get("stderr") or "")[-300:]]}
    ok = res.get("failed") == 0 and int(res.get("passed") or 0) > 0 and raw.get("exit") == 0
    results = {"passed": int(res.get("passed") or 0), "failed": int(res.get("failed") or 0),
               "errors": [str(e)[:300] for e in (res.get("errors") or [])][:20], "isolation": kind,
               "exit": raw.get("exit"), "sha256": d["sha256"]}
    operations.receipt(op_id, "toolsmith.tested", ok, input={"sha256": d["sha256"]}, output=results,
                       facts={"isolation": kind, "passed": results["passed"], "failed": results["failed"]})
    if ok:
        operations.transition(op_id, "tested", reason="all tests passed in isolation",
                              data={"results": results, "tested_sha": d["sha256"]}, expect=("draft", "tested"))
    else:
        operations.update_data(op_id, {"results": results, "tested_sha": None}, note="tests failed")
    return {"ok": ok, "status": operations.get(op_id)["status"], "results": results, "sha256": d["sha256"]}


def request_promotion(op_id: str, run_id: str = "") -> dict:
    """File the owner's decision. Only a tested tool whose current hash is the tested one."""
    from . import approvals  # noqa: PLC0415
    op = _op(op_id)
    d = op["data"]
    if op["status"] == "awaiting_approval":
        req = approvals.get(d.get("request_id") or "")
        if req and req["status"] == "pending":
            return req
    if op["status"] not in ("tested", "awaiting_approval"):
        raise ToolsmithError("not_tested")
    if sha_of(d["name"], d["source"], d["tests"]) != d["tested_sha"]:
        raise ToolsmithError("hash_mismatch")
    req = approvals.create("tool.promote", f"ترقية الأداة المولّدة {d['name']} (sha256 {d['sha256'][:12]})",
                           {"op_id": op_id, "name": d["name"], "sha256": d["sha256"], "results": d["results"],
                            "description": d["description"], "roles": d["roles"]}, run_id or op["run_id"])
    if op["status"] == "tested":
        operations.transition(op_id, "awaiting_approval", reason="owner decision filed",
                              data={"request_id": req["id"]}, expect="tested")
    return req


def validate_request(payload: dict) -> dict:
    from .approvals import ApprovalError  # noqa: PLC0415
    op = operations.get(str(payload.get("op_id") or ""))
    if not op or op["kind"] != "toolsmith" or not re.match(r"^[0-9a-f]{64}$", str(payload.get("sha256") or "")):
        raise ApprovalError("bad_tool")
    return {"op_id": op["id"], "name": op["data"]["name"], "sha256": payload["sha256"],
            "results": payload.get("results") or {}, "description": str(payload.get("description") or "")[:600],
            "roles": [str(r)[:20] for r in (payload.get("roles") or [])][:9]}


def promote(req: dict, actor: str) -> dict:
    """The owner approved `req` (claimed once by app/admin.py). Re-verify the hash, then register. Only inside its
    gateway builtin (approvals.require_gateway): called directly it refuses and changes nothing."""
    from . import approvals  # noqa: PLC0415
    approvals.require_gateway("tool.promote")
    p = req.get("payload") or {}
    op = _op(p.get("op_id", ""))
    d = op["data"]
    now_sha = sha_of(d["name"], d["source"], d["tests"])
    if op["status"] != "awaiting_approval" or now_sha != p.get("sha256") or now_sha != d.get("tested_sha"):
        if op["status"] in ("awaiting_approval", "tested"):
            operations.transition(op["id"], "draft", reason="hash changed after approval was asked: approval cancelled",
                                  data={"approved_sha": None})
        operations.receipt(op["id"], "toolsmith.promote_refused", False,
                           facts={"approved": str(p.get("sha256"))[:16], "current": now_sha[:16], "by": actor[:24]})
        raise ToolsmithError("hash_mismatch")
    operations.transition(op["id"], "promoted", reason=f"approved by {actor[:24]}", data={"approved_sha": now_sha},
                          expect="awaiting_approval",
                          evidence={"check": "sha256_match", "ok": True, "sha256": now_sha,
                                    "tested": d["results"], "request": req.get("id", "")})
    from . import tool_registry  # noqa: PLC0415
    tool_registry.audit("generated_promoted", PREFIX + d["name"], actor, now_sha[:16], run_id="")
    tool_registry.audit_bindings()
    return {"tool": PREFIX + d["name"], "sha256": now_sha}


def revoke(op_id: str, actor: str) -> dict:
    op = _op(op_id)
    if op["status"] != "revoked":
        if op["status"] != "promoted":
            raise ToolsmithError("not_promoted")
        operations.transition(op_id, "revoked", reason=f"revoked by {actor[:24]}", data={"approved_sha": None})
    return operations.public(operations.get(op_id))


def promoted() -> list[dict]:
    return [o for o in operations.find("toolsmith", status="promoted")]


def registered_tools() -> list:
    """The promoted tools as registry specs (app/tool_registry.py merges them, like MCP tools). The hashed spec
    carries the FULL approved sha256 of the code (review 573-L1), so the manifest entry pins the exact code; a
    promotion only proposes the tool: it runs once app/tool_manifest.json lists it (review 573-H1)."""
    try:
        ops = promoted()
    except Exception:  # noqa: BLE001  the operations store unavailable: no generated tools, never a crash
        return []  # serving path only; the inventory reads promoted() itself and reports the error (573 F2)
    return specs_from(ops)


def specs_from(ops: list[dict]) -> list:
    """Registry specs from one read of the promoted operations (the inventory builds its list and its store
    status from the SAME read, review 573 F2)."""
    from .tool_registry import ToolSpec  # noqa: PLC0415
    out = []
    for o in ops:
        d = o["data"]
        out.append(ToolSpec(PREFIX + d["name"], f"[أداة مولّدة، sha256 {d['approved_sha']}] {d['description']}",
                            d.get("schema") or {"type": "object"}, "generated", "approval", "compute",
                            frozenset(d.get("roles") or []), server="generated", remote_name=o["id"]))
    return out


async def execute(spec, args) -> str:
    """Run a promoted tool in isolation, after re-checking that its content is still the approved content."""
    op = operations.get(spec.remote_name)
    if not op or op["status"] != "promoted":
        return "خطأ: هذه الأداة المولّدة لم تعد مرقّاة؛ لم يُنفَّذ شيء."
    d = op["data"]
    now_sha = sha_of(d["name"], d["source"], d["tests"])
    if now_sha != d.get("approved_sha"):
        operations.transition(op["id"], "draft", reason="content differs from the approved hash: demoted",
                              data={"approved_sha": None})
        return "خطأ: محتوى الأداة تغيّر عن النسخة التي وافق عليها المالك، فأُلغيت ترقيتها ولم تُشغَّل."
    nonce = secrets.token_hex(12)
    try:
        kind, raw = await isolated(_program(d["source"], None, args if isinstance(args, dict) else {}, nonce), op["id"])
    except ToolsmithError as e:
        return f"خطأ: لا توجد بيئة معزولة لتشغيل الأداة ({e}); لم يُنفَّذ شيء."
    res = _result(raw["stdout"], nonce)
    ok = res is not None and raw.get("exit") == 0
    operations.receipt(op["id"], "toolsmith.run", ok, input=args, output=res or raw.get("stderr", "")[-500:],
                       facts={"isolation": kind, "sha256": now_sha[:16]})
    if not ok:
        return f"خطأ: فشلت الأداة {spec.name} في البيئة المعزولة: {(raw.get('stderr') or '')[-400:]}"
    return json.dumps(res.get("output"), ensure_ascii=False, default=str)[:20_000]


# ------------------------------------------------------------------ agent tool
async def toolsmith(spec) -> str:
    """Agent tool: create or update a tool, test it in isolation, and (if all tests pass) file the owner's
    promotion decision. Input: {"name", "description", "source", "tests", "schema"?}."""
    from . import approvals  # noqa: PLC0415
    d = spec if isinstance(spec, dict) else {}
    if isinstance(spec, str):
        try:
            d = json.loads(spec)
        except ValueError:
            return "خطأ: المدخل يجب أن يكون كائن JSON."
    try:
        op = draft(str(d.get("name") or ""), str(d.get("description") or ""), str(d.get("source") or ""),
                   str(d.get("tests") or ""), schema=d.get("schema"), run_id=approvals.RUN_ID.get())
        if op["data"]["static"]:
            return ("خطأ: رفض الفحص الثابت الأداة (لم تُشغَّل): " + "; ".join(op["data"]["static"][:10])
                    + f". المسموح استيراده فقط: {', '.join(sorted(ALLOWED_IMPORTS))}.")
        if op["status"] in ("awaiting_approval", "promoted"):
            return (f"الأداة {op['data']['name']} بالمحتوى نفسه (sha256 {op['data']['sha256'][:12]}) حالتها {op['status']}؛ "
                    "لم يتغير شيء.")
        t = await test(op["id"])
        if not t["ok"]:
            r = t.get("results") or {}
            return (f"خطأ: لم تنجح اختبارات الأداة في البيئة المعزولة (نجح {r.get('passed', 0)}، فشل {r.get('failed', 0)}): "
                    + "; ".join((r.get("errors") or [])[:5]))
        req = request_promotion(op["id"])
    except ToolsmithError as e:
        return f"خطأ: {e}. لم يُنفَّذ شيء."
    except approvals.ApprovalError as e:
        return f"خطأ: نجحت الاختبارات لكن تعذّر تسجيل طلب الترقية ({e})."
    r = t["results"]
    return (f"نجحت اختبارات الأداة {op['data']['name']} في بيئة معزولة ({r['isolation']}): {r['passed']} نجح، 0 فشل؛ "
            f"sha256 {t['sha256']}. بانتظار موافقة المالك على الترقية (الطلب {req['id']}). لا تستخدمها ولا تقل إنها "
            "متاحة قبل موافقته.")


# ---- approval kind (approvals.KINDS), registered at import (app/ports.py) -------------------------------------
# approvals.create / recovery never import this module; each hook is looked up by name at call time, so a
# monkeypatched module attribute is the one that runs.
def _register_approval_kind() -> None:
    from . import ports  # noqa: PLC0415
    ports.register_approval_kind("tool.promote", validate=lambda payload: validate_request(payload))

_register_approval_kind()


# ---- tool source (app/ports.py, ToolSource), registered at import ----------------------------------------------
# tool_registry never imports this module; each hook is looked up by name at call time, so a monkeypatched module
# attribute is the one that runs.
def _register_tool_source() -> None:
    from . import ports  # noqa: PLC0415
    ports.register_tool_source("generated", registered_tools=lambda: registered_tools(),
                               execute=lambda spec, a: execute(spec, a))


_register_tool_source()
