"""Test-only: run code as if the tool registry had admitted builtin `name` (tool_contract.GATEWAY).

GATEWAY can only be opened by code objects compiled from app/tool_registry.py, sealed when that module loaded
(tool_contract._make_admission, seal_registry). Unit tests of a single choke point (a Google client, an IMAP
connection, a Bot API call) need that admission without the whole registry path. This helper walks the closure of
tool_contract._from_registry and adds its own two code objects to the sealed set: exactly the in-process limit stated
in tool_contract._make_admission ("walk these closures and rewrite the sealed set"). Building a function over the
registry's globals alone no longer opens it (tests/test_tool_gate_identity.py). It lives
under tests/ only; tests/test_outbound_inventory.py proves that no module under app/ opens an admission outside
app/tool_registry.py and that nothing under app/ imports this helper. Negative tests never use it.
"""
from __future__ import annotations

import contextlib
import types

from app import tool_registry


def _open(name):
    return sys.modules["app.tool_contract"].GATEWAY.set(name)  # noqa: F821  (resolved in tool_registry's globals)


def _close(tok):
    sys.modules["app.tool_contract"].GATEWAY.reset(tok)  # noqa: F821


_OPEN = types.FunctionType(_open.__code__, tool_registry.__dict__)
_CLOSE = types.FunctionType(_close.__code__, tool_registry.__dict__)


def _trust_helper() -> None:
    from app import tool_contract
    cells = {c.cell_contents.__class__: c.cell_contents for c in tool_contract._from_registry.__closure__ or ()}
    sealed = cells[list]
    ns, codes, *rest = sealed[0]  # rest: the tier names sealed with the registry (audit report 20, H-3), unchanged
    sealed[0] = (ns, codes | {_open.__code__, _close.__code__}, *rest)


_trust_helper()


@contextlib.contextmanager
def admitted(name: str):
    tok = _OPEN(name)
    try:
        yield
    finally:
        _CLOSE(tok)


def run_as(name: str, coro):
    """asyncio.run(coro) inside the admission of builtin `name` (the task copies this context when it starts)."""
    import asyncio
    with admitted(name):
        return asyncio.run(coro)
