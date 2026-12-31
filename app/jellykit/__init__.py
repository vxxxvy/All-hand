"""Jellykit-compatible utility tools for AGOS (app/jellykit/).

Each tool is a pure local computation: it never touches the network, the host
filesystem or external services, so every tool here is side-effect class
``compute`` and tier ``auto`` (they run directly, through the tool registry and
the tool contract). Results are plain text; failures start with «خطأ».

Names follow the Jellykit site slugs (hyphenated). The set JK_TOOLS is what
app/tools.py routes through the registry gateway; the registry derives
policy, schemas and contracts from the same names.
"""
from __future__ import annotations

from . import calculators as _calculators
from . import textutils as _textutils
from . import devtext as _devtext
from . import devdata as _devdata
from . import finstats as _finstats
from .schemata import S as _S_calc
from .textutils_schemata import S as _S_text
from . import contracts as _contracts  # noqa: F401  registers the contracts in app/tool_contract.py

# Every registered jellykit builtin name. Kept here so app/tools.py,
# app/tool_registry.py and app/tool_contract.py stay in step (a test checks it).
JK_TOOLS: frozenset[str] = frozenset(_calculators.FUNCS) | frozenset(_textutils.FUNCS)     | frozenset(_devtext.FUNCS) | frozenset(_devdata.FUNCS) | frozenset(_finstats.FUNCS)
_SCHEMAS: dict[str, dict] = {**_S_calc, **_S_text, **_devtext.S, **_devdata.S, **_finstats.S}


def schema(name: str) -> dict:
    """The input JSON schema of one registered jellykit tool."""
    if name not in JK_TOOLS:
        raise KeyError(name)
    return _SCHEMAS[name]


__all__ = ["JK_TOOLS", "schema"]


def call(name: str):
    """Return the callable for one jellykit tool, or None if unregistered."""
    e = (_calculators.FUNCS.get(name) or _textutils.FUNCS.get(name) or _devtext.FUNCS.get(name)
         or _devdata.FUNCS.get(name) or _finstats.FUNCS.get(name))
    return e["fn"] if e else None



def desc(name: str) -> str:
    """The tool's description (the registry shows it to the model)."""
    e = (_calculators.FUNCS.get(name) or _textutils.FUNCS.get(name) or _devtext.FUNCS.get(name)
         or _devdata.FUNCS.get(name) or _finstats.FUNCS.get(name))
    return e["desc"] if e else ""
