#!/usr/bin/env python3
"""The permanent tool manifest (app/tool_manifest.json): check it, regenerate its builtin entries, or print the entry
of an MCP / generated tool for a reviewed pull request (review 573-H1).

  python scripts/tool_manifest.py --check            exit 1 when a builtin differs from its entry (CI: tests do this)
  python scripts/tool_manifest.py --write-builtins   rewrite the builtin entries from the code, bump the version
  python scripts/tool_manifest.py --unlisted         the tools this instance refuses, as entries to add in a PR
  python scripts/tool_manifest.py --inventory        run ON the deployed instance before deploying the manifest:
                                                     its MCP servers (no secrets), every MCP / generated tool with
                                                     its current spec_sha and whether it is listed, and every
                                                     pending tool.call approval and whether it can still run

The manifest is changed only by a pull request: this script never adds an MCP or generated tool by itself.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def _load(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def builtin_entries() -> dict:
    from app import tool_registry as reg  # noqa: PLC0415
    return {n: reg.manifest_entry(s) for n, s in sorted(reg.builtins().items())}


def drift(doc: dict) -> list[str]:
    tools = doc.get("tools") or {}
    want = builtin_entries()
    out = [f"missing or changed: {n}" for n, e in want.items() if tools.get(n) != e]
    out += [f"stale builtin entry: {n}" for n, e in tools.items() if e.get("source") == "builtin" and n not in want]
    return out


def _public_url(url: str) -> tuple[str, str]:
    """(printable url, error). Only scheme, host and port are printed: a path segment can carry a token as well as
    a query string (review 573 finding 1, e.g. /mcp/<secret>/sse), so the path is reduced to its segment count. A
    malformed port is reported, never raised (finding 3)."""
    from urllib.parse import urlparse  # noqa: PLC0415
    p = urlparse(url)
    err, port = "", ""
    try:
        port = f":{p.port}" if p.port else ""
    except ValueError:
        err, port = "bad_port", ":<invalid>"
    segs = [x for x in p.path.split("/") if x]
    path = f"/<{len(segs)} path segment{'s' if len(segs) != 1 else ''} redacted>" if segs else ""
    return f"{p.scheme}://{p.hostname or ''}{port}{path}" + ("?<redacted>" if p.query else ""), err


def _public_server(s: dict) -> dict:
    """A server as it may be pasted into a PR (review of 573): no URL path or query string (either can carry a
    token), no user info, no stdio arguments or environment values (they can too). The `endpoint` digest is what the
    spec pins, so the reviewer can still match it."""
    from app import mcp_client  # noqa: PLC0415
    out = {k: s.get(k) for k in ("name", "transport", "enabled", "roles", "headers")}
    try:
        out["endpoint"] = mcp_client.server_identity(s)
    except Exception as e:  # noqa: BLE001  one bad server must not hide the others
        out["endpoint"], out["error"] = "", f"identity_failed:{type(e).__name__}"
    if s.get("transport") == "http":
        out["url"], err = _public_url(str(s.get("url") or ""))
        if err:
            out["error"] = err
    else:
        cmd = list(s.get("command") or [])
        out["command"] = cmd[:1] + ([f"<{len(cmd) - 1} arguments redacted>"] if len(cmd) > 1 else [])
        out["env"] = sorted((s.get("env") or {}).keys())  # names only
    return out


def _store_status() -> tuple[dict, dict, list]:
    """Where this inventory read from and whether each store was actually read (review 573 finding 2). An empty
    `tools` list means "no tools" only when every status here is ok/absent and `complete` is true."""
    from app import mcp_client, toolsmith, tool_registry as reg  # noqa: PLC0415
    d = reg._dir()  # noqa: SLF001
    st = {"env_set": {k: bool(os.environ.get(k)) for k in ("AGOS_TOOLS_DIR", "AGOS_VAULT_PATH")},
          "tools_dir": d, "tools_dir_exists": os.path.isdir(d)}
    if not any(st["env_set"].values()):  # 573 LOW: never read a default directory as if it were the deployment's
        st["env_problem"] = "store_env_unset"
    # ONE read per store; the status, the server list and the tool lists below all come from that read (573 F2)
    p = mcp_client.servers_path()
    m, servers = {"path": p, "status": "ok"}, {}
    try:
        with open(p, encoding="utf-8") as f:
            doc = json.load(f)
        if not isinstance(doc, dict) or not isinstance(doc.get("servers", {}), dict):
            m.update(status="error", error="malformed")
        else:
            servers = doc.get("servers") or {}
    except FileNotFoundError:
        m["status"] = "absent"
    except (OSError, ValueError) as e:
        m.update(status="error", error=type(e).__name__)
    st["mcp_servers"] = m
    try:
        ops = toolsmith.promoted()
        st["toolsmith"] = {"status": "ok"}
    except Exception as e:  # noqa: BLE001
        ops, st["toolsmith"] = [], {"status": "error", "error": type(e).__name__}
    return st, servers, ops


def inventory(allow_default_store: bool = False) -> dict:
    """What the manifest would refuse on THIS instance (review 573-B1). Read-only; prints no secret (header values
    stay in the vault; server_listing gives header names only). `complete` is false, and main() exits 2, when a
    store could not be read, so a failed read is never mistaken for an empty installation."""
    from app import approvals, mcp_client, toolsmith, tool_registry as reg  # noqa: PLC0415
    stores, servers_doc, ops = _store_status()
    tools = []
    for k, build, src in (("mcp_servers", mcp_client.specs_from, servers_doc), ("toolsmith", toolsmith.specs_from, ops)):
        try:
            tools += build(src)
        except Exception as e:  # noqa: BLE001  a malformed record makes the read incomplete, never an empty list
            stores[k] = {**stores[k], "status": "error", "error": f"specs:{type(e).__name__}"}
    pend = []
    try:
        rows = approvals.listing("pending")
        stores["approvals"] = {"status": "ok"}
    except Exception as e:  # noqa: BLE001
        rows, stores["approvals"] = [], {"status": "error", "error": type(e).__name__}
    for r in rows:
        if r.get("kind") != "tool.call":
            continue
        p = r.get("payload") or {}
        spec = next((t for t in tools if t.name == p.get("tool")), None) or reg.builtins().get(p.get("tool", ""))
        now = reg.spec_sha(spec) if spec else ""
        pend.append({"id": r.get("id"), "tool": p.get("tool"), "has_spec_sha": bool(p.get("spec_sha")),
                     "spec_matches": bool(now) and p.get("spec_sha") == now,
                     "tool_listed": bool(spec) and reg.listed(spec) is None})
    servers = []
    for s in servers_doc.values():  # same read as the tool list (573 F2)
        try:
            servers.append(_public_server(mcp_client._public(s)))  # noqa: SLF001
        except Exception as e:  # noqa: BLE001
            servers.append({"name": str((s or {}).get("name", ""))[:64] if isinstance(s, dict) else "",
                            "error": f"listing_failed:{type(e).__name__}"})
    problems = [f"{k}:{v.get('error', '')}" for k, v in stores.items() if isinstance(v, dict) and v.get("status") == "error"]
    if not stores["tools_dir_exists"]:
        problems.append("tools_dir_missing")
    if stores.get("env_problem") and not allow_default_store:
        problems.append(stores["env_problem"])
    problems += [f"server:{s.get('name')}:{s['error']}" for s in servers if s.get("error")]
    return {"manifest_version": reg.manifest().get("version"), "stores": stores, "complete": not problems,
            "problems": problems, "mcp_servers": servers,
            "tools": [{"tool": t.name, "source": t.source, "side_effect": t.side_effect, "spec_sha": reg.spec_sha(t),
                       "listed": reg.listed(t) is None, "reason": (reg.listed(t) or {}).get("reason", "")}
                      for t in tools],
            "pending_tool_calls": pend}


def main() -> int:
    from app import boot  # noqa: F401,PLC0415  the services' start-up (app/ports.py)
    from app import tool_registry as reg  # noqa: PLC0415
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--check", action="store_true")
    g.add_argument("--write-builtins", action="store_true")
    g.add_argument("--unlisted", action="store_true")
    g.add_argument("--inventory", action="store_true")
    ap.add_argument("--allow-default-store", action="store_true",
                    help="--inventory: accept reading the default store directory when neither AGOS_TOOLS_DIR nor "
                         "AGOS_VAULT_PATH is set (otherwise the inventory is incomplete)")
    a = ap.parse_args()
    doc = _load(reg.MANIFEST_PATH)
    if a.check:
        d = drift(doc)
        print("\n".join(d) if d else f"ok: manifest v{doc.get('version')} matches the builtin tools")
        return 1 if d else 0
    if a.write_builtins:
        tools = {n: e for n, e in (doc.get("tools") or {}).items() if e.get("source") != "builtin"}
        tools.update(builtin_entries())
        new = {"schema": reg.MANIFEST_SCHEMA, "version": int(doc.get("version") or 0) + 1,
               "tools": dict(sorted(tools.items()))}
        with open(reg.MANIFEST_PATH, "w", encoding="utf-8") as f:
            json.dump(new, f, ensure_ascii=False, indent=1, sort_keys=True)
            f.write("\n")
        print(f"wrote manifest v{new['version']}: {len(tools)} tools")
        return 0
    if a.inventory:
        inv = inventory(allow_default_store=a.allow_default_store)
        print(json.dumps(inv, ensure_ascii=False, indent=1, sort_keys=True))
        if not inv["complete"]:
            print("inventory INCOMPLETE: " + ", ".join(inv["problems"]), file=sys.stderr)
            return 2
        return 0
    print(json.dumps({u["tool"]: {"source": u["source"], "spec_sha": u["current_sha"], "side_effect": u["side_effect"]}
                      for u in reg.unlisted()}, ensure_ascii=False, indent=1, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
