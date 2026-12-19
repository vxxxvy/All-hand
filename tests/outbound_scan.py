"""Static scanner behind tests/test_outbound_inventory.py (F3, #579 review H1/H2/H3).

It parses every Python file under SCAN_ROOTS and reports, per code unit (each function or method wherever it is
nested, each class body, and each module's top level; lambdas belong to the unit that holds them):
- primitive calls: a call whose target RESOLVES (through `import x as y`, `from x import y`, function-level and
  relative imports, dotted attribute chains) to a network / process primitive in PRIMS, or a method of that name on any
  object in METHOD_PRIMS (asyncio loop methods, playwright navigation, ...);
- factory calls: a call of a unit that returns a primitive (e.g. admin._http, egress.infra_client);
- violations: constructs that would hide a primitive from this scan: __import__, importlib loading, getattr on a
  network module, eval / exec / compile, ctypes. Each is refused unless its exact unit key is pinned in the test.
It also proves gateway guards structurally (guard_proof): an `if <tool_contract>.GATEWAY/RUN.get() != / not in ...`
(or `if not <bool guard>(...)`, or a call statement of a raising guard) whose body ends in raise / return, placed in
the unit's top-level statements BEFORE the first statement that holds a primitive or factory call.
The scanner is itself tested against a corpus of known evasions (test_scanner_detects_known_evasions).
"""
from __future__ import annotations

import ast
import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCAN_ROOTS = ("app", "browser_worker", "sandbox_worker", "scripts")

_HTTPX = {"AsyncClient", "Client", "request", "get", "post", "put", "delete", "patch", "stream", "head", "options"}
PRIMS_EXACT = {
    "socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyname_ex", "socket.create_connection",
    "socket.socket", "socket.fromfd", "socket.socketpair", "socket.create_server",
    "subprocess.run", "subprocess.Popen", "subprocess.check_output", "subprocess.check_call", "subprocess.call",
    "subprocess.getoutput", "subprocess.getstatusoutput",
    "asyncio.create_subprocess_exec", "asyncio.create_subprocess_shell", "asyncio.open_connection",
    "asyncio.open_unix_connection", "asyncio.start_server", "asyncio.start_unix_server",
    "os.system", "os.popen", "os.fork", "os.forkpty",
    "playwright.async_api.async_playwright", "playwright.sync_api.sync_playwright",
    # review H3: httpx transports send by themselves (handle_request / handle_async_request)
    "httpx.HTTPTransport", "httpx.AsyncHTTPTransport",
} | {f"httpx.{a}" for a in _HTTPX}
PRIMS_PREFIX = ("imaplib.", "smtplib.", "poplib.", "ftplib.", "telnetlib.", "http.client.", "urllib.request.",
                "urllib3.", "requests.", "aiohttp.", "websockets.", "pty.", "paramiko.", "pycurl.", "os.exec",
                "os.spawn", "os.posix_spawn",
                # review H3: further network / process primitives
                "httpcore.", "anyio.connect_", "anyio.open_process", "anyio.run_process", "anyio.create_tcp",
                "anyio.create_udp", "anyio.create_unix", "xmlrpc.client.", "socketserver.", "webbrowser.",
                "multiprocessing.", "runpy.", "asyncio.subprocess.create_subprocess_")
CLIENT_CTORS = {"httpx.AsyncClient", "httpx.Client"}
HTTP_VERBS = {"get", "post", "put", "patch", "delete", "head", "options", "request", "stream", "send"}
METHOD_PRIMS = {"create_connection", "create_datagram_endpoint", "create_unix_connection", "subprocess_exec",
                "subprocess_shell", "sock_connect", "open_connection", "getaddrinfo", "goto"}
NET_MODULES = ("httpx", "imaplib", "smtplib", "poplib", "ftplib", "telnetlib", "http", "urllib", "urllib3",
               "requests", "aiohttp", "websockets", "socket", "subprocess", "pty", "paramiko", "pycurl", "os",
               "asyncio", "playwright", "httpcore", "anyio", "xmlrpc", "socketserver", "webbrowser",
               "multiprocessing", "runpy")
GATE_VARS = {"app.tool_contract.GATEWAY", "app.tool_contract.RUN"}


def prim_kind(dotted: str | None) -> str | None:
    if not dotted:
        return None
    if dotted in PRIMS_EXACT or dotted.startswith(PRIMS_PREFIX):
        return dotted
    return None


class Module:
    def __init__(self, rel: str, src: str):
        self.rel = rel
        self.tree = ast.parse(src)
        parts = rel[:-3].split("/")
        self.pkg = parts[:-1] if parts[-1] != "__init__" else parts[:-1]
        self.name = ".".join(parts if parts[-1] != "__init__" else parts[:-1])
        self.aliases: dict[str, str] = {}
        self.violations: list[tuple[str, str]] = []  # (unit key, what)
        self.units: dict[str, ast.AST] = {}
        self.unit_of: dict[int, str] = {}
        self.classes: dict[str, set] = {}
        self._imports()
        self._units()

    # imports anywhere in the module (function-level ones too: a local `import httpx` still resolves)
    def _imports(self):
        for n in ast.walk(self.tree):
            if isinstance(n, ast.Import):
                for a in n.names:
                    if a.asname:
                        self.aliases[a.asname] = a.name
                    else:
                        top = a.name.split(".")[0]
                        self.aliases.setdefault(top, top)
            elif isinstance(n, ast.ImportFrom):
                if n.level:
                    base = self.pkg[:len(self.pkg) - (n.level - 1)] if n.level > 1 else list(self.pkg)
                    mod = ".".join([*base, *([n.module] if n.module else [])])
                else:
                    mod = n.module or ""
                for a in n.names:
                    self.aliases[a.asname or a.name] = f"{mod}.{a.name}" if mod else a.name

    def _units(self):
        self.units["<module>"] = self.tree

        def walk(node, prefix, cls):
            for ch in ast.iter_child_nodes(node):
                if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    q = prefix + ch.name
                    self.units[q] = ch
                    if cls is not None:
                        self.classes.setdefault(cls, set()).add(ch.name)
                    walk(ch, q + ".", None)
                elif isinstance(ch, ast.ClassDef):
                    q = prefix + ch.name
                    self.units[q] = ch
                    self.classes.setdefault(q, set())
                    walk(ch, q + ".", q)
                else:
                    walk(ch, prefix, cls)  # defs inside if / try / with / for blocks are units too
        walk(self.tree, "", None)

    def key(self, q: str) -> str:
        return f"{self.rel}::{q}"

    def dotted(self, e) -> str | None:
        if isinstance(e, ast.Name):
            if e.id in self.aliases:
                return self.aliases[e.id]
            return f"{self.name}.{e.id}" if e.id in self.units else None
        if isinstance(e, ast.Attribute):
            base = self.dotted(e.value)
            return f"{base}.{e.attr}" if base else None
        return None


def own_nodes(unit):
    """Nodes of a unit, not of the functions / classes nested in it (lambdas are included)."""
    stack = list(ast.iter_child_nodes(unit))
    while stack:
        n = stack.pop()
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        yield n
        stack.extend(ast.iter_child_nodes(n))


def stmt_nodes(stmt):
    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return
    yield stmt
    yield from own_nodes(stmt)


class Index:
    def __init__(self, sources: dict[str, str] | None = None):
        if sources is None:
            sources = {}
            for root in SCAN_ROOTS:
                for p in sorted((ROOT / root).rglob("*.py")):
                    if "__pycache__" not in p.parts:
                        sources[p.relative_to(ROOT).as_posix()] = p.read_text(encoding="utf-8")
        self.mods = {rel: Module(rel, src) for rel, src in sources.items()}
        self.by_name = {m.name: m for m in self.mods.values()}
        self.prims: dict[str, set] = {}
        self.violations: dict[str, set] = {}
        self._scan()
        self.factories = {k for k, u in self._unit_items() if self._returns_prim(k, u)}
        self._untyped_client_params()
        self.sites = self._sites()

    def _unit_items(self):
        for m in self.mods.values():
            for q, u in m.units.items():
                yield m.key(q), u

    def unit(self, key):
        rel, q = key.split("::", 1)
        return self.mods[rel], self.mods[rel].units[q]

    def resolve_unit(self, m: Module, func, cls: str | None = None) -> str | None:
        """The unit key a call target names: a module function, a class, a method on self, or mod.attr."""
        if isinstance(func, ast.Name):
            if func.id in m.units:
                return m.key(func.id)
            d = m.aliases.get(func.id)
        elif isinstance(func, ast.Attribute):
            if isinstance(func.value, ast.Name) and func.value.id in ("self", "cls") and cls \
                    and func.attr in m.classes.get(cls, set()):
                return m.key(f"{cls}.{func.attr}")
            d = m.dotted(func)
        else:
            return None
        if not d:
            return None
        modname, _, attr = d.rpartition(".")
        tm = self.by_name.get(modname)
        if tm and attr in tm.units:
            return tm.key(attr)
        return None

    def call_kind(self, m: Module, call: ast.Call) -> str | None:
        k = prim_kind(m.dotted(call.func))
        if k:
            return k
        if isinstance(call.func, ast.Attribute) and call.func.attr in METHOD_PRIMS:
            d = m.dotted(call.func)
            if d is None or d.split(".")[0] in NET_MODULES or not d.startswith(m.name.split(".")[0]):
                return f"*.{call.func.attr}"
        return None

    def _scan(self):
        for m in self.mods.values():
            for q, u in m.units.items():
                key = m.key(q)
                nodes = own_nodes(u) if q != "<module>" else _module_level(m.tree)
                cparams = client_params(m, u)
                nodes = list(nodes)
                funcs = {id(n.func) for n in nodes if isinstance(n, ast.Call)}
                for n in nodes:
                    # a primitive taken by reference (f = X or imaplib.IMAP4_SSL; f(...)) is a site too
                    if isinstance(n, (ast.Attribute, ast.Name)) and id(n) not in funcs and \
                            isinstance(getattr(n, "ctx", None), ast.Load):
                        k = prim_kind(m.dotted(n))
                        if k:
                            self.prims.setdefault(key, set()).add(k)
                    if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in HTTP_VERBS \
                            and isinstance(n.func.value, ast.Name) and n.func.value.id in cparams:
                        self.prims.setdefault(key, set()).add(f"{cparams[n.func.value.id]}.{n.func.attr}(param)")
                    if isinstance(n, ast.Call):
                        k = self.call_kind(m, n)
                        if k:
                            self.prims.setdefault(key, set()).add(k)
                        v = _violation(m, n)
                        if v:
                            self.violations.setdefault(key, set()).add(v)
                    v = node_violation(m, n)
                    if v:
                        self.violations.setdefault(key, set()).add(v)
                    if isinstance(n, (ast.Import, ast.ImportFrom)):
                        names = [a.name for a in n.names] + ([n.module] if isinstance(n, ast.ImportFrom) and
                                                             n.module else [])
                        if any((x or "").split(".")[0] in ("ctypes", "cffi", "importlib") and
                               not (x or "").startswith("importlib.util") for x in names):
                            self.violations.setdefault(key, set()).add("import:" + ",".join(x for x in names if x))

    def client_names(self, m: Module, u) -> set[str]:
        """Names bound in a unit to an HTTP client: annotated client parameters, `with <client ctor|factory>() as c`,
        `c = <client ctor|factory>()`."""
        out = set(client_params(m, u))
        q_nodes = own_nodes(u) if isinstance(u, (ast.FunctionDef, ast.AsyncFunctionDef)) else _module_level(u)
        for n in q_nodes:
            if isinstance(n, (ast.With, ast.AsyncWith)):
                for it in n.items:
                    if isinstance(it.optional_vars, ast.Name) and self._is_client_expr(m, it.context_expr):
                        out.add(it.optional_vars.id)
            if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name) and \
                    self._is_client_expr(m, n.value):
                out.add(n.targets[0].id)
        return out

    def _is_client_expr(self, m: Module, e) -> bool:
        return isinstance(e, ast.Call) and (self.call_kind(m, e) in CLIENT_CTORS or
                                            self.resolve_unit(m, e.func) in self.factories)

    def _untyped_client_params(self):
        """review #579 H3 (open item): a client passed to a parameter WITHOUT an annotation.
        (a) any send-verb call other than .get on an unannotated parameter is a site (`param.<verb>`): in AGOS no
            non-client object is called that way (measured 2026-12-18: zero such calls), so this has no false
            positives today and a new one must be pinned or gated;
        (b) `.get(...)` (also used by dicts) on an unannotated parameter is a site when any caller passes a client
            object to that parameter (inter-procedural, positional and keyword)."""
        params_of: dict[str, list[str]] = {}
        for key, u in self._unit_items():
            if isinstance(u, (ast.FunctionDef, ast.AsyncFunctionDef)):
                params_of[key] = [a.arg for a in [*u.args.posonlyargs, *u.args.args, *u.args.kwonlyargs]]
        fed: dict[str, set[str]] = {}
        for key, u in self._unit_items():
            m, _ = self.unit(key)
            clients = self.client_names(m, u)
            if not clients:
                continue
            for t, n in self.calls_in(key):
                names = params_of.get(t)
                if not names:
                    continue
                offset = 1 if names and names[0] in ("self", "cls") and isinstance(n.func, ast.Attribute) else 0
                for i, a in enumerate(n.args):
                    if isinstance(a, ast.Name) and a.id in clients and i + offset < len(names):
                        fed.setdefault(t, set()).add(names[i + offset])
                for kw in n.keywords:
                    if isinstance(kw.value, ast.Name) and kw.value.id in clients and kw.arg in names:
                        fed.setdefault(t, set()).add(kw.arg)
        send = HTTP_VERBS - {"get"}
        for key, u in self._unit_items():
            if not isinstance(u, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            m, _ = self.unit(key)
            untyped = {a.arg for a in [*u.args.posonlyargs, *u.args.args, *u.args.kwonlyargs]
                       if a.annotation is None and a.arg not in ("self", "cls")}
            for n in own_nodes(u):
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and \
                        isinstance(n.func.value, ast.Name) and n.func.value.id in untyped:
                    verb, p = n.func.attr, n.func.value.id
                    if verb in send or (verb == "get" and p in fed.get(key, set())):
                        self.prims.setdefault(key, set()).add(f"param.{verb}")

    def _returns_prim(self, key, u) -> bool:
        """A client factory: returns a newly built client (httpx.AsyncClient / Client / ...)."""
        if not isinstance(u, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return False
        m, _ = self.unit(key)
        for n in own_nodes(u):
            if isinstance(n, ast.Return) and isinstance(n.value, ast.Call) and \
                    self.call_kind(m, n.value) in CLIENT_CTORS:
                return True
        return False

    def calls_in(self, key, nodes=None):
        """(callee unit key, call node) for every resolvable call in a unit."""
        m, u = self.unit(key)
        q = key.split("::", 1)[1]
        cls = q.rsplit(".", 1)[0] if "." in q and q.rsplit(".", 1)[0] in m.classes else None
        for n in (nodes if nodes is not None else (own_nodes(u) if q != "<module>" else _module_level(m.tree))):
            if isinstance(n, ast.Call):
                t = self.resolve_unit(m, n.func, cls)
                if t:
                    yield t, n

    def _sites(self):
        out: dict[str, set] = {}
        for key, ks in self.prims.items():
            out[key] = set(ks) | ({"factory"} if key in self.factories else set())
        for key, _ in self._unit_items():
            for t, _n in self.calls_in(key):
                if t in self.factories and t != key:
                    out.setdefault(key, set()).add("factory:" + t)
        return out

    def callers(self, target: str) -> set[str]:
        return {k for k, _ in self._unit_items() for t, _n in self.calls_in(k) if t == target and k != target}

    # guard proof

    def is_gate_compare(self, m: Module, t, pinned_guard: bool = False) -> bool:
        if isinstance(t, ast.BoolOp) and isinstance(t.op, ast.Or):
            return any(self.is_gate_compare(m, v, pinned_guard) for v in t.values)
        if not (isinstance(t, ast.Compare) and len(t.ops) == 1 and isinstance(t.ops[0], (ast.NotEq, ast.NotIn))
                and isinstance(t.left, ast.Call) and not t.left.args and not t.left.keywords
                and isinstance(t.left.func, ast.Attribute) and t.left.func.attr == "get"
                and m.dotted(t.left.func.value) in GATE_VARS):
            return False
        # review H1: the right side must be a fixed tool name (or a fixed collection of them), never None / "",
        # a call (e.g. the gate itself: `!= GATEWAY.get()`), a parameter or anything else the caller controls.
        rhs = t.comparators[0]
        if pinned_guard and isinstance(rhs, ast.Name):
            # a pinned guard function (GUARDS, code-owner reviewed) compares with its own variable, e.g.
            # require_gateway's `tool = GATEWAY_TOOLS.get(kind)`; its call sites pass constants (guard_stmt)
            return True
        if isinstance(t.ops[0], ast.NotEq):
            return self.tool_name(m, rhs)
        return self.tool_names(m, rhs)

    def _const_value(self, m: Module, e, depth=0):
        """The module-level constant a Name / dotted attribute is bound to (one plain assignment), else None."""
        if depth > 4:
            return None
        if isinstance(e, (ast.Constant, ast.Tuple, ast.List, ast.Set)):
            return e
        d = m.dotted(e) if isinstance(e, (ast.Name, ast.Attribute)) else None
        if isinstance(e, ast.Name) and not d:
            d = f"{m.name}.{e.id}"
        if not d:
            return None
        modname, _, attr = d.rpartition(".")
        tm = self.by_name.get(modname)
        if tm is None:
            return None
        found = []
        for s in tm.tree.body:
            if isinstance(s, ast.Assign):
                for tg in s.targets:
                    if isinstance(tg, ast.Name) and tg.id == attr:
                        found.append(s.value)
                    elif isinstance(tg, ast.Tuple) and isinstance(s.value, ast.Tuple) and \
                            len(tg.elts) == len(s.value.elts):
                        found += [v for n, v in zip(tg.elts, s.value.elts) if isinstance(n, ast.Name) and n.id == attr]
            elif isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Name) and s.target.id == attr and s.value:
                found.append(s.value)
        # rebinding anywhere in the module (global stmt, augmented assignment) disqualifies the constant
        rebound = any(isinstance(n, ast.Global) and attr in n.names for n in ast.walk(tm.tree)) or \
            any(isinstance(n, ast.AugAssign) and isinstance(n.target, ast.Name) and n.target.id == attr
                for n in ast.walk(tm.tree))
        if len(found) != 1 or rebound:
            return None
        v = found[0]
        return v if isinstance(v, (ast.Constant, ast.Tuple, ast.List, ast.Set)) else \
            self._const_value(tm, v, depth + 1)

    def tool_name(self, m: Module, e) -> bool:
        v = self._const_value(m, e)
        return isinstance(v, ast.Constant) and isinstance(v.value, str) and v.value.strip() != ""

    def tool_names(self, m: Module, e) -> bool:
        v = self._const_value(m, e)
        if not isinstance(v, (ast.Tuple, ast.List, ast.Set)) or not v.elts:
            return False
        mm = m if v is e else None
        # elements are resolved in the module that holds the collection
        owner = mm or self._owner_of(m, e)
        return owner is not None and all(self.tool_name(owner, x) for x in v.elts)

    def _owner_of(self, m: Module, e):
        d = m.dotted(e) if isinstance(e, (ast.Name, ast.Attribute)) else None
        if isinstance(e, ast.Name) and not d:
            return m
        return self.by_name.get(d.rpartition(".")[0]) if d else None

    def reaching(self) -> set[str]:
        """Units that hold a site or (transitively) call a unit that does."""
        if getattr(self, "_reaching", None) is None:
            out = set(self.sites)
            edges = {k: {t for t, _n in self.calls_in(k)} for k, _ in self._unit_items()}
            changed = True
            while changed:
                changed = False
                for k, ts in edges.items():
                    if k not in out and ts & out:
                        out.add(k)
                        changed = True
            self._reaching = out
        return self._reaching

    def _call_is_inert(self, m: Module, n: ast.Call, cls) -> bool:
        """A call allowed inside a guard body: not a primitive, not a factory, not a unit that reaches a site, not a
        verb / primitive method on an object the scan cannot resolve, not reflective."""
        if self.call_kind(m, n) or _violation(m, n):
            return False
        t = self.resolve_unit(m, n.func, cls)
        if t is not None:
            return t not in self.factories and t not in self.reaching()
        if isinstance(n.func, ast.Attribute) and n.func.attr in HTTP_VERBS | METHOD_PRIMS | {"connect", "send",
                                                                                           "sendall", "urlopen"}:
            return False
        d = m.dotted(n.func) if isinstance(n.func, (ast.Name, ast.Attribute)) else None
        if d and d.split(".")[0] in _SEND_MODULES_TOP:
            return False
        return isinstance(n.func, (ast.Name, ast.Attribute))

    def _exit_is_clean(self, m: Module, s, cls=None) -> bool:
        """review H1: the guard body exits (raise / return) and nothing in it can reach the network: no primitive,
        factory, unit that reaches a site, verb on an unresolvable object, await, lambda or nested def; the exit
        is never `return True`."""
        last = s.body[-1]
        if isinstance(last, ast.Return) and isinstance(last.value, ast.Constant) and last.value.value is True:
            return False
        for st in s.body:
            for n in [st, *ast.walk(st)]:
                if isinstance(n, (ast.Await, ast.Lambda, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef,
                                  ast.AsyncWith, ast.AsyncFor)):
                    return False
                if isinstance(n, ast.Call) and not self._call_is_inert(m, n, cls):
                    return False
                if isinstance(n, (ast.Attribute, ast.Name)) and prim_kind(m.dotted(n)):
                    return False
                if node_violation(m, n):
                    return False
        return isinstance(last, (ast.Raise, ast.Return))

    def guard_stmt(self, m: Module, s, guards: dict) -> bool:
        if isinstance(s, ast.If) and s.body and isinstance(s.body[-1], (ast.Raise, ast.Return)) and \
                self._exit_is_clean(m, s):
            t = s.test
            if self.is_gate_compare(m, t):
                return True
            if isinstance(t, ast.UnaryOp) and isinstance(t.op, ast.Not) and isinstance(t.operand, ast.Call):
                return guards.get(self.resolve_unit(m, t.operand.func)) == "bool"
        if isinstance(s, ast.Expr) and isinstance(s.value, ast.Call):
            # review H1: a raising guard call proves admission for a fixed tool / kind only (a literal or a module
            # constant), never for a value the caller passes in
            c = s.value
            return guards.get(self.resolve_unit(m, c.func)) == "raise" and not c.keywords and \
                len(c.args) == 1 and self.tool_name(m, c.args[0])
        return False

    def guard_proof(self, key: str, guards: dict) -> bool:
        """A guard statement at the unit's top level, before the first statement holding a primitive / factory call."""
        m, u = self.unit(key)
        if not isinstance(u, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return False
        for s in u.body:
            if self.guard_stmt(m, s, guards):
                return True
            if any((isinstance(n, ast.Call) and (self.call_kind(m, n) or self.resolve_unit(m, n.func) in
                                                 self.factories))
                   or (isinstance(n, (ast.Attribute, ast.Name)) and prim_kind(m.dotted(n)))
                   for n in stmt_nodes(s)):
                return False
        return False

    def raising_guard_ok(self, key: str) -> bool:
        """A raising guard: a gate comparison whose body raises, and no return before it."""
        m, u = self.unit(key)
        for s in u.body:
            if isinstance(s, ast.If) and self.is_gate_compare(m, s.test, pinned_guard=True) and \
                    isinstance(s.body[-1], ast.Raise) and self._exit_is_clean(m, s):
                return not any(isinstance(n, ast.Return) and n.lineno < s.lineno for n in ast.walk(u))
        return False

    def bool_guard_ok(self, key: str) -> bool:
        """A boolean guard: reads the gate, every return is a comparison / conjunction, never a truthy constant."""
        m, u = self.unit(key)
        reads = any(isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "get"
                    and m.dotted(n.func.value) in GATE_VARS for n in ast.walk(u))
        rets = [n for n in ast.walk(u) if isinstance(n, ast.Return)]
        return reads and bool(rets) and all(isinstance(r.value, (ast.Compare, ast.BoolOp)) for r in rets)

    def dests(self, key: str) -> set[str]:
        """The destination expressions of a unit's HTTP calls: URL argument of httpx.<verb>(...) and of <client>.<verb>
        on a client bound in the unit from a primitive / factory, plus any base_url= keyword."""
        m, u = self.unit(key)
        q = key.split("::", 1)[1]
        nodes = list(own_nodes(u) if q != "<module>" else _module_level(m.tree))
        clients = set(client_params(m, u))
        for n in nodes:
            items = n.items if isinstance(n, (ast.With, ast.AsyncWith)) else []
            for it in items:
                if isinstance(it.context_expr, ast.Call) and isinstance(it.optional_vars, ast.Name) and (
                        self.call_kind(m, it.context_expr) or self.resolve_unit(m, it.context_expr.func)
                        in self.factories):
                    clients.add(it.optional_vars.id)
        out = set()
        for n in nodes:
            if not isinstance(n, ast.Call):
                continue
            for kw in n.keywords:
                if kw.arg == "base_url":
                    out.add("base_url=" + ast.unparse(kw.value))
            f = n.func
            verb = f.attr if isinstance(f, ast.Attribute) else None
            direct = (m.dotted(f) or "").startswith("httpx.")
            on_client = isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id in clients
            if verb in ("get", "post", "put", "patch", "delete", "head", "options") and (direct or on_client) and n.args:
                out.add(ast.unparse(n.args[0]))
            elif verb in ("request", "stream") and (direct or on_client) and len(n.args) > 1:
                out.add(ast.unparse(n.args[1]))
        return out


def client_params(m: Module, u) -> dict[str, str]:
    """Parameters annotated as an HTTP client (a client passed in is a site where it is used)."""
    out = {}
    if isinstance(u, (ast.FunctionDef, ast.AsyncFunctionDef)):
        for a in [*u.args.posonlyargs, *u.args.args, *u.args.kwonlyargs]:
            if a.annotation is not None:
                for x in ast.walk(a.annotation):
                    d = m.dotted(x) if isinstance(x, (ast.Name, ast.Attribute)) else None
                    if d in CLIENT_CTORS:
                        out[a.arg] = d
            if isinstance(a.annotation, ast.Constant) and isinstance(a.annotation.value, str) and \
                    a.annotation.value.split("|")[0].strip() in ("httpx.AsyncClient", "httpx.Client"):
                out[a.arg] = a.annotation.value.split("|")[0].strip()
    return out


def _module_level(tree):
    for s in tree.body:
        if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        yield from stmt_nodes(s)


def _violation(m: Module, call: ast.Call) -> str | None:
    f = call.func
    if isinstance(f, ast.Name) and f.id in ("__import__", "eval", "exec", "compile") and f.id not in m.aliases:
        return f.id
    d = m.dotted(f) or ""
    if d.startswith("importlib.") and not d.startswith("importlib.util.find_spec"):
        return d
    if isinstance(f, ast.Name) and f.id in ("getattr", "setattr", "vars") and call.args:
        target = m.dotted(call.args[0]) or ""
        if target.split(".")[0] in NET_MODULES:
            return f"{f.id}({target})"
    return None


def _net_alias(m: Module, name: str) -> bool:
    return m.aliases.get(name, "").split(".")[0] in NET_MODULES


# modules whose mere import makes a dynamic globals()/vars() lookup suspicious (pure helpers such as urllib.parse,
# os.path or asyncio's event loop API are excluded; a literal key naming any network alias is always refused)
_SEND_MODULES_TOP = {"httpx", "httpcore", "socket", "subprocess", "requests", "aiohttp", "urllib3", "imaplib", "smtplib",
                     "poplib", "ftplib", "telnetlib", "websockets", "paramiko", "pycurl", "anyio", "xmlrpc",
                     "socketserver", "webbrowser", "multiprocessing", "runpy", "pty", "playwright"}
_SEND_MODULES = ("httpx", "httpcore", "socket", "subprocess", "requests", "aiohttp", "urllib3", "urllib.request",
                 "http.client", "imaplib", "smtplib", "poplib", "ftplib", "telnetlib", "websockets", "paramiko",
                 "pycurl", "anyio", "xmlrpc", "socketserver", "webbrowser", "multiprocessing", "runpy", "pty",
                 "playwright")


def _imports_sender(m: Module) -> bool:
    return any(v == x or v.startswith(x + ".") for v in m.aliases.values() for x in _SEND_MODULES)


def node_violation(m: Module, n) -> str | None:
    """review H3: reflective access that hides a network module from the scan."""
    # httpx.__dict__[...] / socket.__dict__ ...
    if isinstance(n, ast.Attribute) and n.attr == "__dict__":
        d = m.dotted(n.value) or ""
        if d.split(".")[0] in NET_MODULES:
            return f"__dict__({d})"
    if isinstance(n, ast.Subscript) and isinstance(getattr(n, "ctx", None), ast.Load):
        base = m.dotted(n.value) if isinstance(n.value, (ast.Name, ast.Attribute)) else None
        key = n.slice.value if isinstance(n.slice, ast.Constant) else None
        # sys.modules["httpx"], sys.modules[name]
        if base == "sys.modules":
            if not isinstance(key, str) or key.split(".")[0] in NET_MODULES:
                return f"sys.modules[{ast.unparse(n.slice)}]"
        # globals()["httpx"] / vars()[name] in a module that imports a network module
        if isinstance(n.value, ast.Call) and isinstance(n.value.func, ast.Name) and \
                n.value.func.id in ("globals", "vars", "locals") and not n.value.args:
            if (isinstance(key, str) and _net_alias(m, key)) or (
                    not isinstance(key, str) and _imports_sender(m)):
                return f"{n.value.func.id}()[{ast.unparse(n.slice)}]"
    if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "get" and \
            (m.dotted(n.func.value) or "") == "sys.modules":
        key = n.args[0].value if n.args and isinstance(n.args[0], ast.Constant) else None
        if not isinstance(key, str) or key.split(".")[0] in NET_MODULES:
            return f"sys.modules.get({ast.unparse(n.args[0]) if n.args else ''})"
    # another module's pinned client: only app/llm.py may touch LLM._client
    if isinstance(n, ast.Attribute) and n.attr == "_client" and m.rel != "app/llm.py":
        if not (isinstance(n.value, ast.Name) and n.value.id in ("self", "cls")):
            return f"_client({ast.unparse(n.value)})"
    return None
