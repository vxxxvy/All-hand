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
    # os.fork / os.execv: the subreaper of the opt-in local run_python (app/local_seccomp.py::reap_main)
    "local_process": {"subprocess.run", "asyncio.create_subprocess_exec", "os.fork", "os.execv",
                      # C3 crisis model (review 12 §3-3): spawn workers and the worker's Pipe end; only at the two
                      # pinned app/crisis_model.py sites
                      "multiprocessing.get_context", "param.send"},
    "offline_cli": {"subprocess.run", "socket.getaddrinfo", "subprocess.Popen",  # Popen: #581 volume check
                    "socket.create_connection"},  # the OSS runner probing its own task-scoped proxy
    # the factory (app/egress.py) and the two sync Vault calls, whose URL is wrapped in egress.check_infra(...)
    "infra_backend": {INFRA, "factory", "httpx.AsyncClient", "httpx.request", "httpx.post"},
    "model_egress": {"httpx.AsyncClient"},
    "internal_worker": {"httpx.AsyncClient", "httpx.AsyncHTTPTransport"},  # UDS transport to the local sandbox
    "worker_service": {"socket.getaddrinfo", "*.goto", "playwright.async_api.async_playwright",
                       "asyncio.create_subprocess_exec", "subprocess.run",  # subprocess.run: gawk corpus (#565)
                       # the browser's address-pinning proxy (review 2026-12-29): connects only to a vetted address
                       "asyncio.open_connection", "asyncio.start_server"},
    # the deny-by-default CONNECT proxy (#540): a separate process in front of the worker namespace, never imported
    # by the server (test_egress_proxy_is_not_imported_by_the_server)
    "egress_proxy": {"asyncio.start_server", "*.getaddrinfo", "asyncio.open_connection"},
    # the owner's explicit import of an open-source project (POST /api/admin/tools/import, owner code): one shallow
    # `git clone` of a validated https URL, no hooks, no submodules, no file protocol, clean environment
    "owner_import": {"subprocess.run"},
    # an image build stage only (directive 10, E3): the file is COPY'd into the gawk build stage, never into a final
    # image; https sources only, and only bytes matching the pinned SHA-256 are kept (test_fetch_pinned.py)
    "build_fetch": {"urllib.request.urlopen"},
}

SB = "f'{sb.URL}/rest/v1/{TABLE}'"
ST = "f'{URL}/rest/v1/{TABLE}'"
PINNED = {
    # infra_backend: AGOS's own substrate; every request is checked by app/egress.py before it is sent
    "app/egress.py::infra_client": ("infra_backend", {"factory", "httpx.AsyncClient"}, set()),
    "app/anchor.py::VaultKV._send": ("infra_backend", {"httpx.request"}, {"egress.check_infra(self._url(stream))"}),
    "app/key_authority.py::_Transit.post": ("infra_backend", {"httpx.post"}, {"egress.check_infra(url)"}),
    # #580 operator script: _checked(url) is egress.check_infra(url) in this build (it falls back only without app/egress.py)
    "scripts/f4_staging_receipt.py::_http": ("infra_backend", {"httpx.request"}, {"_checked(url)"}),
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
    "app/store.py::_probe_cleanup": ("infra_backend", {INFRA}, {ST}),
    "app/store.py::_probe_cleanup_stale": ("infra_backend", {INFRA}, {ST}),
    "app/store.py::_probe_once": ("infra_backend", {INFRA}, {ST}),
    "app/store.py::_save": ("infra_backend", {INFRA}, {ST}),
    "app/tg_state.py::PostgRESTBackend._req": ("infra_backend", {INFRA}, {"f'{self.url}/rest/v1/{TABLE}'"}),
    "app/tg_state.py::PostgRESTBackend.scan.fingerprint": ("infra_backend", {INFRA},
                                                           {"f'{self.url}/rest/v1/rpc/agos_scan_fingerprint'"}),
    # model_egress: the client is built here; its only request is self._client.post(self._url()) whose URL passes
    # llm.model_destination (test_model_calls_pass_model_destination)
    "app/llm.py::LLM.__init__": ("model_egress", {"httpx.AsyncClient"}, set()),
    "app/providers.py::free_openrouter_models": ("model_egress", {"httpx.AsyncClient"},
                                                 {"model_destination(MODELS_URL)"}),
    "app/providers.py::local_models": ("model_egress", {"httpx.AsyncClient"}, {"model_destination(root + '/api/tags')"}),
    "app/providers.py::unload_local": ("model_egress", {"httpx.AsyncClient"}, {"model_destination(root + '/api/generate')"}),
    # internal_worker: AGOS's own workers, destination only from the server's environment / fixed socket URL
    "app/browser_sessions.py::_worker": ("internal_worker", {"httpx.AsyncClient"}, {"url.rstrip('/') + path"}),
    "app/monitor.py::_browser": ("internal_worker", {"httpx.AsyncClient"}, {"url.rstrip('/') + '/health'"}),
    "app/private_runner.py::_post": ("internal_worker", {"httpx.AsyncClient"}, {"url() + path"}),
    "app/sandbox.py::call": ("internal_worker", {"httpx.AsyncClient", "httpx.AsyncHTTPTransport"}, {"'http://sandbox' + path"}),
    "app/sandbox.py::status": ("internal_worker", {"httpx.AsyncClient", "httpx.AsyncHTTPTransport"}, {"'http://sandbox/health'"}),
    # local_process / dns_validation / offline_cli
    "scripts/receipts_volume_check.py::check_app": ("offline_cli", {"subprocess.Popen"}, set()),
    "scripts/receipts_volume_check.py::check_appenders": ("offline_cli", {"subprocess.Popen"}, set()),
    "scripts/receipts_volume_check.py::check_flock": ("offline_cli", {"subprocess.Popen"}, set()),
    "scripts/f4_staging_receipt.py::_git_head": ("offline_cli", {"subprocess.run"}, set()),
    "scripts/mutation_crisis_model.py::run": ("offline_cli", {"subprocess.run"}, set()),
    "scripts/ledger_pr_states.py::_gh": ("offline_cli", {"subprocess.run"}, set()),
    "scripts/ledger_pr_states.py::_git": ("offline_cli", {"subprocess.run"}, set()),
    "scripts/ledger_pr_states.py::_pytest": ("offline_cli", {"subprocess.run"}, set()),
    "scripts/mutation_ledger_pr_states.py::run": ("offline_cli", {"subprocess.run"}, set()),
    "scripts/rebuild_sha_map.py::git": ("offline_cli", {"subprocess.run"}, set()),
    "scripts/f4_staging_receipt.py::_run_child": ("offline_cli", {"subprocess.run"}, set()),
    # C3 crisis model: spawn workers; conn is the multiprocessing Pipe end the parent passed (Pool._spawn)
    "app/crisis_model.py::Pool.__init__": ("local_process", {"multiprocessing.get_context"}, set()),
    "app/crisis_model.py::_serve": ("local_process", {"param.send"}, set()),
    "app/research/documents.py::_run_worker": ("local_process", {"asyncio.create_subprocess_exec"}, set()),
    "app/sandbox.py::mock_sandbox.handler": ("local_process", {"subprocess.run"}, set()),
    "app/tools.py::_run_local": ("local_process", {"asyncio.create_subprocess_exec"}, set()),
    # the subreaper of the opt-in local run_python (AGOS_LOCAL_EXEC=1): execs the job's own Python, no network
    "app/local_seccomp.py::reap_main": ("local_process", {"os.execv", "os.fork"}, set()),
    "app/toolsmith.py::_run_docker": ("local_process", {"asyncio.create_subprocess_exec"}, set()),
    "app/mcp_client.py::_resolve_checked": ("dns_validation", {"socket.getaddrinfo"}, set()),
    "app/tools.py::_resolve_public": ("dns_validation", {"socket.getaddrinfo"}, set()),
    "app/oss_mirror.py::_git": ("offline_cli", {"subprocess.run"}, set()),
    "app/oss_mirror.py::check_destination": ("offline_cli", {"socket.getaddrinfo"}, set()),
    # the OSS runner (runner host only): confined commands, the task-scoped egress proxy, the namespace check
    "app/oss_runner.py::run_confined": ("offline_cli", {"subprocess.Popen"}, set()),
    "app/oss_runner.py::proxy_session": ("offline_cli", {"subprocess.Popen", "socket.create_connection"}, set()),
    "app/oss_runner.py::netns_present": ("offline_cli", {"subprocess.run"}, set()),
    "app/oss_runner.py::reap_unit": ("offline_cli", {"subprocess.run"}, set()),
    "app/oss_runner.py::quota_mount": ("offline_cli", {"subprocess.run"}, set()),
    "app/oss_runner.py::quota_release": ("offline_cli", {"subprocess.run"}, set()),
    "sandbox_worker/fetch_pinned.py::fetch": ("build_fetch", {"urllib.request.urlopen"}, set()),
    # worker_service: separate processes (their own containers), driven only by signed requests from the app
    "browser_worker/pinproxy.py::handle": ("worker_service", {"asyncio.open_connection"}, set()),
    "browser_worker/pinproxy.py::resolve_vetted": ("worker_service", {"socket.getaddrinfo"}, set()),
    "browser_worker/pinproxy.py::start": ("worker_service", {"asyncio.start_server"}, set()),
    "browser_worker/safety.py::host_is_public": ("worker_service", {"socket.getaddrinfo"}, set()),
    "browser_worker/sessions.py::login_input": ("worker_service", {"*.goto"}, set()),
    "browser_worker/sessions.py::login_start": ("worker_service", {"*.goto"}, set()),
    "browser_worker/worker.py::_render": ("worker_service", {"*.goto"}, set()),
    "browser_worker/worker.py::_startup": ("worker_service", {"playwright.async_api.async_playwright"}, set()),
    "sandbox_worker/mcp_stdio.py::run_session": ("worker_service", {"asyncio.create_subprocess_exec"}, set()),
    "sandbox_worker/server.py::exec_": ("worker_service", {"asyncio.create_subprocess_exec"}, set()),
    "sandbox_worker/gawk_compat/run.py::run_case": ("worker_service", {"subprocess.run"}, set()),
    "app/tool_loader.py::import_git": ("owner_import", {"subprocess.run"}, set()),
    "app/toolsmith.py::_docker_rm": ("local_process", {"asyncio.create_subprocess_exec"}, set()),
    "app/image_inventory.py::_files": ("offline_cli", {"subprocess.run"}, set()),
    "app/oss_bundle_backup.py::backup": ("offline_cli", {"subprocess.run"}, set()),
    "app/oss_bundle_backup.py::restore": ("offline_cli", {"subprocess.run"}, set()),
    "app/egress_proxy.py::EgressProxy.serve": ("egress_proxy", {"asyncio.start_server"}, set()),
    "app/egress_proxy.py::system_resolver": ("egress_proxy", {"*.getaddrinfo"}, set()),
    "app/egress_proxy.py::tcp_opener": ("egress_proxy", {"asyncio.open_connection"}, set()),
}

VIOLATIONS = {
    # POLICIES refs are ("app.<module>", "<function>") constants (test_policy_loader_loads_only_app_constants)
    "app/tool_contract.py::policy_check": {"import:importlib", "importlib.import_module"},
    # BACKENDS factories pass crisis_model.factory_allowed (app.crisis_backends.* / tests.* only in dev or test),
    # in the parent and again in the worker (test_factory_allowed_only_names_crisis_backends_or_test_fakes)
    "app/crisis_model.py::<module>": {"import:importlib"},
    "app/crisis_model.py::_serve": {"importlib.import_module"},
    # prctl(PR_SET_DUMPABLE, 0): no core dumps / ptrace of the server process
    "app/main.py::<module>": {"import:ctypes"},
    # prctl and the seccomp BPF of the opt-in local run_python (no network for the job, a subreaper around it)
    "app/local_seccomp.py::<module>": {"import:ctypes"},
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
    """H1 (a): each gated site whose proof is its own guard (or the guarded factory it uses) is listed in COVERS with
    an existing refusal test. That the test really CALLS the site is proven behaviourally (profiler) by
    tests/test_outbound_refusals.py::test_covers_are_behavioural, not by the name check kept here as a cheap lint."""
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


ADMISSIONS = {"app.tool_contract.GATEWAY", "app.tool_contract.ENTRY", "app.tool_contract.RUN"}
ADMISSION_OWNERS = {"app/tool_contract.py", "app/tool_registry.py"}


def admission_misuse(ix) -> list[str]:
    """review L1: outside tool_contract / tool_registry an admission variable may only be READ in place
    (`<GATEWAY|ENTRY|RUN>.get()`). Binding it to another name (`G = tool_contract.GATEWAY`), passing it as an
    argument, storing it, or calling anything else on it is refused, so an alias cannot hide a `.set`."""
    bad = []
    for rel, m in ix.mods.items():
        if rel in ADMISSION_OWNERS:
            continue
        parents = {}
        for n in ast.walk(m.tree):
            for ch in ast.iter_child_nodes(n):
                parents[id(ch)] = n
        for n in ast.walk(m.tree):
            if not isinstance(n, (ast.Name, ast.Attribute)) or m.dotted(n) not in ADMISSIONS:
                continue
            p = parents.get(id(n))
            if isinstance(n, ast.Name) and isinstance(p, ast.Attribute) and p.value is n and \
                    m.dotted(p) in ADMISSIONS:
                continue  # `tool_contract` in `tool_contract.GATEWAY`: the Attribute node is checked instead
            gp = parents.get(id(p)) if p is not None else None
            if isinstance(p, ast.Attribute) and p.value is n and p.attr == "get" and isinstance(gp, ast.Call) \
                    and gp.func is p and not gp.args and not gp.keywords:
                continue
            bad.append(f"{rel}:{n.lineno} {ast.unparse(p) if p is not None else ast.unparse(n)}")
    return bad


def test_admissions_are_only_read_in_place(ix):
    assert not admission_misuse(ix), admission_misuse(ix)


@pytest.mark.parametrize("src", [
    "from app import tool_contract\nG = tool_contract.GATEWAY\ndef f():\n    G.set('credential_probe_read')\n",
    "from app.tool_contract import GATEWAY as G\ndef f():\n    G.set('x')\n",
    "from app import tool_contract\ndef f(h):\n    h(tool_contract.RUN)\n",
    "from app import tool_contract\ndef f():\n    return tool_contract.ENTRY\n",
    "from app import tool_contract\ndef f():\n    tool_contract.GATEWAY.set('x')\n",
    "from app import tool_contract\ndef f():\n    getattr(tool_contract.GATEWAY, 'se' + 't')('x')\n",
])
def test_admission_aliases_are_refused(src):
    assert admission_misuse(scan.Index({"app/zz_l1.py": src}))


def test_admission_read_in_place_is_allowed():
    src = "from app import tool_contract\nfrom app.tool_contract import RUN\ndef f():\n" \
          "    return tool_contract.GATEWAY.get() == 'x' and RUN.get()\n"
    assert not admission_misuse(scan.Index({"app/zz_l1.py": src}))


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
    # app/oss_bundle_backup.py is itself an offline operator CLI (#544): it verifies restored mirror bundles
    offline = {"app/oss_mirror.py", "app/oss_bundle_backup.py", "app/oss_runner.py"}
    bad = [rel for rel, m in ix.mods.items() if rel not in offline and rel.startswith("app/")
           and any(v.endswith(("oss_mirror", "oss_bundle_backup", "oss_runner")) for v in m.aliases.values())]
    assert not bad, bad


def test_egress_proxy_is_not_imported_by_the_server(ix):
    bad = [rel for rel, m in ix.mods.items() if rel != "app/egress_proxy.py" and rel.startswith("app/")
           and any(v.endswith("egress_proxy") for v in m.aliases.values())]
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
    # review #579 round 2, H3 (each one reproduced by the reviewer as undetected at 5370384e)
    "dunder_dict": "import httpx\ndef f(u):\n    return httpx.__dict__['post'](u)\n",
    "sys_modules": "import sys\ndef f(u):\n    return sys.modules['httpx'].post(u)\n",
    "sys_modules_get": "import sys\ndef f(u):\n    return sys.modules.get('httpx').post(u)\n",
    "sys_modules_dynamic": "import sys\ndef f(n, u):\n    return sys.modules[n].post(u)\n",
    "httpcore": "import httpcore\ndef f(u):\n    return httpcore.request('GET', u)\n",
    "httpx_transport": "import httpx\nasync def f(r):\n    return await httpx.AsyncHTTPTransport().handle_async_request(r)\n",
    "foreign_client": "from app import llm\nasync def f(cfg, u):\n    return await llm.LLM(cfg)._client.post(u)\n",
    "asyncio_subprocess_alias": "import asyncio.subprocess as asp\nasync def f():\n"
                                "    await asp.create_subprocess_exec('curl', 'https://x.example')\n",
    "anyio": "import anyio\nasync def f(h):\n    await anyio.connect_tcp(h, 443)\n",
    "xmlrpc": "import xmlrpc.client\ndef f(u):\n    return xmlrpc.client.ServerProxy(u).ping()\n",
    "vars_module": "import httpx\ndef f(u):\n    return vars(httpx)['post'](u)\n",
    "globals_literal": "import httpx\ndef f(u):\n    return globals()['httpx'].post(u)\n",
    "globals_dynamic": "import httpx\ndef f(n, u):\n    return globals()[n].post(u)\n",
    "webbrowser": "import webbrowser\ndef f(u):\n    webbrowser.open(u)\n",
    "multiprocessing": "import multiprocessing\ndef f(t):\n    multiprocessing.Process(target=t).start()\n",
    "runpy": "import runpy\ndef f(m):\n    runpy.run_module(m)\n",
    "socketserver": "import socketserver\ndef f(h):\n    socketserver.TCPServer((h, 0), None)\n",
    # review #579 round 2, H3 open item: clients passed to parameters without an annotation
    "untyped_param_post": "def f(c, u):\n    return c.post(u)\n",
    "untyped_param_stream": "async def f(c, u):\n    async with c.stream('GET', u) as r:\n        return r\n",
}

UNTYPED_GET = {
    "positional": "import httpx\ndef g(c, u):\n    return c.get(u)\nasync def f(u):\n"
                  "    async with httpx.AsyncClient() as c:\n        return g(c, u)\n",
    "keyword": "import httpx\ndef g(u, c=None):\n    return c.get(u)\ndef f(u):\n    c = httpx.Client()\n"
               "    return g(u, c=c)\n",
    "method": "import httpx\nclass K:\n    def g(self, c, u):\n        return c.get(u)\n"
              "    def f(self, u):\n        with httpx.Client() as c:\n            return self.g(c, u)\n",
    "from_factory": "import httpx\ndef mk():\n    return httpx.Client()\ndef g(c, u):\n    return c.get(u)\n"
                    "def f(u):\n    c = mk()\n    return g(c, u)\n",
}


@pytest.mark.parametrize("name", sorted(UNTYPED_GET))
def test_untyped_client_param_get_is_a_site(name):
    ix = scan.Index({"app/zz_p.py": UNTYPED_GET[name]})
    assert any("param.get" in v for v in ix.sites.values()), (name, ix.sites)


def test_dict_get_on_untyped_param_is_not_a_site():
    """Control: `.get` on a parameter that never receives a client is a dict lookup, not a site."""
    ix = scan.Index({"app/zz_p.py": "def g(d, k):\n    return d.get(k)\ndef f():\n    return g({}, 'a')\n"})
    assert not ix.sites, ix.sites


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
    # review #579 round 2, H1: the three counterfeits the reviewer proved end to end, plus close variants
    "inverted_none": "import httpx\nfrom app import tool_contract\ndef f(url):\n"
                     "    if tool_contract.GATEWAY.get() not in (None, ''):\n        raise RuntimeError\n"
                     "    return httpx.post(url)\n",
    "inverted_none_ne": "import httpx\nfrom app import tool_contract\ndef f(url):\n"
                        "    if tool_contract.GATEWAY.get() != None:\n        raise RuntimeError\n"
                        "    return httpx.post(url)\n",
    "inverted_empty": "import httpx\nfrom app import tool_contract\ndef f(url):\n"
                      "    if tool_contract.GATEWAY.get() != '':\n        raise RuntimeError\n    return httpx.post(url)\n",
    "self_compare": "import httpx\nfrom app import tool_contract\ndef f(url):\n"
                    "    if tool_contract.GATEWAY.get() != tool_contract.GATEWAY.get():\n        raise RuntimeError\n"
                    "    return httpx.post(url)\n",
    "call_in_body": "import httpx\nfrom app import tool_contract\ndef f(url):\n"
                    "    if tool_contract.GATEWAY.get() != 'x':\n        return httpx.post(url)\n"
                    "    return httpx.post(url)\n",
    "call_in_raise": "import httpx\nfrom app import tool_contract\ndef f(url):\n"
                     "    if tool_contract.GATEWAY.get() != 'x':\n        raise RuntimeError(httpx.post(url))\n"
                     "    return httpx.post(url)\n",
    "site_helper_in_body": "import httpx\nfrom app import tool_contract\ndef _send(url):\n    return httpx.post(url)\n"
                           "def f(url):\n    if tool_contract.GATEWAY.get() != 'x':\n        _send(url)\n"
                           "        raise RuntimeError\n    return httpx.post(url)\n",
    "verb_on_unknown_in_body": "import httpx\nfrom app import tool_contract\ndef f(url, c):\n"
                               "    if tool_contract.GATEWAY.get() != 'x':\n        c.post(url)\n"
                               "        raise RuntimeError\n    return httpx.post(url)\n",
    "parameter_rhs": "import httpx\nfrom app import tool_contract\ndef f(url, name):\n"
                     "    if tool_contract.GATEWAY.get() != name:\n        raise RuntimeError\n    return httpx.post(url)\n",
    "mutable_constant": "import httpx\nfrom app import tool_contract\nT = 'x'\ndef g():\n    global T\n    T = None\n"
                        "def f(url):\n    if tool_contract.GATEWAY.get() != T:\n        raise RuntimeError\n"
                        "    return httpx.post(url)\n",
    "empty_collection": "import httpx\nfrom app import tool_contract\nTOOLS = ()\ndef f(url):\n"
                        "    if tool_contract.GATEWAY.get() not in TOOLS:\n        raise RuntimeError\n"
                        "    return httpx.post(url)\n",
    "raising_guard_with_param": "import httpx\nfrom app import approvals\ndef f(url, kind):\n"
                                "    approvals.require_gateway(kind)\n    return httpx.post(url)\n",
}


@pytest.mark.parametrize("name", sorted(COUNTERFEITS))
def test_counterfeit_guards_fail_the_proof(name):
    ix = scan.Index({"app/zz_h1.py": COUNTERFEITS[name], "app/mcp_client.py": "def _admitted(cfg, ops):\n    return True\n",
                     "app/approvals.py": "def require_gateway(kind):\n    pass\n"})
    assert "app/zz_h1.py::f" in ix.sites
    assert not ix.guard_proof("app/zz_h1.py::f", GUARDS), name


def test_a_real_guard_passes_the_proof():
    """Control for the counterfeits: the accepted shape is accepted."""
    src = ("import httpx\nfrom app import tool_contract\ndef f(url):\n    \"\"\"doc\"\"\"\n"
           "    if tool_contract.GATEWAY.get() not in ('a', 'b'):\n        raise RuntimeError\n    return httpx.post(url)\n")
    assert scan.Index({"app/zz_ok.py": src}).guard_proof("app/zz_ok.py::f", GUARDS)


@pytest.mark.parametrize("op,rhs", [("!=", "'a'"), ("not in", "('a', 'b')"), ("!=", "T"), ("not in", "TS"),
                                     ("!=", "other.T"), ("not in", "other.TS")])
def test_constant_tool_names_pass_the_proof(op, rhs):
    """Controls for H1: a literal, a fixed tuple, and module constants (also another module's) are accepted."""
    src = ("import httpx\nfrom app import tool_contract, other\nT = 'a'\nTS = ('a', T)\ndef f(url):\n"
           f"    if tool_contract.GATEWAY.get() {op} {rhs}:\n        raise RuntimeError\n    return httpx.post(url)\n")
    ix = scan.Index({"app/zz_ok.py": src, "app/other.py": "T = 'b'\nTS = (T, 'c')\n"})
    assert ix.guard_proof("app/zz_ok.py::f", GUARDS), rhs


def test_audited_refusal_body_passes_the_proof():
    """Control: a guard body may record the refusal through local helpers that cannot reach the network."""
    src = ("import httpx\nfrom app import tool_contract\nT = 'a'\ndef _audit(x):\n    return dict(x=x)\n"
           "def f(url):\n    if tool_contract.GATEWAY.get() != T:\n        _audit(url)\n        return 'refused'\n"
           "    return httpx.post(url)\n")
    assert scan.Index({"app/zz_ok.py": src}).guard_proof("app/zz_ok.py::f", GUARDS)


def test_inventory_class_change_in_the_json_alone_is_refused(inv, ix):
    """H2 reproduction: reclassifying a gated site (or adding one) in the JSON alone fails test_non_gated_sites_are_pinned_here."""
    fake = json.loads(json.dumps(inv))
    fake["sites"]["app/tools.py::_brave"]["class"] = "dns_validation"
    non_gated = {k for k, e in fake["sites"].items() if e["class"] != "gated"}
    assert non_gated != set(PINNED)
