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


def _public_server(s: dict) -> dict:
    """A server as it may be pasted into a PR (review of 573, non-blocking note): no query string (it can carry a
    token), no user info, no stdio arguments or environment values (they can too). The `endpoint` digest is what the
    spec pins, so the reviewer can still match it."""
    from urllib.parse import urlparse  # noqa: PLC0415
    from app import mcp_client  # noqa: PLC0415
    out = {k: s.get(k) for k in ("name", "transport", "enabled", "roles", "headers")}
    out["endpoint"] = mcp_client.server_identity(s)
    if s.get("transport") == "http":
        p = urlparse(str(s.get("url") or ""))
        host = p.hostname or ""
        out["url"] = f"{p.scheme}://{host}{f':{p.port}' if p.port else ''}{p.path}" + ("?<redacted>" if p.query else "")
    else:
        cmd = list(s.get("command") or [])
        out["command"] = cmd[:1] + ([f"<{len(cmd) - 1} arguments redacted>"] if len(cmd) > 1 else [])
        out["env"] = sorted((s.get("env") or {}).keys())  # names only
    return out


def inventory() -> dict:
    """What the manifest would refuse on THIS instance (review 573-B1). Read-only; prints no secret (header values
    stay in the vault; server_listing gives header names only)."""
    from app import approvals, mcp_client, toolsmith, tool_registry as reg  # noqa: PLC0415
    tools = [*mcp_client.registered_tools(), *toolsmith.registered_tools()]
    pend = []
    for r in approvals.listing("pending"):
        if r.get("kind") != "tool.call":
            continue
        p = r.get("payload") or {}
        spec = next((t for t in tools if t.name == p.get("tool")), None) or reg.builtins().get(p.get("tool", ""))
        now = reg.spec_sha(spec) if spec else ""
        pend.append({"id": r.get("id"), "tool": p.get("tool"), "has_spec_sha": bool(p.get("spec_sha")),
                     "spec_matches": bool(now) and p.get("spec_sha") == now,
                     "tool_listed": bool(spec) and reg.listed(spec) is None})
    return {"manifest_version": reg.manifest().get("version"),
            "mcp_servers": [_public_server(s) for s in mcp_client.server_listing()],
            "tools": [{"tool": t.name, "source": t.source, "side_effect": t.side_effect, "spec_sha": reg.spec_sha(t),
                       "listed": reg.listed(t) is None, "reason": (reg.listed(t) or {}).get("reason", "")}
                      for t in tools],
            "pending_tool_calls": pend}


def main() -> int:
    from app import tool_registry as reg  # noqa: PLC0415
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--check", action="store_true")
    g.add_argument("--write-builtins", action="store_true")
    g.add_argument("--unlisted", action="store_true")
    g.add_argument("--inventory", action="store_true")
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
        print(json.dumps(inventory(), ensure_ascii=False, indent=1, sort_keys=True))
        return 0
    print(json.dumps({u["tool"]: {"source": u["source"], "spec_sha": u["current_sha"], "side_effect": u["side_effect"]}
                      for u in reg.unlisted()}, ensure_ascii=False, indent=1, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
