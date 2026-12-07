"""NaN / Infinity rejection for json_validate and json_pretty (review round 3 of PR #532).

Python's json module accepts the non-standard literals NaN, Infinity and -Infinity, and turns 1e999 into
infinity. None of these is valid JSON (RFC 8259), and json_pretty would print them back out as invalid JSON.
"""
from __future__ import annotations

import asyncio
import json

import pytest

from app import agents, tool_contract, tools

ALLOWED = set(agents.ROLES['calculator'].tools)
INVALID = 'غير صالح'
VALID = 'JSON صالح'


@pytest.fixture(autouse=True)
def isolated_usage_log(tmp_path, monkeypatch):
    monkeypatch.setenv('AGOS_TOOLS_DIR', str(tmp_path))
    tool_contract.reset_counts()
    yield
    tool_contract.reset_counts()


def call(name, text):
    return asyncio.run(tools.call_tool(name, {'text': text}, ALLOWED))


NON_FINITE = [
    'NaN', 'Infinity', '-Infinity', '+Infinity', 'nan', 'inf',
    '[NaN]', '[Infinity]', '[-Infinity]', '[1, NaN, 3]',
    '{"a": NaN}', '{"a": Infinity}', '{"a": -Infinity}', '{"a": {"b": [Infinity]}}',
    '{"NaN": NaN}', ' \n NaN \t ',
    '1e999', '-1e999', '[1e400]', '{"a": 1E999}', '{"a": 1.5e99999}',
]


@pytest.mark.parametrize('text', NON_FINITE)
def test_json_validate_rejects_non_finite(text):
    out = call('json_validate', text)
    assert INVALID in out and VALID not in out, (text, out)


@pytest.mark.parametrize('text', NON_FINITE)
def test_json_pretty_rejects_non_finite(text):
    out = call('json_pretty', text)
    assert INVALID in out, (text, out)
    assert 'NaN' not in out.replace('"NaN"', '') and 'Infinity' not in out, (text, out)


@pytest.mark.parametrize('text', [
    '{"a": "NaN"}', '["Infinity"]', '"-Infinity"', '{"NaN": 1}', '[1e308]', '[-1e308, 0.0, 1e-400]',
    '0', '-0', '1.5', '[]', '{}', 'null', 'true', '""', '12345678901234567890123456789',
])
def test_valid_json_is_still_accepted(text):
    assert VALID in call('json_validate', text)
    out = call('json_pretty', text)
    assert INVALID not in out
    assert json.loads(out) == json.loads(text)


def test_pretty_output_is_always_strict_json():
    out = call('json_pretty', '{"a": [1, 2.5, "NaN"], "b": {"c": null}}')
    json.loads(out, parse_constant=lambda c: (_ for _ in ()).throw(ValueError(c)))


def test_error_message_does_not_echo_the_input():
    out = call('json_validate', '{"secret": NaN}')
    assert 'secret' not in out
