"""D-0006: admin.access_token() returned a cached Google token outside the tool gateway (shared module state)."""
import asyncio
import time

import pytest

from app import admin


def test_cached_token_not_returned_outside_gateway():
    admin._TOKEN.update(access="cached-access-token", exp=time.time() + 3600)
    try:
        with pytest.raises(admin.OutsideGateway):
            asyncio.run(admin.access_token())
    finally:
        admin._TOKEN.clear()
