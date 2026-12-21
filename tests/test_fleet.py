"""The fleet coordinator runs every part at once and never lets one failure stop the others."""
import asyncio

from app import fleet, jellykit
from app.jellykit import samples


def test_every_jellykit_tool_has_a_sample():
    assert len(jellykit.JK_TOOLS) == 200
    for n in jellykit.JK_TOOLS:
        assert isinstance(samples.args_for(n, jellykit.schema(n)), dict)


def test_timed_catches_errors_and_timeouts():
    async def boom():
        raise RuntimeError("x")

    async def slow():
        await asyncio.sleep(5)
        return True, ""
    a = asyncio.run(fleet._timed("g", "a", boom()))
    b = asyncio.run(fleet._timed("g", "b", slow(), timeout=0.05))
    assert not a["ok"] and "RuntimeError" in a["detail"]
    assert not b["ok"] and b["group"] == "g"


def test_run_all_reports_every_group(monkeypatch):
    async def ok_rows(*a, **k):
        return [{"group": "search", "name": "s", "project": "s", "ok": True, "ms": 1, "detail": ""}]

    async def ok():
        return True, "ok"
    for f in ("_db", "_pgvector", "_sandbox", "_browser", "_gateway", "_trafilatura", "_pdfplumber", "_xlsx_reader",
              "_fastembed", "_harfbuzz"):
        monkeypatch.setattr(fleet, f, ok)
    monkeypatch.setattr(fleet, "_search_group", ok_rows)
    monkeypatch.setattr(fleet, "_models_group", ok_rows)
    r = asyncio.run(fleet.run_all(include_models=False))
    assert {"services", "libraries", "search", "tools"} <= set(r["groups"])
    assert r["groups"]["tools"]["total"] == 200
    assert r["groups"]["tools"]["ok"] == 200
    assert r["groups"]["libraries"]["ok"] == 11
    assert fleet.LAST["total"] == r["total"]
