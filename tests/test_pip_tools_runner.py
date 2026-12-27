"""Directive 3, item 3 (option a): pip tools run only on the private runner, never inside the app process.

Discovery asks the runner for the `agos.tools` entry points installed in its image (kind pip_list); every call is a
signed pip_tool job pinned to the RECORD hash seen at discovery. With AGOS_RUNNER_IT_URL and AGOS_RUNNER_IT_KEY set,
the last tests run against a real runner (the CI image, or the production runner through the app container).
"""
import ast
import asyncio
import json
import os
import pathlib

import httpx
import pytest

from app import bootstrap, private_runner, receipts, tool_loader, tool_registry as reg

from test_tools_infra import KEY, fake_runner, runner_env, tdir  # noqa: F401  (fixtures)

RSHA = "a" * 64
TOOL = {"dist": "agos-tool-markdown", "version": "1.0.0", "ep": "markdown_to_html",
        "entry": "agos_tool_markdown:TOOL", "record_sha": RSHA,
        "decl": {"name": "markdown_to_html", "description": "Convert Markdown text to HTML", "side_effect": "compute",
                 "schema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}}}
NAME = "pip:agos_tool_markdown.markdown_to_html"


def runner(calls, *, tools=(TOOL,), call=None):
    def h(job):
        calls.append(job)
        if job["kind"] == "pip_list":
            return 200, {"ok": True, "tools": list(tools), "errors": [], "runner": {"egress": "none"}}
        if job["kind"] == "pip_tool":
            return call(job) if call else (200, {"ok": True, "result": {"html": "<p>" + job["args"]["text"] + "</p>"},
                                                 "record_sha": job["record_sha"]})
        return 403, {"ok": False, "error": "kind"}
    return fake_runner(h)


def _accept_all():
    names = sorted((tool_loader.load_manifest().get("tools") or {}))
    return tool_loader.discover(accept=names, actor="owner")


def test_pip_tools_are_discovered_from_the_runner_with_the_auto_tier_once_accepted(tdir, runner_env):  # noqa: F811
    calls = []
    private_runner.TRANSPORT = runner(calls)
    bootstrap.ensure()
    r = tool_loader.discover()
    assert NAME in r["added"] and calls[0]["kind"] == "pip_list"
    spec = reg.get(NAME)
    assert spec.source == "pip" and spec.side_effect == "compute" and spec.endpoint == "sha256:" + RSHA
    assert reg.effective(spec).tier == "approval"  # audit 2026-12-27 M-2
    _accept_all()
    assert reg.effective(spec).tier == "auto"
    entry = (tool_loader.load_manifest()["tools"])[NAME]
    assert entry["status"] == "active"


def test_pip_call_is_a_signed_runner_job_with_a_receipt_and_no_secret(tdir, runner_env, monkeypatch):  # noqa: F811
    monkeypatch.setenv("AGOS_SECRET_SHOULD_NOT_LEAK", "s3cr3t-value")
    calls = []
    private_runner.TRANSPORT = runner(calls)
    bootstrap.ensure()
    tool_loader.discover()
    _accept_all()
    out = asyncio.run(reg.call(NAME, {"text": "hi"}, {NAME}))
    assert json.loads(out) == {"html": "<p>hi</p>"}
    job = calls[-1]
    assert job == {"kind": "pip_tool", "dist": "agos-tool-markdown", "entry": "agos_tool_markdown:TOOL",
                   "args": {"text": "hi"}, "record_sha": RSHA, "timeout_s": tool_loader.TIMEOUT_S}
    assert "s3cr3t-value" not in json.dumps(calls) and KEY not in json.dumps(calls)
    chain = receipts._read_chain(receipts.system_path(), signer=receipts.signer())
    mine = [x for x in chain if x.get("tool") == NAME]
    assert mine and mine[-1]["ok"] is True and mine[-1]["mac"]


def test_pip_package_changed_on_the_runner_is_refused(tdir, runner_env):  # noqa: F811
    calls = []
    private_runner.TRANSPORT = runner(calls, call=lambda job: (409, {"ok": False, "error": "package changed",
                                                                     "record_sha": "b" * 64, "differs": "x.py"}))
    bootstrap.ensure()
    tool_loader.discover()
    _accept_all()
    out = asyncio.run(reg.call(NAME, {"text": "hi"}, {NAME}))
    assert out.startswith("خطأ") and "تغيّر" in out


def test_new_record_sha_needs_the_owner(tdir, runner_env):  # noqa: F811
    calls = []
    private_runner.TRANSPORT = runner(calls)
    bootstrap.ensure()
    tool_loader.discover()
    private_runner.TRANSPORT = runner(calls, tools=({**TOOL, "record_sha": "c" * 64},))
    r = tool_loader.discover()
    assert r["changed"] == [NAME] and reg.get(NAME) is None
    assert tool_loader.discover(accept=[NAME], actor="owner")["accepted"] == [NAME]
    assert reg.get(NAME).endpoint == "sha256:" + "c" * 64


def test_unreachable_runner_keeps_pip_entries_and_reports_it(tdir, runner_env):  # noqa: F811
    calls = []
    private_runner.TRANSPORT = runner(calls)
    bootstrap.ensure()
    tool_loader.discover()

    def down(request):
        raise httpx.ConnectError("down")
    private_runner.TRANSPORT = httpx.MockTransport(down)
    r = tool_loader.discover()
    assert r["missing"] == [] and any(e["source"] == "pip" and "unreachable" in e["error"] for e in r["errors"])
    assert tool_loader.load_manifest()["tools"][NAME]["status"] == "active"
    private_runner.TRANSPORT = runner(calls, tools=())  # reachable, and the package is gone: now it is missing
    assert tool_loader.discover()["missing"] == [NAME]


def test_without_a_runner_there_are_no_pip_tools_and_nothing_runs_in_process(tdir, monkeypatch):  # noqa: F811
    monkeypatch.delenv("AGOS_RUNNER_URL", raising=False)
    bootstrap.ensure()
    assert not any(s.source == "pip" for s in tool_loader.scan()[0])
    spec = reg.ToolSpec(NAME, "x", {"type": "object"}, "pip", "auto", "compute", server="agos-tool-markdown",
                        remote_name="agos_tool_markdown:TOOL", endpoint="sha256:" + RSHA)
    out = asyncio.run(tool_loader._run_pip(spec, {"text": "a"}))
    assert out.startswith("خطأ") and "داخل عملية التطبيق" in out


def test_the_app_never_imports_pip_entry_points():
    src = pathlib.Path(tool_loader.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    names = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)} | {
        a.name for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom)) for a in n.names}
    assert "entry_points" not in names and "metadata" not in names and ".load()" not in src


# ---------------------------------------------------------------- against a real runner (CI image / production)
IT_URL, IT_KEY = os.environ.get("AGOS_RUNNER_IT_URL", ""), os.environ.get("AGOS_RUNNER_IT_KEY", "")
real = pytest.mark.skipif(not (IT_URL and IT_KEY), reason="AGOS_RUNNER_IT_URL / AGOS_RUNNER_IT_KEY not set")


@real
def test_real_runner_lists_and_runs_the_pip_tools_with_egress_none(tdir, monkeypatch):  # noqa: F811
    monkeypatch.setenv("AGOS_RUNNER_URL", IT_URL)
    monkeypatch.setenv("AGOS_RUNNER_KEY", IT_KEY)
    monkeypatch.setenv("AGOS_SECRET_SHOULD_NOT_LEAK", "s3cr3t-value")
    private_runner.TRANSPORT = None
    listed = private_runner.list_pip()
    assert {t["decl"]["name"] for t in listed["tools"]} >= {"markdown_to_html", "date_diff"}
    if os.environ.get("AGOS_RUNNER_IT_EGRESS", "none") == "none":
        assert listed["runner"]["egress"] == "none"
    bootstrap.ensure()
    tool_loader.discover()
    _accept_all()
    out = asyncio.run(reg.call("pip:agos_tool_dates.date_diff", {"start": "2026-01-01", "end": "2026-12-24"},
                               {"pip:agos_tool_dates.date_diff"}))
    assert json.loads(out)["days"] == 357
    html = json.loads(asyncio.run(reg.call(NAME, {"text": "| a |\n|---|\n| 1 |"}, {NAME})))["html"]
    assert "<table>" in html
