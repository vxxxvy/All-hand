"""Tool discovery: tools found on the owner's own disk join the registry by themselves, through the same gate.

The tools directory (app/bootstrap.py; AGOS_TOOLS_DIR, else the vault directory) is the single source of truth:

    <tools dir>/
      tool_policy.json     tiers (owner overrides; discovery writes the default tier of what it registers)
      tool_audit.json      every policy decision and refusal
      tool_manifest.json   every tool (builtin, mcp, generated, local, oss, pip): description, input schema, source,
                           tier, contract (app/tool_contract.py snapshot(), refreshed after every discovery)
      tool_discovery.json  the RUNTIME admission list: every discovered tool, its full spec, spec_sha and status
      mcp_servers.json     MCP servers (app/mcp_client.py)
      local/<name>.py      one-file Python tools (below)
      oss/<project>/       imported open-source projects (agos_tools.json declares their tools)

Sources, each with its own name prefix so nothing can shadow a builtin or another source:

- local:<name>   <tools dir>/local/<name>.py. The file declares its tool either with a top-level literal
                 `TOOL = {"name": ..., "description": ..., "schema": {...}}` or with a decorator on run():
                 `@tool(name=..., description=..., schema={...})`, and defines `def run(args)`. It is parsed (AST),
                 never imported, checked like a generated tool (app/toolsmith.py check_source: a small import
                 allowlist, no eval/open/dunder), and runs only in isolation (the sandbox, the toolsmith docker
                 image, or the private runner, app/private_runner.py), never on the host. Its side effect is
                 `compute`: an isolated program has no network and no secrets.
- oss:<project>.<tool>   <tools dir>/oss/<project>/agos_tools.json: {"tools": [{"name", "description", "schema",
                 "entry": "module:function", "side_effect"}]}. Runs only on the private runner, which mounts the oss
                 directory read-only and calls only declared entries.
- pip:<dist>.<tool>   Python packages that declare the entry point group `agos.tools`, installed in the PRIVATE
                 RUNNER image (github.com/vxxxvy/All-hand-private runner/pip_tools: hash-pinned requirements, read-only
                 /runner/pip). The object is a dict {"name", "description", "schema", "run": callable, "side_effect"}
                 or a callable with an `agos_tool` dict. agos never imports them: discovery asks the runner
                 (kind pip_list), every call is a signed pip_tool job run in a child process with no network and no
                 secrets, pinned to the sha256 of the distribution's RECORD (record_sha). Without a configured
                 runner there are no pip tools; an unreachable runner leaves the known pip entries as they were.
- MCP servers in mcp_servers.json: their tools (app/mcp_client.py, refreshed by the owner) are admitted by discovery
  into the runtime admission list (tool_discovery.json) like the others; their tier follows their side-effect class (mcp_client.classify, which
  never lowers a class from the server's own hints).

Admission. The repository manifest (app/tool_manifest.json, changed only by a reviewed pull request) still governs
every builtin. A discovered tool is admitted by the runtime admission list (tool_discovery.json) instead: the spec seen at discovery is pinned by
its spec_sha, which includes the sha256 of its code (local file, oss project tree) or of its server identity. If the
code or the definition changes, the tool is refused (`changed`) until the owner accepts the new spec
(POST /api/tools/discover {"accept": [names]}); a tool whose file disappeared is `missing`. The code hash is
re-checked on every call, so a file edited after discovery never runs.

Default tier, written to tool_policy.json and bound to that spec_sha (tool_registry.set_override): `auto` for `read`
and `compute`, `approval` for every other class (write_external, money, message; money and message can never be
auto). Every call goes through tool_registry.call, the contract (app/tool_contract.py) and a signed receipt.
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
import subprocess
import threading
import time

from . import tool_registry as reg

PREFIXES = ("local:", "oss:", "pip:")
SOURCES = ("local", "oss", "pip")
SCHEMA = "agos-tools-runtime-v1"
NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,40}$")
PROJECT_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
ENTRY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]{0,120}:[A-Za-z_][A-Za-z0-9_]{0,60}$")
MAX_FILE = 64_000
MAX_DESC = 2000
MAX_TOOLS_PER_PROJECT = 50
MAX_TREE_FILES = 5000
MAX_TREE_BYTES = 200 * 2**20
EP_GROUP = "agos.tools"
DEFAULT_ROLES = ("researcher", "analyst", "coder", "strategist", "calculator", "assistant")
TIMEOUT_S = 60
AUTO_SIDES = ("read", "compute")
_LOCK = threading.Lock()
_CACHE: dict = {}
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class LoaderError(Exception):
    pass


# ------------------------------------------------------------------ paths and the runtime admission list (tool_discovery.json)
def tools_dir() -> str:
    return reg._dir()


def manifest_path() -> str:
    return os.path.join(tools_dir(), "tool_discovery.json")


def local_dir() -> str:
    return os.path.join(tools_dir(), "local")


def oss_dir() -> str:
    return os.path.join(tools_dir(), "oss")


def empty_manifest() -> dict:
    return {"schema": SCHEMA, "updated": 0, "tools": {}}


def load_manifest() -> dict:
    p = manifest_path()
    try:
        st = os.stat(p)
        key = (p, st.st_mtime_ns, st.st_size)
    except OSError:
        return empty_manifest()
    if _CACHE.get("key") != key:
        d = reg.read_json(p, empty_manifest())
        if d.get("schema") != SCHEMA or not isinstance(d.get("tools"), dict):
            d = {**empty_manifest(), "error": "malformed"}
        _CACHE.clear()
        _CACHE.update(key=key, m=d)
    return _CACHE["m"]


def _save_manifest(m: dict) -> None:
    m["updated"] = int(time.time())
    reg.write_json(manifest_path(), m)
    _CACHE.clear()


def is_discovered_name(name: str) -> bool:
    return isinstance(name, str) and name.startswith(PREFIXES)


# ------------------------------------------------------------------ spec documents
def _spec_doc(spec: reg.ToolSpec) -> dict:
    return {"name": spec.name, "description": spec.description, "schema": spec.schema, "source": spec.source,
            "tier": spec.tier, "side_effect": spec.side_effect, "roles": sorted(spec.roles), "server": spec.server,
            "remote_name": spec.remote_name, "side_floor": spec.side_floor, "endpoint": spec.endpoint}


def _spec_of(doc: dict) -> reg.ToolSpec:
    return reg.ToolSpec(str(doc["name"]), str(doc.get("description", "")), doc.get("schema") or {"type": "object"},
                        str(doc["source"]), str(doc.get("tier", "approval")), str(doc.get("side_effect", "compute")),
                        frozenset(str(r) for r in doc.get("roles") or []), server=str(doc.get("server", "")),
                        remote_name=str(doc.get("remote_name", "")), side_floor=str(doc.get("side_floor", "")),
                        endpoint=str(doc.get("endpoint", "")))


def _tier_for(side: str) -> str:
    return "auto" if side in AUTO_SIDES else "approval"


def _check_schema(s) -> dict:
    from . import mcp_client  # noqa: PLC0415
    if s is None:
        s = {"type": "object"}
    if not isinstance(s, dict) or s.get("type") != "object":
        raise LoaderError("schema must be a JSON object schema ({\"type\": \"object\", ...})")
    if len(json.dumps(s)) > mcp_client.MAX_SCHEMA_BYTES:
        raise LoaderError("schema too large")
    try:
        mcp_client._schema_ok(s)
    except Exception as e:  # noqa: BLE001
        raise LoaderError(f"schema: {e}") from e
    return s


def _check_decl(d: dict, *, where: str) -> tuple[str, str, dict]:
    if not isinstance(d, dict):
        raise LoaderError(f"{where}: the declaration must be an object")
    name = str(d.get("name", ""))
    if not NAME_RE.fullmatch(name):
        raise LoaderError(f"{where}: name must match {NAME_RE.pattern}")
    desc = re.sub(r"\s+", " ", str(d.get("description", ""))).strip()[:MAX_DESC]
    if not desc:
        raise LoaderError(f"{where}: a description is required")
    return name, desc, _check_schema(d.get("schema"))


def _roles(d: dict) -> frozenset:
    from .agents import ROLES  # noqa: PLC0415
    roles = d.get("roles") if isinstance(d.get("roles"), list) else list(DEFAULT_ROLES)
    return frozenset(r for r in (str(x) for x in roles) if r in ROLES)


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


# ------------------------------------------------------------------ local/<name>.py
def _literal(node):
    try:
        return ast.literal_eval(node)
    except (ValueError, SyntaxError, TypeError):
        raise LoaderError("the declaration must be a literal (no names, no calls)") from None


def parse_local(src: str, fname: str = "tool.py") -> dict:
    """{"name", "description", "schema", "roles"} from the file, without importing it."""
    from . import toolsmith  # noqa: PLC0415
    try:
        tree = ast.parse(src)
    except SyntaxError as e:
        raise LoaderError(f"{fname}: syntax error line {e.lineno}") from None
    decl = None
    for n in tree.body:
        if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name) \
                and n.targets[0].id == "TOOL":
            decl = _literal(n.value)
        elif isinstance(n, ast.FunctionDef) and n.name == "run":
            for dec in n.decorator_list:
                if isinstance(dec, ast.Call) and isinstance(dec.func, ast.Name) and dec.func.id == "tool":
                    decl = {k.arg: _literal(k.value) for k in dec.keywords if k.arg}
    if decl is None:
        raise LoaderError(f"{fname}: no TOOL = {{...}} declaration and no @tool(...) on run()")
    problems = toolsmith.check_source(src)
    if problems:
        raise LoaderError(f"{fname}: refused by the static check: {', '.join(problems[:5])}")
    name, desc, schema = _check_decl(decl, where=fname)
    return {"name": name, "description": desc, "schema": schema, "roles": _roles(decl)}


def _local_spec(path: str) -> reg.ToolSpec:
    with open(path, "rb") as f:
        raw = f.read(MAX_FILE + 1)
    if len(raw) > MAX_FILE:
        raise LoaderError(f"{os.path.basename(path)}: larger than {MAX_FILE} bytes")
    d = parse_local(raw.decode("utf-8"), os.path.basename(path))
    return reg.ToolSpec("local:" + d["name"], d["description"], d["schema"], "local", "auto", "compute", d["roles"],
                        server="local", remote_name=os.path.basename(path), endpoint="sha256:" + sha256_bytes(raw))


# ------------------------------------------------------------------ oss/<project>/
def tree_sha(root: str) -> str:
    """sha256 over every file of the project (relative path + content), .git excluded. Deterministic, and the same
    algorithm as the runner's (All-hand-private runner/runner.py tree_sha).

    What the hash does not cover cannot run, so it is refused, never skipped: a symlink (file or directory), a
    __pycache__ directory, a compiled .pyc/.pyo file, anything that is not a regular file. Python follows symlinks and
    loads __pycache__ when importing, so skipping them let code run that the pinned hash never saw (audit C-3)."""
    h = hashlib.sha256()
    n = size = 0
    for dirpath, dirnames, filenames in os.walk(root):
        for d in dirnames:
            rel = os.path.relpath(os.path.join(dirpath, d), root)
            if d == ".git":
                continue
            if os.path.islink(os.path.join(dirpath, d)):
                raise LoaderError(f"symlink not allowed in a project: {rel}")
            if d == "__pycache__":
                raise LoaderError(f"__pycache__ not allowed in a project: {rel}")
        dirnames[:] = sorted(d for d in dirnames if d != ".git")
        for fn in sorted(filenames):
            p = os.path.join(dirpath, fn)
            rel = os.path.relpath(p, root)
            if os.path.islink(p):
                raise LoaderError(f"symlink not allowed in a project: {rel}")
            if not os.path.isfile(p):
                raise LoaderError(f"not a regular file: {rel}")
            if fn.endswith((".pyc", ".pyo")):
                raise LoaderError(f"compiled file not allowed in a project: {rel}")
            n += 1
            size += os.path.getsize(p)
            if n > MAX_TREE_FILES or size > MAX_TREE_BYTES:
                raise LoaderError("project too large")
            h.update(rel.replace(os.sep, "/").encode() + b"\0")
            with open(p, "rb") as f:
                h.update(sha256_bytes(f.read()).encode() + b"\n")
    return h.hexdigest()


def _oss_specs(project: str) -> list[reg.ToolSpec]:
    if not PROJECT_RE.fullmatch(project):
        raise LoaderError(f"oss/{project}: project name must match {PROJECT_RE.pattern}")
    root = os.path.join(oss_dir(), project)
    decl_path = os.path.join(root, "agos_tools.json")
    if not os.path.isfile(decl_path):
        raise LoaderError(f"oss/{project}: no agos_tools.json (see docs/TOOLS_IMPORT.md)")
    d = reg.read_json(decl_path, {})
    tools = d.get("tools")
    if not isinstance(tools, list) or not tools:
        raise LoaderError(f"oss/{project}/agos_tools.json: \"tools\" must be a non-empty list")
    sha = tree_sha(root)
    out = []
    for t in tools[:MAX_TOOLS_PER_PROJECT]:
        name, desc, schema = _check_decl(t, where=f"oss/{project}")
        entry = str(t.get("entry", ""))
        if not ENTRY_RE.fullmatch(entry):
            raise LoaderError(f"oss/{project}.{name}: entry must be \"module:function\"")
        side = str(t.get("side_effect", "compute"))
        if side not in reg.SIDE_EFFECTS:
            raise LoaderError(f"oss/{project}.{name}: side_effect must be one of {reg.SIDE_EFFECTS}")
        out.append(reg.ToolSpec(f"oss:{project}.{name}", desc, schema, "oss", _tier_for(side), side, _roles(t),
                                server=project, remote_name=entry, endpoint="sha256:" + sha))
    return out


# ------------------------------------------------------------------ pip entry points
def _pip_specs(errors: list) -> list[reg.ToolSpec]:
    """The pip tools the private runner lists (kind pip_list). Nothing is imported here."""
    from . import private_runner  # noqa: PLC0415
    if not private_runner.configured():
        return []
    try:
        listed_ = private_runner.list_pip(timeout_s=TIMEOUT_S)
    except private_runner.RunnerError as e:
        errors.append({"source": "pip", "where": "runner", "error": f"runner unreachable or refused: {e}"[:300],
                       "keep": "pip:"})
        return []
    for e in listed_["errors"]:
        errors.append({"source": "pip", "where": str(e.get("entry") or e.get("dist")), "error": str(e.get("error"))[:300]})
    out = []
    for t in listed_["tools"]:
        try:
            dist, entry, rsha = str(t["dist"]), str(t["entry"]), str(t["record_sha"])
            if not (ENTRY_RE.fullmatch(entry) and re.fullmatch(r"[0-9a-f]{64}", rsha)):
                raise LoaderError("bad entry or record_sha from the runner")
            dist_n = re.sub(r"[^a-z0-9_]", "_", dist.lower())
            decl = dict(t.get("decl") or {})
            name, desc, schema = _check_decl(decl, where=f"pip:{dist_n}")
            side = str(decl.get("side_effect", "compute"))
            if side not in reg.SIDE_EFFECTS:
                raise LoaderError("bad side_effect")
            out.append(reg.ToolSpec(f"pip:{dist_n}.{name}", desc, schema, "pip", _tier_for(side), side, _roles(decl),
                                    server=dist, remote_name=entry, endpoint="sha256:" + rsha))
        except (LoaderError, KeyError, TypeError) as e:
            errors.append({"source": "pip", "where": str(t.get("entry")), "error": str(e)[:300]})
    return out


# ------------------------------------------------------------------ discovery
def scan() -> tuple[list[reg.ToolSpec], list[dict]]:
    """Every tool found on disk now (nothing registered yet) and every error, per file/project."""
    specs: list[reg.ToolSpec] = []
    errors: list[dict] = []
    if os.path.isdir(local_dir()):
        for fn in sorted(os.listdir(local_dir())):
            if not fn.endswith(".py") or fn.startswith((".", "_")):
                continue
            try:
                specs.append(_local_spec(os.path.join(local_dir(), fn)))
            except (LoaderError, OSError, UnicodeDecodeError) as e:
                errors.append({"source": "local", "where": fn, "error": str(e)[:300]})
    if os.path.isdir(oss_dir()):
        for proj in sorted(os.listdir(oss_dir())):
            if proj.startswith(".") or not os.path.isdir(os.path.join(oss_dir(), proj)):
                continue
            try:
                specs.extend(_oss_specs(proj))
            except (LoaderError, OSError) as e:
                errors.append({"source": "oss", "where": proj, "error": str(e)[:300]})
    specs.extend(_pip_specs(errors))
    try:
        from . import mcp_client  # noqa: PLC0415
        for s in mcp_client.registered_tools():
            specs.append(s)
    except Exception as e:  # noqa: BLE001
        errors.append({"source": "mcp", "where": "mcp_servers.json", "error": str(e)[:300]})
    seen, uniq = set(), []
    for s in specs:
        if s.name in seen:
            errors.append({"source": s.source, "where": s.name, "error": "duplicate name: skipped"})
            continue
        seen.add(s.name)
        uniq.append(s)
    return uniq, errors


def discover(accept: list[str] | None = None, actor: str = "system") -> dict:
    """Scan, then update the runtime admission list (tool_discovery.json) and the default tiers. Returns what changed (owner view)."""
    if not reg.writable():
        raise LoaderError("tools directory not writable")
    accept = {str(a) for a in (accept or [])}
    found, errors = scan()
    report = {"at": int(time.time()), "found": len(found), "added": [], "changed": [], "accepted": [], "missing": [],
              "unchanged": 0, "errors": [{k: v for k, v in e.items() if k != "keep"} for e in errors]}
    with _LOCK:
        m = dict(load_manifest())
        m.pop("error", None)
        tools = dict(m.get("tools") or {})
        live = set()
        for spec in found:
            live.add(spec.name)
            sha = reg.spec_sha(spec)
            cur = tools.get(spec.name)
            doc = {"spec": _spec_doc(spec), "spec_sha": sha, "status": "active", "seen_at": report["at"],
                   "default_tier": _tier_for(spec.side_effect) if spec.is_mcp else spec.tier}
            if cur is None:
                tools[spec.name] = {**doc, "discovered_at": report["at"],
                                    "accepted_by": actor[:20] if spec.name in accept else "discovery"}
                report["added"].append(spec.name)
            elif cur.get("spec_sha") == sha and cur.get("status") == "active":
                cur["seen_at"] = report["at"]
                if spec.name in accept and cur.get("accepted_by") in (None, "", "discovery"):
                    cur["accepted_by"] = actor[:20]  # audit 2026-12-27 M-2: the owner accepts what discovery found
                    report["accepted"].append(spec.name)
                else:
                    report["unchanged"] += 1
            elif spec.name in accept or (cur.get("spec_sha") == sha and cur.get("status") == "missing"):
                tools[spec.name] = {**doc, "discovered_at": cur.get("discovered_at", report["at"]),
                                    "accepted_by": actor[:20] if spec.name in accept else "discovery"}
                report["accepted"].append(spec.name)
            else:
                cur.update(status="changed", pending=doc, seen_at=report["at"])
                report["changed"].append(spec.name)
        keep = tuple(e["keep"] for e in errors if e.get("keep"))  # a source that could not be read this time
        for name, cur in tools.items():
            if name not in live and keep and name.startswith(keep):
                continue
            if name not in live and cur.get("status") != "missing":
                cur["status"] = "missing"
                report["missing"].append(name)
        m["tools"] = tools
        _save_manifest(m)
    for name in report["added"] + report["accepted"]:
        _default_tier(name, actor)
    for name in report["changed"]:
        reg.audit("discovery_spec_changed", name, "system", "refused until the owner accepts it", run_id="")
    try:  # the full manifest of the tools directory now lists what was discovered (and audits the difference)
        from . import tool_contract  # noqa: PLC0415
        report["manifest_sha256"] = tool_contract.snapshot().get("sha256")
    except Exception as e:  # noqa: BLE001
        report["errors"].append({"source": "manifest", "where": "tool_manifest.json", "error": str(e)[:200]})
    if report["added"] or report["accepted"] or report["changed"] or report["missing"]:
        reg.audit("tools_discovered", "", actor, json.dumps({k: len(report[k]) for k in
                                                              ("added", "accepted", "changed", "missing")}), run_id="")
    return report


def _default_tier(name: str, actor: str) -> None:
    spec = reg.get(name)
    e = (load_manifest().get("tools") or {}).get(name) or {}
    if spec is None:
        return
    ov = reg.overrides().get(name) or {}
    if ov.get("by") not in (None, "discovery"):
        return  # the owner decided this tool himself: discovery never overwrites his decision
    # audit 2026-12-27 M-2: a tool that discovery found by itself (accepted_by "discovery") is never "auto": each call
    # waits for the owner's approval until the owner accepts the tool (accept=[name]), which gives its default tier
    tier = e.get("default_tier") or spec.tier
    if e.get("accepted_by") in (None, "discovery") and tier == "auto":
        tier = "approval"
    try:
        reg.set_override(name, "discovery", tier=tier)
    except reg.ToolPolicyError:
        pass


def registered_tools() -> list[reg.ToolSpec]:
    """The active discovered tools as registry specs (merged by tool_registry._live_tools). MCP tools come from
    app/mcp_client.py itself; the runtime admission list (tool_discovery.json) only admits them."""
    out = []
    for name, e in (load_manifest().get("tools") or {}).items():
        if e.get("status") != "active" or not is_discovered_name(name):
            continue
        try:
            out.append(_spec_of(e["spec"]))
        except (KeyError, TypeError):
            continue
    return out


def listed(spec: reg.ToolSpec) -> dict | None:
    """Runtime admission: None when the runtime admission list (tool_discovery.json) has this exact spec active; otherwise why not."""
    m = load_manifest()
    now = reg.spec_sha(spec)
    if m.get("error"):
        return {"reason": "runtime_manifest_" + m["error"], "current_sha": now}
    e = (m.get("tools") or {}).get(spec.name)
    if not isinstance(e, dict):
        return {"reason": "undiscovered", "current_sha": now}
    if e.get("status") != "active":
        return {"reason": str(e.get("status")), "current_sha": now}
    if e.get("spec_sha") != now:
        return {"reason": "spec_changed", "current_sha": now, "listed_sha": str(e.get("spec_sha", ""))[:64]}
    return None


def listing() -> list[dict]:
    out = []
    ovs = reg.overrides()
    for name, e in sorted((load_manifest().get("tools") or {}).items()):
        s = e.get("spec") or {}
        out.append({"name": name, "source": s.get("source"), "status": e.get("status"),
                    "side_effect": s.get("side_effect"), "default_tier": s.get("tier"),
                    "tier": (ovs.get(name) or {}).get("tier", s.get("tier")), "description": s.get("description", ""),
                    "spec_sha": str(e.get("spec_sha", ""))[:16], "discovered_at": e.get("discovered_at"),
                    "accepted_by": e.get("accepted_by"),
                    "pending_sha": str((e.get("pending") or {}).get("spec_sha", ""))[:16] or None})
    return out


# ------------------------------------------------------------------ execution (only as tool_registry.execute's runner)
TOOL_SHIM = "def tool(*_a, **_k):\n    return lambda f: f\n\n"


async def execute(spec: reg.ToolSpec, args: dict) -> str:
    if spec.source == "local":
        return await _run_local(spec, args)
    if spec.source == "oss":
        return await _run_oss(spec, args)
    if spec.source == "pip":
        return await _run_pip(spec, args)
    return f"خطأ: مصدر الأداة '{spec.source}' غير معروف؛ لم يُنفَّذ شيء."


def _changed(spec: reg.ToolSpec, now: str) -> str:
    reg.audit("discovered_code_changed", spec.name, "system", f"now {now[:16]}", run_id="")
    return (f"خطأ: محتوى الأداة {spec.name} تغيّر بعد اكتشافها، فلم تُشغَّل. أعد الاكتشاف واقبل النسخة الجديدة "
            "من صفحة المالك.")


async def _run_local(spec: reg.ToolSpec, args: dict) -> str:
    from . import private_runner, toolsmith  # noqa: PLC0415
    path = os.path.join(local_dir(), os.path.basename(spec.remote_name))
    try:
        with open(path, "rb") as f:
            raw = f.read(MAX_FILE + 1)
    except OSError:
        return f"خطأ: ملف الأداة {spec.name} غير موجود؛ لم يُنفَّذ شيء."
    if "sha256:" + sha256_bytes(raw) != spec.endpoint:
        return _changed(spec, sha256_bytes(raw))
    nonce = secrets.token_hex(12)
    program = toolsmith._program(TOOL_SHIM + raw.decode("utf-8"), None, args, nonce)
    where = toolsmith.isolation()
    try:
        if where:
            _, out = await toolsmith.isolated(program, "local-" + spec.name.split(":", 1)[1])
        elif private_runner.configured():
            where = "runner"
            out = await private_runner.run_python(program, timeout_s=TIMEOUT_S)
        else:
            return (f"خطأ: لا توجد بيئة معزولة لتشغيل الأداة {spec.name} (لا sandbox ولا Docker ولا مشغّل خاص)؛ "
                    "لا تُشغَّل الأدوات المحلية على الخادم نفسه أبدًا. لم يُنفَّذ شيء.")
    except (toolsmith.ToolsmithError, private_runner.RunnerError) as e:
        return f"خطأ: تعذر تشغيل الأداة {spec.name} معزولة ({where or 'none'}): {e}"
    res = toolsmith._result(out.get("stdout", ""), nonce)
    if res is None or out.get("exit") != 0:
        return f"خطأ: فشلت الأداة {spec.name} ({where}): {(out.get('stderr') or '')[-400:]}"
    return json.dumps(res.get("output"), ensure_ascii=False, default=str)[:20_000]


async def _run_oss(spec: reg.ToolSpec, args: dict) -> str:
    from . import private_runner  # noqa: PLC0415
    root = os.path.join(oss_dir(), spec.server)
    try:
        now = await asyncio.to_thread(tree_sha, root)
    except (LoaderError, OSError) as e:
        return f"خطأ: مشروع الأداة {spec.name} غير متاح ({e}); لم يُنفَّذ شيء."
    if "sha256:" + now != spec.endpoint:
        return _changed(spec, now)
    if not private_runner.configured():
        return (f"خطأ: الأداة {spec.name} من مشروع مفتوح المصدر وتعمل فقط على المشغّل الخاص (AGOS_RUNNER_URL)، "
                "وهو غير مضبوط هنا؛ لم يُنفَّذ شيء.")
    try:
        out = await private_runner.run_oss(spec.server, spec.remote_name, args, tree_sha=now, timeout_s=TIMEOUT_S)
    except private_runner.RunnerError as e:
        return f"خطأ: المشغّل الخاص رفض أو فشل في تشغيل {spec.name}: {e}"
    if not out.get("ok"):
        return f"خطأ: فشلت الأداة {spec.name} على المشغّل الخاص: {str(out.get('error') or out.get('stderr'))[-400:]}"
    return json.dumps(out.get("result"), ensure_ascii=False, default=str)[:20_000]


async def _run_pip(spec: reg.ToolSpec, args: dict) -> str:
    """A pip tool runs only on the private runner, pinned to the RECORD hash seen at discovery."""
    from . import private_runner  # noqa: PLC0415
    if not private_runner.configured():
        return (f"خطأ: الأداة {spec.name} حزمة pip وتعمل فقط على المشغّل الخاص (AGOS_RUNNER_URL)، وهو غير مضبوط "
                "هنا؛ لا تُشغَّل حزم pip داخل عملية التطبيق أبدًا. لم يُنفَّذ شيء.")
    try:
        out = await private_runner.run_pip(spec.server, spec.remote_name, args,
                                           record_sha=spec.endpoint.removeprefix("sha256:"), timeout_s=TIMEOUT_S)
    except private_runner.RunnerError as e:
        if e.status == 409:
            return _changed(spec, str(e.doc.get("record_sha") or "")) + f" ({e.doc.get('differs') or 'RECORD'})"
        if e.status == 404:
            return f"خطأ: الأداة {spec.name} لم تعد مثبتة على المشغّل الخاص؛ لم يُنفَّذ شيء."
        return f"خطأ: المشغّل الخاص رفض أو فشل في تشغيل {spec.name}: {e}"
    if not out.get("ok"):
        return f"خطأ: فشلت الأداة {spec.name} على المشغّل الخاص: {str(out.get('error') or out.get('stderr'))[-400:]}"
    r = out.get("result")
    return r if isinstance(r, str) else json.dumps(r, ensure_ascii=False, default=str)[:20_000]


# ------------------------------------------------------------------ import (owner)
GIT_UNAVAILABLE = ("استيراد git غير متاح في الإنتاج. استخدم البديل: انسخ المشروع إلى data/vault/oss/<project>/ ثم "
                   "اضغط \"اكتشف الآن\".")


def git_available() -> bool:
    """Whether import_git can work here: the production image has no git (docs/TOOLS_IMPORT.md)."""
    return bool(shutil.which("git"))


GIT_URL = re.compile(r"^https://[A-Za-z0-9.-]+/[A-Za-z0-9_.\-/]+?(?:\.git)?$")


def import_git(url: str, project: str = "", ref: str = "") -> dict:
    """Copy an open-source project into <tools dir>/oss/<project>/ (a shallow clone, no submodules, no hooks run).
    It becomes tools once it has an agos_tools.json and discovery runs."""
    if not GIT_URL.fullmatch(url or ""):
        raise LoaderError("git url must be https://host/owner/repo")
    project = (project or url.rstrip("/").split("/")[-1].removesuffix(".git")).lower()
    if not PROJECT_RE.fullmatch(project):
        raise LoaderError(f"project name must match {PROJECT_RE.pattern}")
    if ref and not re.fullmatch(r"[A-Za-z0-9._/-]{1,100}", ref):
        raise LoaderError("bad ref")
    dest = os.path.join(oss_dir(), project)
    if os.path.exists(dest):
        raise LoaderError(f"oss/{project} already exists (remove it first to re-import)")
    if not git_available():
        raise LoaderError(GIT_UNAVAILABLE)
    os.makedirs(oss_dir(), mode=0o755, exist_ok=True)
    cmd = ["git", "-c", "core.hooksPath=/dev/null", "-c", "protocol.file.allow=never", "clone", "--depth", "1",
           "--no-recurse-submodules", *(["--branch", ref] if ref else []), "--", url, dest]
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "GIT_TERMINAL_PROMPT": "0", "HOME": "/tmp"}
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=180, env=env, check=False)
    except subprocess.TimeoutExpired:
        shutil.rmtree(dest, ignore_errors=True)
        raise LoaderError("git clone timed out") from None
    if p.returncode != 0:
        shutil.rmtree(dest, ignore_errors=True)
        raise LoaderError("git clone failed: " + (p.stderr or "")[-300:])
    commit = subprocess.run(["git", "-C", dest, "rev-parse", "HEAD"], capture_output=True, text=True, env=env,
                            check=False).stdout.strip()
    try:
        tree_sha(dest)  # a symlink, __pycache__ or .pyc in the clone: refused at import, not at the first call
    except LoaderError as e:
        shutil.rmtree(dest, ignore_errors=True)
        raise LoaderError(f"import refused: {e}") from None
    for dirpath, dirnames, filenames in os.walk(dest):  # the runner reads the tree as another uid: world-readable
        for n in dirnames:
            os.chmod(os.path.join(dirpath, n), 0o755)
        for n in filenames:
            p2 = os.path.join(dirpath, n)
            if not os.path.islink(p2):
                os.chmod(p2, 0o644)
    os.chmod(dest, 0o755)
    reg.audit("tool_imported", f"oss:{project}", "owner", json.dumps({"url": url, "commit": commit[:40]}), run_id="")
    return {"project": project, "path": dest, "commit": commit,
            "has_declaration": os.path.isfile(os.path.join(dest, "agos_tools.json"))}


# ---- tool source (app/ports.py, ToolSource), registered at import ----------------------------------------------
# tool_registry never imports this module; each hook is looked up by name at call time, so a monkeypatched module
# attribute is the one that runs.
def _register_tool_source() -> None:
    from . import ports  # noqa: PLC0415
    ports.register_tool_source("discovered", registered_tools=lambda: registered_tools(),
                               execute=lambda spec, a: execute(spec, a), listed=lambda spec: listed(spec))


_register_tool_source()
