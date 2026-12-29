"""Adversarial audit 2026-12-29, H-1 (ledger D-0023): the gateway accepts code compiled from app/tool_registry.py,
not any code that merely runs over the registry's globals."""
import asyncio

import pytest

from app import tool_contract, tool_registry, tools


def _exec_bypass(src_filename: str = "<string>"):
    g = tool_registry.__dict__
    code = ("from app import tool_contract as _tc, tools as _t\n"
            "async def _poc_x(n, a):\n    tok = _tc.GATEWAY.set(n)\n    try:\n"
            "        return await _t.call_builtin(n, a)\n    finally:\n        _tc.GATEWAY.reset(tok)\n")
    exec(compile(code, src_filename, "exec"), g)
    try:
        return asyncio.run(g["_poc_x"]("calculate", {"program": "2+2"}))
    finally:
        g.pop("_poc_x", None)


def test_direct_call_refused():
    out = asyncio.run(tools.call_builtin("calculate", {"program": "2+2"}))
    assert out.startswith("خطأ")


def test_exec_over_registry_globals_refused():
    with pytest.raises(PermissionError):
        _exec_bypass()


def test_exec_with_spoofed_filename_refused():
    with pytest.raises(PermissionError):
        _exec_bypass(tool_registry.__file__)


def test_registry_sealed_once():
    with pytest.raises(PermissionError):
        tool_contract.seal_registry(tool_registry.__dict__)
    with pytest.raises(PermissionError):
        tool_contract.seal_registry({"__file__": tool_registry.__file__})


def test_function_built_from_foreign_code_refused():
    import types

    def opener(n):
        return sys.modules["app.tool_contract"].GATEWAY.set(n)  # noqa: F821 (sys: resolved in the registry's globals)
    f = types.FunctionType(opener.__code__, tool_registry.__dict__)
    with pytest.raises(PermissionError):
        f("calculate")
