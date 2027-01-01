"""D-0074 (audit report 3, M-4): a read tool (idempotent, no start receipt) ran before anything checked that its
receipt could be signed. With no receipt key («kms_not_configured») the request left the server and only the end
receipt failed: an outbound request with no signed record, against «لا تنفيذ دون إيصال»."""
import asyncio

import pytest

from app import receipts
from app import tool_registry as tr
from app import tools


@pytest.fixture()
def sent(monkeypatch):
    out = []

    async def fake_fetch(url, *a, **k):
        out.append(url)
        return {"ok": True, "status": 200, "url": url, "text": "hello", "headers": {}, "content_type": "text/plain"}
    monkeypatch.setattr(tools, "fetch_raw_httpx", fake_fetch)
    monkeypatch.setattr(tools, "_net_gate", lambda *a, **k: None)
    return out


def test_no_receipt_key_means_the_read_tool_does_not_run(sent, monkeypatch):
    monkeypatch.delenv(receipts.TEST_KEY_ENV, raising=False)
    with pytest.raises(receipts.ReceiptUnavailable):
        receipts.signer()
    out = asyncio.run(tr.call("fetch_url", {"url": "https://example.com/a"}, {"fetch_url"}))
    assert sent == [], out


def test_with_a_receipt_key_it_runs(sent):
    asyncio.run(tr.call("fetch_url", {"url": "https://example.com/a"}, {"fetch_url"}))
    assert sent and sent[0].startswith("https://example.com/a")
