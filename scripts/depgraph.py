"""The module dependency graph of app/ (static imports + importlib strings). Usage: python scripts/depgraph.py .
Prints every module with its fan-in and imports, the modules unreachable from app.main, and writes /tmp/deps.json.
Used for docs/AUDIT_REPORT.md section 2."""
import ast, os, sys, json, collections
root = sys.argv[1] if len(sys.argv) > 1 else "."
mods = {}
for d, _, fs in os.walk(os.path.join(root, "app")):
    for f in fs:
        if f.endswith(".py"):
            p = os.path.join(d, f); rel = os.path.relpath(p, root)[:-3].replace("/", ".")
            if rel.endswith(".__init__"): rel = rel[:-9]
            mods[rel] = p
def resolve(cur, node):
    out = set()
    pkg = cur if mods[cur].endswith("__init__.py") else cur.rsplit(".", 1)[0]
    if isinstance(node, ast.ImportFrom):
        base = pkg
        for _ in range(node.level - 1): base = base.rsplit(".", 1)[0]
        mod = (base + "." + node.module if node.module else base) if node.level else node.module
        if mod in mods: out.add(mod)
        for a in node.names:
            if f"{mod}.{a.name}" in mods: out.add(f"{mod}.{a.name}")
    else:
        for a in node.names:
            if a.name in mods: out.add(a.name)
    return out
G = {}
for m, p in mods.items():
    t = ast.parse(open(p).read())
    deps = set()
    for n in ast.walk(t):
        if isinstance(n, (ast.Import, ast.ImportFrom)):
            deps |= resolve(m, n)
        # importlib.import_module("app.x") strings
        if isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value in mods and n.value != m:
            deps.add(n.value)
    deps.discard(m); G[m] = sorted(deps)
seen, st = set(), ["app.main"]
while st:
    x = st.pop()
    if x in seen: continue
    seen.add(x); st += G.get(x, [])
rev = collections.defaultdict(list)
for a, ds in G.items():
    for d in ds: rev[d].append(a)
json.dump({"graph": G, "reachable": sorted(seen), "unreachable": sorted(set(mods) - seen)}, open("/tmp/deps.json", "w"), indent=1)
print("modules", len(mods), "reachable from app.main", len(seen))
print("UNREACHABLE:", sorted(set(mods) - seen))
for m in sorted(G): print(f"{m:32} <- {len(rev[m]):2}  -> {', '.join(x.replace('app.','') for x in G[m])}")
