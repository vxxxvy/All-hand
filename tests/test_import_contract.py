"""Import contract of the orchestrator repository (directive of all-us, 2026-12-31, phase 0).

vxxxvy/All-hand keeps only the orchestrator and the algorithms it calls directly (directive, section 5.2). A module of
that set may import only modules of that set; everything else (channels, vault, key authority, the egress proxy, tools, the
service entry points) is injected at start-up through the interfaces of ``app/ports.py`` by All-hand-apps.

The check is static (AST): every ``import app.x``, ``from app.x import`` and relative import, at module level or
inside a function, of every file of the set. A lazy import inside a function is still a dependency, so it counts.
A string constant naming a module outside the set (``"app.telegram"``, ``"app.admin.x"``) counts too: it is what
``importlib.import_module`` and ``sys.modules`` lookups are fed with (``tool_contract.policy_check``, review of #647 by
all-us, round 2, item 5.1), so a dynamic import cannot hide a dependency.
"""

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app"

# Section 5.2 / All-hand of the directive. A name is a module of app/ (app/<name>.py) or a package (app/<name>/).
CORE = frozenset({
    # the orchestrator loop
    "__init__", "orchestrator", "router", "agents", "verification_chain", "gates", "quality", "final_review",
    "report", "intake", "assumptions", "finmodel", "resumer", "offline",
    # safety
    "crisis_hint", "textnorm", "sensitive", "data",
    # research
    "research",
    # memory and proof
    "memory", "memory_hybrid", "receipts", "effects", "anchor", "store",
    # the model
    "llm", "providers",
    # the tool boundary (the gate stays with the orchestrator: lesson of H-3)
    "tool_registry", "tool_contract", "tool_select", "approvals",
    # outputs
    "export", "formats",
    # injected interfaces (phase 0)
    "ports",
    # the fixed destinations of the orchestrator's own outbound requests (its stores, anchor, effects). Kept with the
    # orchestrator, not injected, so the outbound inventory (tests/outbound_scan.py) still sees every call site;
    # decision of all-us on #647, 2026-12-31. app/egress_proxy.py stays out (All-hand-apps).
    "egress",
})


def _top(path: Path) -> str:
    rel = path.relative_to(APP)
    return rel.parts[0] if len(rel.parts) > 1 else rel.stem


def _targets(path: Path, node: ast.AST) -> list[str]:
    """Top-level names under app/ that ``node`` imports from ``path``."""
    depth = len(path.relative_to(APP).parts) - 1  # 0 for app/x.py, 1 for app/pkg/x.py
    if isinstance(node, ast.Import):
        return [a.name.split(".")[1] for a in node.names if a.name.startswith("app.") and a.name.count(".") >= 1]
    if not isinstance(node, ast.ImportFrom):
        return []
    if node.level == 0:
        if not node.module or not (node.module == "app" or node.module.startswith("app.")):
            return []
        rest = node.module.split(".")[1:]
        return [rest[0]] if rest else [a.name for a in node.names]
    if node.level - 1 < depth:  # relative import inside the same package
        return []
    if node.level - 1 > depth:
        raise AssertionError(f"{path}:{node.lineno}: relative import above app/")
    return [node.module.split(".")[0]] if node.module else [a.name for a in node.names]


_DYNAMIC = re.compile(r"^app\.([A-Za-z_][A-Za-z0-9_]*)(\.|$)")


def _dynamic(node: ast.AST) -> list[str]:
    """Top-level names under app/ that a string constant names (a dynamic import)."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        m = _DYNAMIC.match(node.value)
        if m:
            return [m.group(1)]
    return []


def _exists(name: str) -> bool:
    return (APP / f"{name}.py").exists() or (APP / name).is_dir()


def core_files() -> list[Path]:
    out = []
    for p in sorted(APP.rglob("*.py")):
        if _top(p) in CORE:
            out.append(p)
    return out


def violations() -> list[str]:
    bad = []
    for p in core_files():
        tree = ast.parse(p.read_text(encoding="utf-8"), filename=str(p))
        for node in ast.walk(tree):
            for name in _targets(p, node):
                if name not in CORE and _exists(name):
                    bad.append(f"{p.relative_to(ROOT)}:{node.lineno} imports app.{name}")
            for name in _dynamic(node):
                if name not in CORE and _exists(name):
                    bad.append(f"{p.relative_to(ROOT)}:{node.lineno} names app.{name} (dynamic)")
    return bad


def test_core_set_exists():
    missing = sorted(n for n in CORE - {"ports"} if not _exists(n))
    assert not missing, f"modules of section 5.2 not found under app/: {missing}"


def test_core_imports_only_core():
    bad = violations()
    assert not bad, f"{len(bad)} import(s) leave the orchestrator set:\n" + "\n".join(bad)


def test_checker_sees_lazy_and_relative_imports(tmp_path):
    """The checker itself: a lazy relative import inside a function is found."""
    src = "def f():\n    from . import telegram  # noqa\n"
    tree = ast.parse(src)
    fake = APP / "orchestrator.py"
    found = [t for n in ast.walk(tree) for t in _targets(fake, n)]
    assert found == ["telegram"]


def test_checker_sees_dynamic_imports():
    """The checker itself: a module named in a string (importlib / sys.modules) is found, a CORE one is not."""
    src = ("import importlib\n"
           "def f():\n"
           "    importlib.import_module('app.telegram')\n"
           "    return ('app.admin.users', 'app.router', 'apps.telegram', 'see app.telegram')\n")
    found = [t for n in ast.walk(ast.parse(src)) for t in _dynamic(n)]
    assert found == ["telegram", "admin", "router"]
    assert [t for t in found if t not in CORE and _exists(t)] == ["telegram", "admin"]


def test_egress_imports_only_core_the_standard_library_and_httpx():
    """Condition of all-us for keeping app/egress.py in the set: it imports nothing but modules of the set, the
    standard library and httpx, at module level or inside a function; app/egress_proxy.py stays outside the set."""
    import sys
    assert "egress" in CORE and "egress_proxy" not in CORE
    path = APP / "egress.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    bad = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                bad += [f"app.{t}" for t in _targets(path, node) if t not in CORE]
                continue
            names = [node.module or ""]
        else:
            continue
        for n in names:
            top = n.split(".")[0]
            if top == "app":
                bad += [n] if n.count(".") and n.split(".")[1] not in CORE else []
            elif top not in sys.stdlib_module_names and top not in ("__future__", "httpx"):
                bad.append(n)
    assert bad == [], bad
