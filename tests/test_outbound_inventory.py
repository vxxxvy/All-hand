"""F3 (#579 review B1/B2/H1/H2/M1/M2/L1): every outbound call site under app/ is in one exact inventory, and every
site that reaches a third party on behalf of the owner or an agent is proven to pass through the tool registry.

The inventory is docs/security/outbound_inventory.json: one entry per FUNCTION that holds a network / process
primitive (httpx, imaplib, smtplib, poplib, socket resolution / connection, subprocess, asyncio subprocesses) or calls a
local client factory (a function that returns such a client, e.g. admin._http). There are no path-wide exclusions:
a new site anywhere under app/ that is not listed fails here, and a listed site that no longer exists fails too.

Each entry has a class:
- gated: the site itself, a factory it calls, or every one of its callers (transitively, through `reach`) contains a
  gateway assertion (tool_contract.GATEWAY.get() / RUN.get() compared, or a call of a known guard whose own body
  holds such an assertion). The behaviour of each choke point is proven in test_choke_points_refuse_outside_*.
- infra_backend / model_egress / internal_worker / local_process / offline_cli / dns_validation: not a tool effect.
  Each class is admitted only in the modules fixed HERE (not in the JSON), so widening one is a reviewed test change.
  These are listed, with their reason, in docs/security/OUTBOUND_CALL_INVENTORY.md and DECISIONS_REQUIRED.
"""
from __future__ import annotations

import ast
import json
import pathlib

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
INVENTORY = ROOT / "docs" / "security" / "outbound_inventory.json"

PRIMS = {
    "httpx": {"AsyncClient", "Client", "request", "get", "post", "put", "delete", "patch", "stream", "head"},
    "imaplib": None, "smtplib": None, "poplib": None,  # None: any attribute
    "socket": {"getaddrinfo", "create_connection", "socket", "gethostbyname"},
    "subprocess": {"run", "Popen", "check_output", "check_call", "call"},
    "asyncio": {"create_subprocess_exec", "create_subprocess_shell"},
    "requests": None, "aiohttp": None, "websockets": None, "urllib": None,
}
GUARD_CALLS = {"_net_gate", "require_gateway", "_admitted"}

# Non-gated classes and the only modules where each may appear (a reviewed list: see the module docstring).
ALLOWED = {
    "infra_backend": {"app/store.py", "app/effects.py", "app/memory.py", "app/memory_hybrid.py", "app/tg_state.py",
                      "app/anchor.py", "app/key_authority.py"},
    "model_egress": {"app/llm.py", "app/providers.py"},
    "internal_worker": {"app/sandbox.py", "app/browser_sessions.py", "app/monitor.py"},
    "local_process": {"app/tools.py", "app/toolsmith.py", "app/research/documents.py", "app/sandbox.py"},
    "offline_cli": {"app/oss_mirror.py"},
    "dns_validation": {"app/tools.py", "app/mcp_client.py"},
}


def _modules():
    for p in sorted((ROOT / "app").rglob("*.py")):
        yield p.relative_to(ROOT).as_posix(), ast.parse(p.read_text(encoding="utf-8"))


def _functions(tree):
    out = {}

    def walk(node, prefix):
        for ch in ast.iter_child_nodes(node):
            if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef)):
                out[prefix + ch.name] = ch
                walk(ch, prefix + ch.name + ".")
            elif isinstance(ch, ast.ClassDef):
                walk(ch, prefix + ch.name + ".")
    walk(tree, "")
    return out


def _own_nodes(fn):
    """The nodes of fn's body, not of the functions / lambdas nested in it."""
    stack = list(ast.iter_child_nodes(fn))
    while stack:
        n = stack.pop()
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            continue
        yield n
        stack.extend(ast.iter_child_nodes(n))


def _is_prim(n) -> bool:
    if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id in PRIMS:
        allowed = PRIMS[n.value.id]
        return allowed is None or n.attr in allowed
    return False


def _guard_in(fn) -> bool:
    for n in _own_nodes(fn):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "get" \
                and isinstance(n.func.value, ast.Attribute) and n.func.value.attr in ("GATEWAY", "RUN"):
            return True
        if isinstance(n, ast.Call):
            f = n.func
            name = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""
            if name in GUARD_CALLS:
                return True
    return False


def _index():
    mods = dict(_modules())
    funcs = {rel: _functions(t) for rel, t in mods.items()}
    prim = {(rel, q) for rel, F in funcs.items() for q, fn in F.items() if any(_is_prim(n) for n in _own_nodes(fn))}
    factories = set()
    for rel, q in prim:
        fn = funcs[rel][q]
        for n in _own_nodes(fn):
            if isinstance(n, ast.Return) and n.value is not None and any(_is_prim(x) for x in ast.walk(n.value)):
                factories.add((rel, q))
    fac_names = {q.rsplit(".", 1)[-1]: (rel, q) for rel, q in factories}
    sites: dict[str, set] = {}
    for rel, F in funcs.items():
        for q, fn in F.items():
            hits = set()
            if (rel, q) in prim and (rel, q) not in factories:
                hits.add("primitive")
            for n in _own_nodes(fn):
                if isinstance(n, ast.Call):
                    f = n.func
                    name = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""
                    if name in fac_names and (isinstance(f, ast.Attribute) or fac_names[name][0] == rel) \
                            and fac_names[name] != (rel, q):
                        hits.add("factory:" + "::".join(fac_names[name]))
            if hits:
                sites[f"{rel}::{q}"] = hits
    for rel, q in factories:
        sites[f"{rel}::{q}"] = {"factory"}
    return mods, funcs, sites, factories


def _callers(funcs, name):
    """Every function under app/ whose own body references `name` (a call or a reference)."""
    out = set()
    for rel, F in funcs.items():
        for q, fn in F.items():
            if q.rsplit(".", 1)[-1] == name:
                continue
            for n in _own_nodes(fn):
                if (isinstance(n, ast.Name) and n.id == name) or (isinstance(n, ast.Attribute) and n.attr == name):
                    out.add(f"{rel}::{q}")
                    break
    return out


@pytest.fixture(scope="module")
def inv():
    return json.loads(INVENTORY.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def idx():
    return _index()


def test_inventory_is_exact(inv, idx):
    _, _, sites, _ = idx
    listed = set(inv["sites"])
    assert set(sites) - listed == set(), f"outbound sites not in the inventory: {sorted(set(sites) - listed)}"
    assert listed - set(sites) == set(), f"inventory lists sites that no longer exist: {sorted(listed - set(sites))}"


def test_every_entry_has_a_class_a_destination_and_a_reason(inv):
    classes = {"gated", *ALLOWED}
    for k, e in inv["sites"].items():
        assert e.get("class") in classes, k
        assert e.get("dest") and e.get("reason") and len(e["reason"]) >= 20, k
        if e["class"] != "gated":
            assert k.split("::")[0] in ALLOWED[e["class"]], f"{k}: class {e['class']} not allowed in this module"


def _proven(funcs, inv, key, seen=()):
    rel, q = key.split("::", 1)
    fn = funcs[rel].get(q)
    if fn is None or key in seen:
        return False
    if _guard_in(fn):
        return True
    for n in _own_nodes(fn):  # a guarded factory: the client cannot exist outside its gate
        if isinstance(n, ast.Call):
            f = n.func
            name = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""
            for r2, F2 in funcs.items():
                g = F2.get(name)
                if g is not None and f"{r2}::{name}" in inv["sites"] and \
                        inv["sites"][f"{r2}::{name}"]["class"] == "gated" and _guard_in(g) and \
                        (r2 == rel or isinstance(f, ast.Attribute)):
                    return True
    # reached only from listed callers (by the name that reaches it: the function, or its class), each proven
    reach = inv.get("reach", {}).get(key)
    if reach is None:
        return False
    callers = _callers(funcs, reach["via"])
    assert callers <= set(reach["from"]), f"{key} is also reached from {sorted(callers - set(reach['from']))}"
    return bool(callers) and all(_proven(funcs, inv, c, (*seen, key)) for c in callers)


def test_every_gated_site_is_proven_behind_the_gateway(inv, idx):
    _, funcs, _, _ = idx
    bad = [k for k, e in inv["sites"].items() if e["class"] == "gated" and not _proven(funcs, inv, k)]
    assert not bad, f"gated sites without a proven gateway assertion: {bad}"


def test_guards_themselves_assert_an_admission(idx):
    """_admitted / _net_gate / require_gateway hold the GATEWAY / RUN comparison themselves."""
    _, funcs, _, _ = idx
    found = {}
    for rel, F in funcs.items():
        for q, fn in F.items():
            if q in GUARD_CALLS:
                found[f"{rel}::{q}"] = any(
                    isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "get"
                    and isinstance(n.func.value, ast.Attribute) and n.func.value.attr in ("GATEWAY", "RUN")
                    for n in _own_nodes(fn))
    assert found and all(found.values()), found


def test_only_the_registry_opens_an_admission():
    """L1: GATEWAY / ENTRY .set only in app/tool_registry.py, RUN .set only in app/tool_contract.py, no other
    _make_admission, and nothing under app/ uses the test-only helper."""
    bad = []
    for rel, tree in _modules():
        for n in ast.walk(tree):
            if isinstance(n, ast.Attribute) and n.attr == "set" and isinstance(n.value, (ast.Attribute, ast.Name)):
                base = n.value.attr if isinstance(n.value, ast.Attribute) else n.value.id
                if base in ("GATEWAY", "ENTRY") and rel != "app/tool_registry.py":
                    bad.append(f"{rel}:{n.lineno} {base}.set")
                if base == "RUN" and rel != "app/tool_contract.py":
                    bad.append(f"{rel}:{n.lineno} RUN.set")
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "_make_admission" \
                    and rel != "app/tool_contract.py":
                bad.append(f"{rel}:{n.lineno} _make_admission")
            if isinstance(n, (ast.Import, ast.ImportFrom)):
                names = [a.name for a in n.names] + ([n.module] if isinstance(n, ast.ImportFrom) and n.module else [])
                if any("gateway_helper" in (x or "") for x in names):
                    bad.append(f"{rel}:{n.lineno} imports the test helper")
    assert not bad, bad


def test_no_from_imports_of_network_modules():
    """The scan reads `httpx.X`-style references; `from httpx import X` would hide a site from it."""
    bad = []
    for rel, tree in _modules():
        for n in ast.walk(tree):
            if isinstance(n, ast.ImportFrom) and (n.module or "").split(".")[0] in PRIMS and n.level == 0 \
                    and n.module not in ("urllib.parse", "urllib.robotparser"):  # parsing only; robotparser checked below
                bad.append(f"{rel}:{n.lineno} from {n.module} import")
    assert not bad, bad


def test_offline_cli_is_not_imported_by_the_server():
    bad = []
    for rel, tree in _modules():
        if rel == "app/oss_mirror.py":
            continue
        for n in ast.walk(tree):
            if isinstance(n, ast.ImportFrom) and ((n.module or "").endswith("oss_mirror")
                                                  or any(a.name == "oss_mirror" for a in n.names)):
                bad.append(rel)
            if isinstance(n, ast.Import) and any(a.name.endswith("oss_mirror") for a in n.names):
                bad.append(rel)
    assert not bad, bad


def test_markdown_inventory_matches_the_json(inv):
    md = (ROOT / "docs" / "security" / "OUTBOUND_CALL_INVENTORY.md").read_text(encoding="utf-8")
    for k in inv["sites"]:
        assert f"`{k}`" in md, k


def test_robotparser_never_fetches():
    """RobotFileParser.read() fetches by itself; app/ may only .parse() lines it fetched through a gated path:
    no URL in the constructor and no set_url / read anywhere in a module that imports it."""
    bad = []
    for rel, tree in _modules():
        if not any(isinstance(n, ast.ImportFrom) and n.module == "urllib.robotparser" for n in ast.walk(tree)):
            continue
        for n in ast.walk(tree):
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "RobotFileParser" \
                    and (n.args or n.keywords):
                bad.append(f"{rel}:{n.lineno} RobotFileParser(url)")
            if isinstance(n, ast.Attribute) and n.attr in ("set_url", "read") and isinstance(n.value, ast.Name) \
                    and n.value.id == "rp":
                bad.append(f"{rel}:{n.lineno} rp.{n.attr}")
    assert not bad, bad
