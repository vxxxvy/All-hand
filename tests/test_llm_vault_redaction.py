"""The vault keeps every secret value away from model providers (review of #647 by all-us, round 2, item 5.3): written
before llm.py stopped importing app.vault and kept unchanged after, so it proves the injected interface does the same
job. A value the vault handled never reaches the provider's bytes (it is replaced by its name), a labelled credential
is scrubbed by sensitive.scrub_for_model, and a reply that carries a vault value comes back redacted."""
import asyncio
import json

import httpx
import pytest

from app import llm as L
from app import vault

# not a known key shape: only the vault knows it is a secret (built here so no scanner reads it as a key)
SECRET = "-".join(("vq7", "Zr4mT9pLx2", "Wd8KsN3bYc"))
LABELLED = "password: Hunter2-Qx9!plmZ"


@pytest.fixture(autouse=True)
def _model_hosts(monkeypatch):
    monkeypatch.setenv("MODEL_EGRESS_HOSTS", "vault-redact.invalid")


def _run(reply: str):
    sent = []

    def handler(req):
        sent.append(req.content)
        return httpx.Response(200, json={"choices": [{"message": {"content": reply}}]})

    async def go():
        c = L.LLM(L.LLMConfig("free", "https://vault-redact.invalid", "m", None, concurrency=1))
        c._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            return await c.chat([{"role": "system", "content": "s"},
                                 {"role": "user", "content": f"use {SECRET} and {LABELLED} for the supplier"}])
        finally:
            await c.close()
    return asyncio.run(go()), sent


def test_a_vault_value_never_reaches_the_model_provider():
    vault.remember("SUPPLIER_API_KEY", SECRET)
    out, sent = _run("done")
    assert out == "done" and len(sent) == 1
    raw = sent[0].decode()
    body = json.loads(raw)
    assert SECRET not in raw and "Hunter2-Qx9!plmZ" not in raw
    assert "[vault:SUPPLIER_API_KEY]" in body["messages"][-1]["content"]


def test_a_reply_that_carries_a_vault_value_is_redacted():
    vault.remember("SUPPLIER_API_KEY", SECRET)
    out, _ = _run(f"the key was {SECRET}")
    assert SECRET not in out and "[vault:SUPPLIER_API_KEY]" in out
