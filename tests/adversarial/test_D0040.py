"""D-0040 (منخفض): adversarial audit 2026-12-29, L-5. The WhatsApp webhook body (and the MCP JSON response) were
built with «raw += chunk» on bytes, one copy of the whole body per chunk. Ledger: ledger/defects.jsonl."""
import ast
import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[2]


def test_D0040_no_bytes_concatenation_in_stream_loops():
    bad = []
    for rel in ("app/whatsapp.py", "app/mcp_client.py"):
        tree = ast.parse((ROOT / rel).read_text())
        for loop in ast.walk(tree):
            if not isinstance(loop, ast.AsyncFor):
                continue
            inits = {}
            for node in ast.walk(tree):
                if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) and node.value.value == b"":
                    for t in node.targets:
                        if isinstance(t, ast.Name):
                            inits[t.id] = node.lineno
                if isinstance(node, ast.Assign) and isinstance(node.value, ast.Tuple):
                    for t, v in zip(getattr(node.targets[0], "elts", []), node.value.elts):
                        if isinstance(t, ast.Name) and isinstance(v, ast.Constant) and v.value == b"":
                            inits[t.id] = node.lineno
            for node in ast.walk(loop):
                if isinstance(node, ast.AugAssign) and isinstance(node.op, ast.Add) and isinstance(node.target, ast.Name) \
                        and node.target.id in inits:
                    bad.append(f"{rel}:{node.lineno}")
    assert bad == []


def test_D0040_webhook_still_reads_the_body(monkeypatch):
    import asyncio
    import hashlib
    import hmac
    import json

    from app import whatsapp
    body = json.dumps({"entry": []}).encode()

    class Req:
        headers = {"content-length": str(len(body))}

        async def stream(self):
            for i in range(0, len(body), 3):
                yield body[i:i + 3]
    secret = "s3cret"
    sig = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    monkeypatch.setattr(whatsapp, "enabled", lambda: True)
    monkeypatch.setattr(whatsapp, "_secret", lambda name: secret if name == "WHATSAPP_APP_SECRET" else "pnid")
    seen = {}
    monkeypatch.setattr(whatsapp, "ingest", lambda payload, pnid: seen.setdefault("p", payload) and {} or {})
    monkeypatch.setattr(whatsapp, "_rate_ok", lambda t: True)
    out = asyncio.run(whatsapp.webhook_receive(Req(), sig))
    assert seen.get("p") == {"entry": []}, out
