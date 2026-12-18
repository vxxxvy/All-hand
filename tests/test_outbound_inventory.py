"""F3 (#579): every outbound call site in AGOS is in one exact inventory, and every site that reaches a third party
on behalf of the owner or an agent is PROVEN to sit behind the tool registry's admission.

Scanner: tests/outbound_scan.py (app/, browser_worker/, sandbox_worker/, scripts/; aliases, function-level and
relative imports, lambdas, class bodies, module top level and defs nested in control flow are all seen). The
inventory is docs/security/outbound_inventory.json (documentation of every site) and, for the security decisions,
this file itself:

- gated sites must carry a structural guard (outbound_scan.Index.guard_proof: an `if GATEWAY/RUN.get() != / not in`
  or `if not <bool guard>(...)` ending in raise / return, or a raising-guard call, BEFORE the first primitive), or call
  only a guarded factory, or be reachable only from listed callers that are themselves proven (`reach`). Guards are
  pinned by full key in GUARDS and their bodies are checked. Every gated site is also covered by a behavioural
  refusal test in tests/test_outbound_refusals.py (COVERS), with a recorder that must stay empty.
- every non-gated site is pinned HERE by its exact key, class, primitive kinds and destination expressions (PINNED).
  A new site, a new primitive or a new destination in a pinned site fails until this file is changed, which is a
  code-owner reviewed change. Each class admits only its own primitive kinds (CLASS_KINDS).
- constructs that would hide a primitive from the scan (__import__, importlib loading, getattr on a network module,
  eval / exec / compile, ctypes) are refused except at the pinned units in VIOLATIONS.
- the scanner is tested against a corpus of known evasions and counterfeit guards (both must be caught).
"""
from __future__ import annotations

import ast
import inspect
import json

import pytest

import outbound_scan as scan
import test_outbound_refusals as refusals

ROOT = scan.ROOT
INVENTORY = ROOT / "docs" / "security" / "outbound_inventory.json"

GUARDS = {
    "app/tools.py::_net_gate": "raise",
    "app/research/specialized.py::_net_gate": "raise",
    "app/approvals.py::require_gateway": "raise",
    "app/mcp_client.py::_admitted": "bool",
}

INFRA = "factory:app/egress.py::infra_client"
CLASS_KINDS = {
    "dns_validation": {"socket.getaddrinfo", "socket.gethostbyname"},
    "local_process": {"subprocess.run", "asyncio.create_subprocess_exec"},
    "offline_cli": {"subprocess.run", "socket.getaddrinfo"},
    # the factory (app/egress.py) and the two sync Vault calls, whose URL is wrapped in egress.check_infra(...)
    "infra_backend": {INFRA, "factory", "httpx.AsyncClient", "httpx.request", "httpx.post"},
    "model_egress": {"httpx.AsyncClient"},
    "internal_worker": {"httpx.AsyncClient"},
    "worker_service": {"socket.getaddrinfo", "*.goto", "playwright.async_api.async_playwright",
                       "asyncio.create_subprocess_exec"},
}

SB = "f'{sb.URL}/rest/v1/{TABLE}'"
ST = "f'{URL}/rest/v1/{TABLE}'"
PINNED = {
    # infra_backend: AGOS's own substrate; every request is checked by app/egress.py before it is sent
    "app/egress.py::infra_client": ("infra_backend", {"factory", "httpx.AsyncClient"}, set()),
    "app/anchor.py::VaultKV._send": ("infra_backend", {"httpx.request"}, {"egress.check_infra(self._url(stream))"}),
    "app/key_authority.py::_Transit.post": ("infra_backend", {"httpx.post"}, {"egress.check_infra(url)"}),
    "app/effects.py::PostgrestLedger._req": ("infra_backend", {INFRA}, {"f'{sb.URL}/rest/v1/run_effects'"}),
    "app/effects.py::PostgrestLedger.begin": ("infra_backend", {INFRA}, {"f'{sb.URL}/rest/v1/rpc/run_effects_begin'"}),
    "app/effects.py::PostgrestLedger.probe": ("infra_backend", {INFRA}, {"f'{sb.URL}/rest/v1/run_effects'"}),
    "app/effects.py::key_inventory.fingerprint": ("infra_backend", {INFRA},
                                                   {"f'{sb.URL}/rest/v1/rpc/agos_scan_fingerprint'"}),
    "app/memory.py::MemoryStore.add": ("infra_backend", {INFRA}, {"f'{sb.URL}/rest/v1/rpc/agos_memory_add'",
                                                                  "f'{sb.URL}/rest/v1/{TABLE}?on_conflict=id'"}),
    "app/memory.py::MemoryStore.by_run": ("infra_backend", {INFRA}, {SB}),
    "app/memory.py::MemoryStore.clear": ("infra_backend", {INFRA}, {SB}),
    "app/memory.py::MemoryStore.delete": ("infra_backend", {INFRA}, {SB}),
    "app/memory.py::MemoryStore.list_hashed": ("infra_backend", {INFRA}, {SB}),
    "app/memory.py::MemoryStore.update": ("infra_backend", {INFRA}, {SB}),
    "app/memory_hybrid.py::PostgrestBackend._req": ("infra_backend", {INFRA}, {"self._u(path)"}),
    "app/memory_hybrid.py::PostgrestBackend.probe": ("infra_backend", {INFRA},
                                                      {"self._u('memories')", "self._u('memory_vectors')"}),
    "app/memory_hybrid.py::backfill": ("infra_backend", {INFRA}, {"f'{sb.URL}/rest/v1/memories'"}),
    "app/store.py::claim_continuation": ("infra_backend", {INFRA}, {ST}),
    "app/store.py::list_for_owner": ("infra_backend", {INFRA}, {ST}),
    "app/store.py::list_paused": ("infra_backend", {INFRA}, {ST}),
    "app/store.py::load": ("infra_backend", {INFRA}, {ST}),
    "app/store.py::load_checked": ("infra_backend", {INFRA}, {ST}),
    "app/store.py::ping": ("infra_backend", {INFRA}, {ST}),
    "app/store.py::save": ("infra_backend", {INFRA}, {ST}),
    "app/tg_state.py::PostgRESTBackend._req": ("infra_backend", {INFRA}, {"f'{self.url}/rest/v1/{TABLE}'"}),
    "app/tg_state.py::PostgRESTBackend.scan.fingerprint": ("infra_backend", {INFRA},
                                                           {"f'{self.url}/rest/v1/rpc/agos_scan_fingerprint'"}),
    # model_egress: the client is built here; its only request is self._client.post(self._url()) whose URL passes
    # llm.model_destination (test_model_calls_pass_model_destination)
    "app/llm.py::LLM.__init__": ("model_egress", {"httpx.AsyncClient"}, set()),
    "app/providers.py::free_openrouter_models": ("model_egress", {"httpx.AsyncClient"},
                                                 {"model_destination(MODELS_URL)"}),
    # internal_worker: AGOS's own workers, destination only from the server's environment / fixed socket URL
    "app/browser_sessions.py::_worker": ("internal_worker", {"httpx.AsyncClient"}, {"url.rstrip('/') + path"}),
    "app/monitor.py::_browser": ("internal_worker", {"httpx.AsyncClient"}, {"url.rstrip('/') + '/health'"}),
    "app/sandbox.py::call": ("internal_worker", {"httpx.AsyncClient"}, {"'http://sandbox' + path"}),
    "app/sandbox.py::status": ("internal_worker", {"httpx.AsyncClient"}, {"'http://sandbox/health'"}),
    # local_process / dns_validation / offline_cli
    "app/research/documents.py::_run_worker": ("local_process", {"asyncio.create_subprocess_exec"}, set()),
    "app/sandbox.py::mock_sandbox.handler": ("local_process", {"subprocess.run"}, set()),
    "app/tools.py::_run_local": ("local_process", {"asyncio.create_subprocess_exec"}, set()),
    "app/toolsmith.py::_run_docker": ("local_process", {"asyncio.create_subprocess_exec"}, set()),
    "app/mcp_client.py::_resolve_checked": ("dns_validation", {"socket.getaddrinfo"}, set()),
    "app/tools.py::_resolve_public": ("dns_validation", {"socket.getaddrinfo"}, set()),
    "app/oss_mirror.py::_git": ("offline_cli", {"subprocess.run"}, set()),
    "app/oss_mirror.py::check_destination": ("offline_cli", {"socket.getaddrinfo"}, set()),
    # worker_service: separate processes (their own containers), driven only by signed requests from the app
    "browser_worker/safety.py::host_is_public": ("worker_service", {"socket.getaddrinfo"}, set()),
    "browser_worker/sessions.py::login_input": ("worker_service", {"*.goto"}, set()),
    "browser_worker/sessions.py::login_start": ("worker_service", {"*.goto"}, set()),
    "browser_worker/worker.py::_render": ("worker_service", {"*.goto"}, set()),
    "browser_worker/worker.py::_startup": ("worker_service", {"playwright.async_api.async_playwright"}, set()),
    "sandbox_worker/mcp_stdio.py::run_session": ("worker_service", {"asyncio.create_subprocess_exec"}, set()),
    "sandbox_worker/server.py::exec_": ("worker_service", {"asyncio.create_subprocess_exec"}, set()),
}

VIOLATIONS = {
    # POLICIES refs are ("app.<module>", "<function>") constants (test_policy_loader_loads_only_app_constants)
    "app/tool_contract.py::policy_check": {"import:importlib", "importlib.import_module"},
    # arithmetic check of «a op b = r» with no builtins, on an expression built from float literals only
    "app/verification_chain.py::calculations": {"eval"},
    # prctl(PR_SET_DUMPABLE, 0): no core dumps / ptrace of the server process
    "app/main.py::<module>": {"import:ctypes"},
}


@pytest.fixture(scope="module")
def inv():
    return json.loads(INVENTORY.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def ix():
    return scan.Index()


def test_inventory_is_exact(inv, ix):
    listed = set(inv["sites"])
    assert set(ix.sites) - listed == set(), f"outbound sites not in the inventory: {sorted(set(ix.sites) - listed)}"
    assert listed - set(ix.sites) == set(), f"inventory lists sites that no longer exist: {sorted(listed - set(ix.sites))}"


def test_every_entry_has_a_class_a_destination_and_a_reason(inv):
    for k, e in inv["sites"].items():
        assert e.get("class") in {"gated", *CLASS_KINDS}, k
        assert e.get("dest") and e.get("reason") and len(e["reason"]) >= 20, k


def test_non_gated_sites_are_pinned_here(inv, ix):
    """H2: the JSON cannot widen anything. Every non-gated site is pinned in this file by key, class, primitive kinds
    and destination expressions, and its class admits only its own kinds."""
    non_gated = {k for k, e in inv["sites"].items() if e["class"] != "gated"}
    assert non_gated == set(PINNED), (sorted(non_gated - set(PINNED)), sorted(set(PINNED) - non_gated))
    for k, (cls, kinds, dests) in PINNED.items():
        assert inv["sites"][k]["class"] == cls, k
        assert ix.sites[k] == kinds, (k, sorted(ix.sites[k]))
        assert kinds <= CLASS_KINDS[cls], (k, sorted(kinds - CLASS_KINDS[cls]))
        assert ix.dests(k) == dests, (k, sorted(ix.dests(k)))


def test_no_construct_hides_a_primitive(ix):
    """H3: __import__, importlib loading, getattr on a network module, eval / exec / compile and ctypes only at the
    pinned units."""
    assert ix.violations == VIOLATIONS, {k: v for k, v in ix.violations.items() if VIOLATIONS.get(k) != v}


def test_policy_loader_loads_only_app_constants():
    from app import tool_contract
    for name, ref in tool_contract.POLICIES.items():
        assert isinstance(ref, tuple) and len(ref) == 2 and ref[0].startswith("app.") and ref[1].isidentifier(), name


def test_guard_functions_compare_then_refuse(ix):
    for key, kind in GUARDS.items():
        ok = ix.raising_guard_ok(key) if kind == "raise" else ix.bool_guard_ok(key)
        assert ok, key


def _reached_by(ix, key, via):
    """Units that call the unit `via` (in the site's module), or name it anywhere (a reference can be called later)."""
    rel = key.split("::", 1)[0]
    target = f"{rel}::{via}"
    out = ix.callers(target)
    for k, u in ix._unit_items():
        q = k.split("::", 1)[1]
        if k == target or k.startswith(target + ".") or q == "<module>":
            continue
        if any((isinstance(n, ast.Name) and n.id == via) or (isinstance(n, ast.Attribute) and n.attr == via)
               for n in scan.own_nodes(u)):
            out.add(k)
    return {c for c in out if not (c == target or c.startswith(target + "."))}


def _proven(ix, inv, key, seen=()):
    if key in seen:
        return False
    if ix.guard_proof(key, GUARDS):
        return True
    fac = [k.split(":", 1)[1] for k in ix.sites.get(key, ()) if k.startswith("factory:")]
    if fac and all(inv["sites"].get(f, {}).get("class") == "gated" and ix.guard_proof(f, GUARDS) for f in fac) \
            and not (ix.sites[key] - {f"factory:{f}" for f in fac}):
        return True  # only clients built by guarded factories
    reach = inv.get("reach", {}).get(key)
    if reach is None:
        return False
    callers = _reached_by(ix, key, reach["via"])
    assert callers <= set(reach["from"]), f"{key} is also reached from {sorted(callers - set(reach['from']))}"
    return bool(callers) and all(_proven(ix, inv, c, (*seen, key)) for c in callers)


def test_every_gated_site_is_proven_behind_the_gateway(inv, ix):
    bad = [k for k, e in inv["sites"].items() if e["class"] == "gated" and not _proven(ix, inv, k)]
    assert not bad, f"gated sites without a structural gateway proof: {bad}"


def test_every_gated_choke_point_has_a_behavioural_refusal_test(inv, ix):
    """H1 (a): each gated site whose proof is its own guard (or the guarded factory it uses) is exercised by a
    refusal test in tests/test_outbound_refusals.py, and that test really names it."""
    src = {n: inspect.getsource(getattr(refusals, n)) for n in dir(refusals) if n.startswith("test_")}
    missing = []
    for k, e in inv["sites"].items():
        if e["class"] != "gated" or k in inv.get("reach", {}):
            continue
        own = ix.guard_proof(k, GUARDS)
        target = k if own else next(f.split(":", 1)[1] for f in ix.sites[k] if f.startswith("factory:"))
        tests = refusals.COVERS.get(target)
        if not tests:
            missing.append(target)
            continue
        leaf = target.split("::", 1)[1].rsplit(".", 1)[-1]
        for t in tests:
            assert t in src, (target, t)
            assert leaf in src[t], (target, t)
    assert not missing, f"gated choke points without a refusal test: {sorted(set(missing))}"


def test_only_the_registry_opens_an_admission(ix):
    """L1: GATEWAY / ENTRY .set only in app/tool_registry.py, RUN .set only in app/tool_contract.py, no other
    _make_admission, and nothing outside tests/ uses the test-only helper."""
    bad = []
    for rel, m in ix.mods.items():
        for n in ast.walk(m.tree):
            if isinstance(n, ast.Attribute) and n.attr in ("set", "reset"):
                d = m.dotted(n.value) or (n.value.id if isinstance(n.value, ast.Name) else "")
                base = d.rsplit(".", 1)[-1] if d else ""
                if base in ("GATEWAY", "ENTRY") and rel != "app/tool_registry.py":
                    bad.append(f"{rel}:{n.lineno} {base}.{n.attr}")
                if base == "RUN" and rel != "app/tool_contract.py":
                    bad.append(f"{rel}:{n.lineno} RUN.{n.attr}")
            if isinstance(n, ast.Call) and isinstance(n.func, (ast.Name, ast.Attribute)) and \
                    (n.func.id if isinstance(n.func, ast.Name) else n.func.attr) == "_make_admission" \
                    and rel != "app/tool_contract.py":
                bad.append(f"{rel}:{n.lineno} _make_admission")
            if isinstance(n, (ast.Import, ast.ImportFrom)):
                names = [a.name for a in n.names] + ([n.module] if isinstance(n, ast.ImportFrom) and n.module else [])
                if any("gateway_helper" in (x or "") for x in names):
                    bad.append(f"{rel}:{n.lineno} imports the test helper")
    assert not bad, bad


def test_model_calls_pass_model_destination(ix):
    """D6: the model client's only request is self._client.post(self._url(), ...), and _url returns
    model_destination(...) (https + MODEL_HOSTS / MODEL_EGRESS_HOSTS, checked before anything is sent)."""
    m = ix.mods["app/llm.py"]
    calls = []
    for q, u in m.units.items():
        for n in scan.own_nodes(u) if q != "<module>" else []:
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in scan.HTTP_VERBS \
                    and ast.unparse(n.func.value) == "self._client":
                calls.append((q, ast.unparse(n.args[0]) if n.args else ""))
    assert calls == [("LLM.chat", "self._url()")] or {c[1] for c in calls} == {"self._url()"}, calls
    ret = [n for n in ast.walk(m.units["LLM._url"]) if isinstance(n, ast.Return)]
    assert ret and all(isinstance(r.value, ast.Call) and ast.unparse(r.value.func) == "model_destination" for r in ret)


def test_offline_cli_is_not_imported_by_the_server(ix):
    bad = [rel for rel, m in ix.mods.items() if rel != "app/oss_mirror.py" and rel.startswith("app/")
           and any(v.endswith("oss_mirror") for v in m.aliases.values())]
    assert not bad, bad


def test_markdown_inventory_matches_the_json(inv):
    md = (ROOT / "docs" / "security" / "OUTBOUND_CALL_INVENTORY.md").read_text(encoding="utf-8")
    for k in inv["sites"]:
        assert f"`{k}`" in md, k


def test_robotparser_never_fetches(ix):
    """RobotFileParser.read() fetches by itself: no URL in its constructor, and no set_url / read on any name bound
    to one (app/research/access.py only .parse()s lines it fetched through the gated path)."""
    bad = []
    for rel, m in ix.mods.items():
        bound = set()
        for n in ast.walk(m.tree):
            if isinstance(n, ast.Call) and (m.dotted(n.func) or "").endswith("RobotFileParser"):
                if n.args or n.keywords:
                    bad.append(f"{rel}:{n.lineno} RobotFileParser(url)")
            if isinstance(n, ast.Assign) and isinstance(n.value, ast.Call) and \
                    (m.dotted(n.value.func) or "").endswith("RobotFileParser"):
                bound |= {ast.unparse(t) for t in n.targets}
        for n in ast.walk(m.tree):
            if isinstance(n, ast.Attribute) and n.attr in ("set_url", "read") and ast.unparse(n.value) in bound:
                bad.append(f"{rel}:{n.lineno} {ast.unparse(n)}")
    assert not bad, bad


# the scanner itself: known evasions must be caught, counterfeit guards must fail the proof

EVASIONS = {
    "alias": "import httpx as h\nasync def f(url):\n    async with h.AsyncClient() as c:\n        await c.post(url)\n",
    "from_import": "from httpx import post\ndef f(url):\n    return post(url)\n",
    "local_import": "def f(url):\n    import httpx\n    return httpx.post(url)\n",
    "importlib": "import importlib\ndef f(url):\n    return importlib.import_module('httpx').post(url)\n",
    "dunder_import": "def f(url):\n    return __import__('httpx').get(url)\n",
    "lambda": "import httpx\ng = lambda url: httpx.get(url)\n",
    "lambda_in_def": "import httpx\ndef f():\n    return lambda url: httpx.get(url)\n",
    "module_level": "import httpx\nhttpx.get('https://x.example')\n",
    "in_if_block": "import httpx\nif True:\n    def f(url):\n        return httpx.get(url)\n",
    "os_system": "import os\ndef f(cmd):\n    os.system(cmd)\n",
    "os_exec": "import os\ndef f():\n    os.execv('/bin/sh', ['sh'])\n",
    "open_connection": "import asyncio\nasync def f(h):\n    await asyncio.open_connection(h, 443)\n",
    "loop_connection": "import asyncio\nasync def f(h):\n    await asyncio.get_running_loop().create_connection(None, h, 443)\n",
    "http_client": "import http.client\ndef f(h):\n    http.client.HTTPSConnection(h).request('GET', '/')\n",
    "urllib_request": "import urllib.request\ndef f(u):\n    return urllib.request.urlopen(u)\n",
    "getattr": "import httpx\ndef f(url):\n    return getattr(httpx, 'po' + 'st')(url)\n",
    "raw_socket": "import socket\ndef f(h):\n    s = socket.socket()\n    s.connect((h, 443))\n",
    "smtplib": "import smtplib\ndef f(h):\n    smtplib.SMTP_SSL(h)\n",
    "subprocess_alias": "import subprocess as sp\ndef f():\n    sp.run(['curl', 'https://x.example'])\n",
    "eval": "def f(s):\n    return eval(s)\n",
    "ctypes": "import ctypes\n",
    "by_reference": "import imaplib\ndef f(h, x=None):\n    factory = x or imaplib.IMAP4_SSL\n    return factory(h)\n",
    "client_param": "import httpx\nasync def f(c: httpx.AsyncClient, u):\n    return await c.get(u)\n",
}


@pytest.mark.parametrize("name", sorted(EVASIONS))
def test_scanner_detects_known_evasions(name):
    ix = scan.Index({"app/zz_probe.py": EVASIONS[name]})
    assert ix.sites or ix.violations, f"scanner missed: {name}"


COUNTERFEITS = {
    "log_only": "import httpx\nfrom app import tool_contract\ndef f(url):\n    tool_contract.GATEWAY.get()\n"
                "    return httpx.post(url)\n",
    "after_the_call": "import httpx\nfrom app import tool_contract\ndef f(url):\n    r = httpx.post(url)\n"
                      "    if tool_contract.RUN.get() != 'x':\n        raise RuntimeError\n    return r\n",
    "ignored_bool": "import httpx\nfrom app.mcp_client import _admitted\ndef f(url):\n    _admitted({}, [])\n"
                    "    return httpx.post(url)\n",
    "shadow_guard": "import httpx\nfrom app import tool_contract\ndef _admitted(cfg, ops):\n"
                    "    tool_contract.GATEWAY.get()\n    return True\n"
                    "def f(url):\n    if not _admitted({}, []):\n        raise RuntimeError\n    return httpx.post(url)\n",
    "shadow_net_gate": "import httpx\ndef _net_gate(fn):\n    pass\ndef f(url):\n    _net_gate('f')\n"
                       "    return httpx.post(url)\n",
    "equality_not_refusal": "import httpx\nfrom app import tool_contract\ndef f(url):\n"
                            "    if tool_contract.GATEWAY.get() == 'x':\n        raise RuntimeError\n"
                            "    return httpx.post(url)\n",
    "body_does_not_exit": "import httpx\nfrom app import tool_contract\ndef f(url):\n"
                          "    if tool_contract.GATEWAY.get() != 'x':\n        print('no')\n    return httpx.post(url)\n",
    "returns_true": "import httpx\nfrom app import tool_contract\ndef f(url):\n"
                    "    if tool_contract.GATEWAY.get() != 'x':\n        return True\n    return httpx.post(url)\n",
    "other_contextvar": "import httpx\nimport contextvars\nGATEWAY = contextvars.ContextVar('g')\ndef f(url):\n"
                        "    if GATEWAY.get() != 'x':\n        raise RuntimeError\n    return httpx.post(url)\n",
}


@pytest.mark.parametrize("name", sorted(COUNTERFEITS))
def test_counterfeit_guards_fail_the_proof(name):
    ix = scan.Index({"app/zz_h1.py": COUNTERFEITS[name], "app/mcp_client.py": "def _admitted(cfg, ops):\n    return True\n"})
    assert "app/zz_h1.py::f" in ix.sites
    assert not ix.guard_proof("app/zz_h1.py::f", GUARDS), name


def test_a_real_guard_passes_the_proof():
    """Control for the counterfeits: the accepted shape is accepted."""
    src = ("import httpx\nfrom app import tool_contract\ndef f(url):\n    \"\"\"doc\"\"\"\n"
           "    if tool_contract.GATEWAY.get() not in ('a', 'b'):\n        raise RuntimeError\n    return httpx.post(url)\n")
    assert scan.Index({"app/zz_ok.py": src}).guard_proof("app/zz_ok.py::f", GUARDS)


def test_inventory_class_change_in_the_json_alone_is_refused(inv, ix):
    """H2 reproduction: reclassifying a gated site (or adding one) in the JSON alone fails test_non_gated_sites_are_pinned_here."""
    fake = json.loads(json.dumps(inv))
    fake["sites"]["app/tools.py::_brave"]["class"] = "dns_validation"
    non_gated = {k for k, e in fake["sites"].items() if e["class"] != "gated"}
    assert non_gated != set(PINNED)
