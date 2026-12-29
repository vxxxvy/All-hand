"""D-0043 (audit 2026-12-29, L-8): agos checks the code_sha the runner reports about itself (app/private_runner.py),
and one symmetric HMAC key signs both directions, so whoever holds it can speak as either side. A fix would need an
identity the runner cannot assert for itself (an asymmetric key held by the runner only, or an attested image
digest). The test states that property; it is an architectural limit until then."""
from pathlib import Path

import pytest

SRC = (Path(__file__).resolve().parents[2] / "app" / "private_runner.py").read_text(encoding="utf-8")


@pytest.mark.xfail(strict=True, reason="D-0043: one shared HMAC key, and the code sha is self-reported")
def test_runner_replies_are_verified_with_a_key_agos_cannot_sign_with():
    assert "Ed25519PublicKey" in SRC or "attestation" in SRC
