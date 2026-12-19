"""Owner API for the tool registry and MCP servers (Settings → حساب AGOS → الأدوات والصلاحيات).

GET    /api/admin/tools                      every tool: source, tier (default and effective), side effect, roles
PUT    /api/admin/tools/{name}/policy        {"tier"?, "side_effect"? (MCP only), "roles"?}: an owner override
DELETE /api/admin/tools/{name}/policy        back to the default
GET    /api/admin/tools/audit                refusals, approval requests and executions, overrides, MCP changes
GET    /api/admin/mcp/servers                configured servers (header names only, never values)
POST   /api/admin/mcp/servers                add {"name", "transport": "http"|"stdio", "url" | "command", "env"?,
                                             "headers"? (stored in the vault), "roles"?} and list its tools
POST   /api/admin/mcp/servers/{name}/refresh list its tools again
DELETE /api/admin/mcp/servers/{name}         remove it, its vault secrets and its tools' overrides

All routes need the owner code (app/admin.py require_admin).
"""
from __future__ import annotations

from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel, Field

from . import mcp_client, tool_contract, tool_registry
from .admin import require_admin

router = APIRouter()

POLICY_AR = {"unknown_tool": "أداة غير معروفة", "bad_tier": "مستوى غير صالح", "bad_side_effect": "نوع أثر غير صالح",
             "builtin_side_effect_fixed": "نوع أثر الأدوات المدمجة ثابت",
             "side_effect_floor": "هذه الأداة تخص المال أو المراسلة باسمها أو وصفها، ولا يمكن تصنيفها أقل من ذلك",
             "auto_blocked": "أدوات المال والمراسلة لا تكون تلقائية أبدًا؛ أقصى ما يمكن «بموافقة المالك»",
             "bad_roles": "أدوار غير معروفة",
             "builtin_roles_subset": "الأداة المدمجة يمكن سحبها من دور، ولا تُضاف لدور لا يملكها", "store_unavailable": "مجلد الإعدادات غير قابل للكتابة على الخادم"}


class PolicyIn(BaseModel):
    tier: str | None = Field(None, max_length=20)
    side_effect: str | None = Field(None, max_length=20)
    roles: list[str] | None = Field(None, max_length=20)


class ServerIn(BaseModel):
    name: str = Field(max_length=32)
    transport: str = Field(max_length=10)
    url: str | None = Field(None, max_length=500)
    command: list[str] | None = Field(None, max_length=32)
    env: dict[str, str] | None = None
    headers: dict[str, str] | None = None
    roles: list[str] | None = Field(None, max_length=20)


def _policy(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except tool_registry.ToolPolicyError as e:
        code = {"unknown_tool": 404, "store_unavailable": 503}.get(str(e), 400)
        raise HTTPException(code, POLICY_AR.get(str(e), str(e))) from e


def _mcp_http(e: mcp_client.McpError) -> HTTPException:
    code = {"not_found": 404, "exists": 409, "store_unavailable": 503, "stdio_needs_sandbox": 409}.get(str(e), 400)
    msg = mcp_client.err_text(str(e))
    return HTTPException(code, msg if msg == str(e) else f"{msg} ({e})")


@router.get("/api/admin/tools")
async def tools_list(request: Request, x_admin_code: str | None = Header(None)):
    require_admin(request, x_admin_code)
    return {"tools": tool_registry.listing(), "tiers": tool_registry.TIER_AR, "side_effects": tool_registry.SIDE_AR,
            "never_auto": list(tool_registry.NEVER_AUTO), "writable": tool_registry.writable(),
            "unledgered_effects": tool_registry.UNLEDGERED_EFFECTS}


@router.get("/api/admin/tools/manifest")
async def tools_manifest(request: Request, x_admin_code: str | None = Header(None)):
    """Every tool with its full contract (schema, limits, timeout, retry, auth by name, verification) and a hash."""
    require_admin(request, x_admin_code)
    return {**tool_contract.manifest(), "snapshot": tool_contract.snapshot()}


@router.get("/api/admin/tools/usage")
async def tools_usage(request: Request, limit: int = 200, tool: str | None = None,
                      x_admin_code: str | None = Header(None)):
    """The durable usage log (hashes and sizes, never argument values) and per-tool totals."""
    require_admin(request, x_admin_code)
    return {"usage": tool_contract.usage(max(1, min(limit, 1000)), tool), "stats": tool_contract.stats(),
            "durable": tool_registry.writable()}


@router.get("/api/admin/tools/audit")
async def tools_audit(request: Request, limit: int = 100, x_admin_code: str | None = Header(None)):
    require_admin(request, x_admin_code)
    return {"audit": tool_registry.audit_log(max(1, min(limit, 500)))}


@router.put("/api/admin/tools/{name}/policy")
async def tools_policy_set(name: str, body: PolicyIn, request: Request, x_admin_code: str | None = Header(None)):
    actor = require_admin(request, x_admin_code)
    return {"tool": _policy(tool_registry.set_override, name, actor, tier=body.tier, side_effect=body.side_effect,
                            roles=body.roles)}


@router.delete("/api/admin/tools/{name}/policy")
async def tools_policy_reset(name: str, request: Request, x_admin_code: str | None = Header(None)):
    actor = require_admin(request, x_admin_code)
    _policy(tool_registry.reset_override, name, actor)
    if not tool_registry.get(name):
        raise HTTPException(404, POLICY_AR["unknown_tool"])
    return {"tool": tool_registry.describe(name)}


@router.get("/api/admin/mcp/servers")
async def mcp_list(request: Request, x_admin_code: str | None = Header(None)):
    require_admin(request, x_admin_code)
    return {"servers": mcp_client.server_listing(), "stdio_available": mcp_client._sandbox_ready()}


@router.post("/api/admin/mcp/servers")
async def mcp_add(body: ServerIn, request: Request, x_admin_code: str | None = Header(None)):
    actor = require_admin(request, x_admin_code)
    try:
        return {"server": await mcp_client.add_server(body.model_dump(exclude_none=True), actor)}
    except mcp_client.McpError as e:
        raise _mcp_http(e) from e


@router.post("/api/admin/mcp/servers/{name}/refresh")
async def mcp_refresh(name: str, request: Request, x_admin_code: str | None = Header(None)):
    actor = require_admin(request, x_admin_code)
    try:
        return {"server": await mcp_client.refresh_via_gateway(name, actor)}
    except mcp_client.McpError as e:
        raise _mcp_http(e) from e


@router.delete("/api/admin/mcp/servers/{name}")
async def mcp_remove(name: str, request: Request, x_admin_code: str | None = Header(None)):
    actor = require_admin(request, x_admin_code)
    try:
        ok = mcp_client.remove_server(name, actor)
    except mcp_client.McpError as e:
        raise _mcp_http(e) from e
    if not ok:
        raise HTTPException(404, mcp_client.err_text("not_found"))
    return {"ok": True}
