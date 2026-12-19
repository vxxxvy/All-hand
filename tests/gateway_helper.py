"""Test-only: run code as if the tool registry had admitted builtin `name` (tool_contract.GATEWAY).

GATEWAY can only be opened by code whose module globals are app/tool_registry.py's (tool_contract._make_admission).
Unit tests of a single choke point (a Google client, an IMAP connection, a Bot API call) need that admission without
the whole registry path. This helper builds a function over tool_registry's globals, which is exactly the in-process
limit stated in tool_contract._make_admission ("code running in the same process ... can still forge one"). It lives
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
