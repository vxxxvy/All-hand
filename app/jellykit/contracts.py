"""Per-tool contracts for the jellykit builtins (app/tool_contract.py BUILTIN).

All jellykit tools are pure local computations with no external effects, so repeating
a call is harmless (idempotent in effect). They are not all deterministic: random_number,
dice_roller, random_picker and random_name use the non-cryptographic random module (never
for secrets) and unix_timestamp with an empty date reads the clock. No network, no files,
no external services. Contract defaults: compute / auto /
read-only, no auth, 30s timeout, 10 calls per run, 20k input bytes, 20k output
chars, plain-text verifier. Version "1" (bump when behaviour changes).
"""
from __future__ import annotations

from .schemata import S as _S_calc
from .textutils_schemata import S as _S_text
from .devtext import S as _S_devtext
from .devdata import S as _S_devdata
from .finstats import S as _S_finstats

S = {**_S_calc, **_S_text, **_S_devtext, **_S_devdata, **_S_finstats}

def contract(name: str):
    from app.tool_contract import Contract, Limits, Retry
    return Contract(
        version="1",
        timeout_s=30.0,
        idempotent=True,
        retry=Retry(attempts=1),  # no retries: a failed pure calc is a failed call
        limits=Limits(max_input_bytes=20_000, max_output_chars=20_000, max_calls_per_run=10),
        auth={"kind": "none", "names": []},
        output={"type": "text", "verifier": "text_not_error"},
    )

BUILTIN: dict[str, tuple[dict, "object"]] = {n: (S[n], contract(n)) for n in S}


def _register() -> None:
    """Install these contracts in app/tool_contract.py (it never imports this package)."""
    from app.tool_contract import register_builtin_contracts  # noqa: PLC0415
    register_builtin_contracts(BUILTIN)


_register()
