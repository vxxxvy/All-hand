"""D-0034 (audit 2026-12-29, M-7): the app mounts integrations the orchestrator goal does not need (WhatsApp,
Telegram bot, browser hand-off, Google OAuth, mail, vault, key authority), each an authenticated entry point or a store
of secrets. Which of them stay is the owner's decision (owner task OT-13). The test states the fixed property: an
integration is not mounted unless it is switched on."""
import pytest

from app import main

OPTIONAL = ("/whatsapp", "/telegram", "/browser", "/google", "/mail")


@pytest.mark.xfail(strict=True, reason="D-0034: optional integrations are mounted by default (owner task OT-13)")
def test_optional_integrations_are_not_mounted_by_default():
    paths = set(main.app.openapi()["paths"]) | {getattr(r, "path", "") for r in main.app.routes}
    mounted = sorted({o for o in OPTIONAL for p in paths if p.startswith("/api" + o)})
    assert not mounted, mounted
