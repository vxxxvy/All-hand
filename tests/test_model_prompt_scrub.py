"""D9 condition (docs/security/DECISIONS.md): no secret or credential reaches a model provider, Pollinations
(keyless, no data-processing agreement) included. Deterministic: app/sensitive.py scrub_for_model, applied in
app/llm.py LLM.chat to every provider right before the request body is built; this file checks the bytes that
would leave the process (httpx MockTransport), not only the helper."""
import asyncio
import json

import httpx
import pytest

from app import llm as L
from app.sensitive import SCRUBBED, scrub_for_model

SECRETS = {
    "openai_key": "sk-proj-" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4",
    "github_pat": "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8",
    "aws": "AKIA" + "ABCDEFGHIJKLMNOP",
    "telegram": "123456789:AA" + "abcdefghijklmnopqrstuvwxyz0123456789",
    "jwt": "eyJhbGciOiJIUzI1NiJ9." + "eyJzdWIiOiIxMjM0NTY3ODkwIn0." + "dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
}


@pytest.mark.parametrize("name", sorted(SECRETS))
def test_known_key_shapes_are_scrubbed(name):
    out, n = scrub_for_model(f"please use {SECRETS[name]} for the call")
    assert SECRETS[name] not in out and SCRUBBED in out and n == 1


# a key-shaped test value built at run time, so no secret-shaped literal is committed (gitleaks history scan)
_KEYLIKE = "0123456789" + "abcdef" + "ABCDEF"


@pytest.mark.parametrize("text,value", [
    ("password: Hunter2!x", "Hunter2!x"),
    ("كلمة المرور: Abc12345", "Abc12345"),
    ("api_key = " + _KEYLIKE, _KEYLIKE),
    ("the token is zzzzzzzzzzzzzzzz1234", "zzzzzzzzzzzzzzzz1234"),
])
def test_labelled_credentials_are_scrubbed(text, value):
    out, n = scrub_for_model(text)
    assert value not in out and n >= 1


def test_otp_scrubbed_only_next_to_a_credential():
    out, _ = scrub_for_model("password: Hunter2!x and code: 482913")
    assert "482913" not in out
    assert scrub_for_model("order code: 482913")[0] == "order code: 482913"


def test_ordinary_task_text_is_untouched():
    """Controls: commit SHAs, hashes, URLs, numbers and Arabic prose the task needs must pass unchanged."""
    text = ("راجع الـcommit 86d379c24757cabb3be98e4734fa2591c4c76a30 وsha256 "
            "e8b3bca62b47f939e8b3bca62b47f939e8b3bca62b47f939e8b3bca62b47f939\n"
            "https://github.com/vxxxvy/All-hand/pull/579  المجموع 5,334 اختبارًا\n   indented line\n")
    assert scrub_for_model(text) == (text, 0)


def test_multimodal_text_parts_are_scrubbed():
    msgs = [{"role": "user", "content": [{"type": "text", "text": "key " + SECRETS["github_pat"]},
                                         {"type": "image_url", "image_url": {"url": "data:..."}}]}]
    out = L.scrub_messages(msgs)
    assert SECRETS["github_pat"] not in json.dumps(out) and out[0]["content"][1] == msgs[0]["content"][1]


@pytest.mark.parametrize("provider", ["free", "openrouter"])
def test_bytes_sent_to_the_provider_hold_no_credential(monkeypatch, provider):
    monkeypatch.setenv("MODEL_EGRESS_HOSTS", "example.invalid")
    bodies = []

    def handler(req):
        bodies.append(req.content.decode())
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    async def go():
        c = L.LLM(L.LLMConfig(provider, "https://example.invalid", "m", None, concurrency=1))
        c._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            return await c.chat([{"role": "system", "content": "memory: password: Hunter2!x"},
                                 {"role": "user", "content": "deploy with " + SECRETS["openai_key"]}])
        finally:
            await c.close()
    assert asyncio.run(go()) == "ok"
    assert len(bodies) == 1
    sent = bodies[0]
    assert SECRETS["openai_key"] not in sent and "Hunter2!x" not in sent
    assert json.loads(sent)["messages"][1]["content"] == "deploy with " + SCRUBBED
