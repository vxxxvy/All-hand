"""D-0045 (متوسط): adversarial audit 2026-12-29, §7 and §9 gap 4. No test showed that a BYOK base_url chosen by the
user is held to the model host list (llm.MODEL_HOSTS + the owner's MODEL_EGRESS_HOSTS) on the path a request takes:
the request field goes through resolve_config(), then LLM.chat(), and no byte may leave for an unlisted host.
These tests follow that path, and check that every network call in app/llm.py and app/providers.py names its URL
through model_destination(), so no second path can carry a base_url out unchecked.
Ledger: ledger/defects.jsonl."""
import ast
import asyncio
import pathlib

import httpx
import pytest

from app import llm

ROOT = pathlib.Path(__file__).resolve().parents[2]


@pytest.fixture
def network(monkeypatch):
    calls: list[str] = []

    async def asend(self, request, *a, **k):
        calls.append(request.url.host)
        raise AssertionError("network reached")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", asend)
    monkeypatch.delenv("MODEL_EGRESS_HOSTS", raising=False)
    monkeypatch.delenv("LOCAL_LLM_URL", raising=False)
    return calls


def _chat(cfg):
    async def go():
        c = llm.LLM(cfg)
        try:
            await c.chat([{"role": "user", "content": "x"}])
        finally:
            await c.close()
    asyncio.run(go())


@pytest.mark.parametrize("base", [
    "https://attacker.example.com/v1", "http://openrouter.ai/api/v1", "https://openrouter.ai.attacker.example/api/v1",
    "https://user:pw@openrouter.ai/api/v1", "https://169.254.169.254/latest", "https://localhost:11434/v1",
])
def test_byok_base_url_from_the_request_is_refused_before_any_byte(network, base):
    cfg = llm.resolve_config("byok", "sk-test", "m", base, None)  # the request fields, as app/main.py passes them
    assert cfg.base_url == base.rstrip("/")
    with pytest.raises(llm.LLMError, match="model_egress"):
        _chat(cfg)
    assert network == []


def test_byok_base_url_on_the_owner_list_goes_out(network, monkeypatch):
    monkeypatch.setenv("MODEL_EGRESS_HOSTS", "llm.owner.example")
    cfg = llm.resolve_config("byok", "sk-test", "m", "https://llm.owner.example/v1", None)
    with pytest.raises(Exception):
        _chat(cfg)
    assert network and set(network) == {"llm.owner.example"}


def test_every_network_call_names_its_url_through_model_destination():
    """In app/llm.py and app/providers.py, the URL argument of every .get/.post/.request/.stream call is a
    model_destination(...) call or self._url() (which returns model_destination(...))."""
    bad, seen = [], []
    for rel in ("app/llm.py", "app/providers.py"):
        tree = ast.parse((ROOT / rel).read_text())
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr in ("get", "post", "request", "stream", "put")):
                continue
            recv = node.func.value
            if not (isinstance(recv, ast.Name) and recv.id == "c" or isinstance(recv, ast.Attribute)
                    and recv.attr == "_client"):
                continue
            arg = node.args[1] if node.func.attr in ("request", "stream") and len(node.args) > 1 else (
                node.args[0] if node.args else None)
            name = arg.func.attr if isinstance(arg, ast.Call) and isinstance(arg.func, ast.Attribute) else (
                arg.func.id if isinstance(arg, ast.Call) and isinstance(arg.func, ast.Name) else None)
            seen.append(f"{rel}:{node.lineno}")
            if name not in ("model_destination", "_url"):
                bad.append(f"{rel}:{node.lineno}")
    assert bad == []
    assert len(seen) >= 4, seen  # the four call sites known today (llm.py chat, providers.py tags/unload/models)
    src = (ROOT / "app/llm.py").read_text()
    assert "return model_destination(" in src.split("def _url(self)")[1].split("def ")[0]
