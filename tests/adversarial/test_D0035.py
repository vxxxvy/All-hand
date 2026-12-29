"""D-0035 (audit 2026-12-29, M-8): a run request defaults to provider «free» (app/main.py, RunRequest), the weakest
model chain, which meets H-2 and C-1 on the default path. Changing the default needs a paid key the owner chooses
(owner task OT-14)."""
import pytest

from app import main


@pytest.mark.xfail(strict=True, reason="D-0035: the default provider is «free» (owner task OT-14)")
def test_default_provider_is_not_the_free_chain():
    assert main.RunRequest(goal="x").provider != "free"
