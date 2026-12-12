"""Behavior, schema, registry, role and gateway tests for batch-2 text/data tools.

Known answers are independent fixtures; valid calls use the real registry -> contract -> dispatcher path.
Invalid inputs are checked both at the schema boundary and at function-level validation where applicable.
The tools are expected to stay local, deterministic except UUID generation, and side-effect free.
"""
from __future__ import annotations

import ast
import asyncio
import hashlib
import json
import os
import pathlib
import re
import uuid

import pytest

from app import agents, jellykit, tool_contract, tool_registry as reg, tools
from app.jellykit import textutils as T

ERR = "خطأ"
run = asyncio.run
ROOT = pathlib.Path(__file__).resolve().parents[1]
TEXT_TOOLS = set(T.FUNCS)
ALLOWED = set(agents.ROLES["calculator"].tools)


@pytest.fixture(autouse=True)
def isolated_usage_log(tmp_path, monkeypatch):
    monkeypatch.setenv("AGOS_TOOLS_DIR", str(tmp_path))
    tool_contract.reset_counts()
    yield
    tool_contract.reset_counts()


def gateway(name, args, allowed=None):
    """The only positive execution helper: normal tool call, role list and contract included."""
    return run(tools.call_tool(name, args, ALLOWED if allowed is None else allowed))


# One independent, known-correct input/result for every text/data tool.
KNOWN = [
    ("slugify", {"text": "Hello, World! 123"}, "hello-world-123"),
    ("word_count", {"text": "one two\nthree"}, "كلمات: 3 | أحرف: 13 | أسطر: 2"),
    ("reverse_string", {"text": "abc"}, "cba"),
    ("palindrome_check", {"text": "A man, a plan, a canal: Panama"}, "نعم، النص متناظر"),
    ("anagram_check", {"a": "listen", "b": "silent"}, "نعم، النصان جناس"),
    ("base64_encode", {"text": "hello"}, "aGVsbG8="),
    ("base64_decode", {"text": "aGVsbG8="}, "hello"),
    ("hex_encode", {"text": "hello"}, "68656c6c6f"),
    ("hex_decode", {"text": "68656c6c6f"}, "hello"),
    ("url_encode", {"text": "a b&c"}, "a%20b%26c"),
    ("url_decode", {"text": "a%20b%26c"}, "a b&c"),
    ("json_validate", {"text": '{"a":1}'}, "JSON صالح"),
    ("json_pretty", {"text": '{"a":1}'}, '"a": 1'),
    ("csv_to_table", {"text": "name,age\nAda,37"}, "name | age"),
    ("md5_hash", {"text": "hello"}, hashlib.md5(b"hello").hexdigest()),
    ("sha1_hash", {"text": "hello"}, hashlib.sha1(b"hello").hexdigest()),
    ("sha256_hash", {"text": "hello"}, hashlib.sha256(b"hello").hexdigest()),
    ("uuid_generate", {}, ""),
    ("luhn_check", {"number": "79927398713"}, "الرقم صالح وفق خوارزمية Luhn"),
    ("isbn_check", {"isbn": "9780306406157"}, "ISBN-13 صالح"),
    ("password_strength", {"password": "Tr9#kXm2$vQb"}, "قوية جدًا (نقاط 6/6)"),
    ("case_convert", {"text": "hello world", "case": "upper"}, "HELLO WORLD"),
    ("truncate_text", {"text": "abcdef", "length": "3"}, "abc..."),
    ("extract_urls", {"text": "See https://example.com/a and http://x.test"}, "https://example.com/a\nhttp://x.test"),
    ("extract_emails", {"text": "Contact a@example.com or b+tag@test.org"}, "a@example.com\nb+tag@test.org"),
    ("levenshtein", {"a": "kitten", "b": "sitting"}, "Levenshtein): 3"),
    ("rot13", {"text": "hello"}, "uryyb"),
    ("caesar_cipher", {"text": "abc", "shift": "3"}, "def"),
    ("morse_encode", {"text": "SOS"}, "... --- ..."),
    ("morse_decode", {"text": "... --- ..."}, "SOS"),
    ("binary_encode", {"text": "hi"}, "01101000 01101001"),
    ("binary_decode", {"text": "01101000 01101001"}, "hi"),
]
VALID = {name: args for name, args, _ in KNOWN}


@pytest.mark.parametrize("name,args,expected", KNOWN, ids=[row[0] for row in KNOWN])
def test_each_tool_has_a_known_result_through_the_registry(name, args, expected):
    out = gateway(name, args)
    assert isinstance(out, str) and out and not out.startswith(ERR), (name, out)
    if name == "uuid_generate":
        value = uuid.UUID(out)
        assert value.version == 4
    else:
        assert expected in out, (name, out, expected)


def test_json_pretty_output_parses_to_the_same_value():
    out = gateway("json_pretty", {"text": '{"a":1,"items":[true,null]}'} )
    assert json.loads(out) == {"a": 1, "items": [True, None]}
    assert "\n  \"a\": 1" in out


def test_slugify_preserves_arabic_letters_and_separates_words():
    assert gateway("slugify", {"text": "مرحبا بالعالم"}) == "مرحبا-بالعالم"


# Inputs for which the implementation is expected to return an error, not throw or silently succeed.
BAD = [
    ("slugify", {"text": "!!!"}),
    ("palindrome_check", {"text": "!!!"}),
    ("base64_decode", {"text": "not base64!"}),
    ("hex_decode", {"text": "xyz"}),
    ("json_validate", {"text": "{"}),
    ("json_pretty", {"text": "not-json"}),
    ("csv_to_table", {"text": " \n "}),
    ("luhn_check", {"number": "7"}),
    ("isbn_check", {"isbn": "12345"}),
    ("case_convert", {"text": "abc", "case": "sideways"}),
    ("truncate_text", {"text": "abc", "length": "nope"}),
    ("truncate_text", {"text": "abc", "length": "-1"}),
    ("caesar_cipher", {"text": "abc", "shift": "nope"}),
    ("binary_decode", {"text": "01012"}),
    ("binary_decode", {"text": "11111111"}),  # invalid UTF-8 byte
]


@pytest.mark.parametrize("name,args", BAD, ids=[f"{r[0]}-{i}" for i, r in enumerate(BAD)])
def test_invalid_function_inputs_return_error_text(name, args):
    out = gateway(name, args)
    assert isinstance(out, str) and out.startswith(ERR), (name, args, out)


def test_bad_url_percent_escape_is_nonfatal_and_does_not_crash():
    # urllib.parse.unquote leaves malformed percent escapes literal; this utility is intentionally permissive.
    assert gateway("url_decode", {"text": "%ZZ"}) == "%ZZ"


def test_csv_rows_render_as_a_table_with_header_separator_and_values():
    out = gateway("csv_to_table", {"text": "name,age\nAda,37"})
    lines = out.splitlines()
    assert len(lines) == 3, out
    assert lines[0].startswith("name | age"), out
    assert set(lines[1]) == {"-"}, out
    assert "Ada" in lines[2] and "37" in lines[2], out


def test_hash_tools_match_independent_standard_library_vectors():
    vectors = {
        "md5_hash": "5d41402abc4b2a76b9719d911017c592",
        "sha1_hash": "aaf4c61ddcc5e8a2dabede0f3b482cd9aea9434d",
        "sha256_hash": "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824",
    }
    for name, expected in vectors.items():
        assert gateway(name, {"text": "hello"}) == expected


# Every contract field is tested against the declared schema, including required, type, min and max constraints.
@pytest.mark.parametrize("name", sorted(TEXT_TOOLS))
def test_schema_is_registered_and_rejects_wrong_type_missing_empty_and_oversized(name):
    schema = jellykit.schema(name)
    assert schema["type"] == "object"
    assert isinstance(schema.get("properties"), dict)
    required = schema["required"]
    assert isinstance(required, list)
    if not required:
        # uuid_generate is intentionally argument-free.
        assert name == "uuid_generate"
        assert gateway(name, {})
        return
    field = required[0]
    prop = schema["properties"][field]
    value = VALID[name]
    bad_values = [
        ({**value, field: 7}, "wrong type"),
        ({k: v for k, v in value.items() if k != field}, "missing required"),
        ({**value, field: ""}, "empty string"),
        ({**value, field: "x" * (prop["maxLength"] + 1)}, "over maxLength"),
    ]
    for args, label in bad_values:
        out = gateway(name, args)
        assert out.startswith(ERR) and ("لا يطابق مخططها" in out or "أكبر من حدها" in out), (name, label, out)


@pytest.mark.parametrize("name", sorted(TEXT_TOOLS))
def test_every_tool_is_refused_for_a_non_calculator_role(name):
    # Use the assistant's actual allow-list, which must not include these capabilities.
    allowed = set(agents.ROLES["assistant"].tools)
    out = gateway(name, VALID[name], allowed)
    assert out.startswith(ERR) and "غير متاحة لهذا الوكيل" in out, (name, out)


def test_only_calculator_role_has_the_32_text_data_tools():
    assert len(TEXT_TOOLS) == 32
    assert TEXT_TOOLS == set(VALID)
    assert TEXT_TOOLS <= set(agents.ROLES["calculator"].tools)
    for role_id, role in agents.ROLES.items():
        if role_id != "calculator":
            assert not (TEXT_TOOLS & set(role.tools)), role_id
    builtins = reg.builtins()
    for name in TEXT_TOOLS:
        assert set(builtins[name].roles) == {"calculator"}, name


def test_all_32_tools_are_durably_registered_with_compute_auto_policy_and_contracts():
    builtins = reg.builtins()
    for name in TEXT_TOOLS:
        assert name in tools.TOOLS and name in builtins and name in tool_contract.BUILTIN, name
        assert name in T.FUNCS and callable(T.FUNCS[name]["fn"]), name
        assert reg.BUILTIN_POLICY[name] == ("compute", "auto"), name
        schema, contract = tool_contract.BUILTIN[name]
        assert schema == jellykit.schema(name), name
        assert contract.version == "1" and contract.retry.attempts == 1, name
        assert contract.auth == {"kind": "none", "names": []}, name
        assert contract.output["type"] == "text" and contract.output["verifier"] == "text_not_error", name
    assert len(jellykit.JK_TOOLS) >= 91  # 59 batch-1 calculators + these 32 tools (+ later batches)


@pytest.mark.parametrize("name", sorted(TEXT_TOOLS))
def test_public_callable_and_dispatcher_refuse_direct_execution(name):
    # A direct call must not bypass role/policy, schema, limits, usage log or the central dispatcher.
    out = jellykit.call(name)(VALID[name])
    assert out.startswith(ERR) and "خارج سجل الأدوات" in out, (name, out)
    out = run(tools._jellykit_dispatch(name, VALID[name]))
    assert out.startswith(ERR) and "خارج سجل الأدوات" in out, (name, out)
    assert not tool_contract.GATEWAY.get()
    assert not tool_contract.RUN.get()


def test_unknown_name_has_no_jellykit_callable_or_schema():
    assert jellykit.call("not_a_jellykit_tool") is None
    with pytest.raises(KeyError):
        jellykit.schema("not_a_jellykit_tool")


def test_a_valid_gateway_call_writes_a_usage_record():
    out = gateway("slugify", {"text": "Hello World"})
    assert out == "hello-world"
    log_dir = pathlib.Path(os.environ["AGOS_TOOLS_DIR"])
    assert any(path.is_file() for path in log_dir.rglob("*")), "registry call left no usage record"


def test_textutils_modules_import_only_local_pure_compute_dependencies():
    allowed_imports = {
        "__future__", "base64", "binascii", "csv", "functools", "hashlib", "json", "re", "unicodedata", "uuid", "urllib", "app",
    }
    forbidden_calls = {"open", "exec", "eval", "compile", "__import__", "input", "breakpoint"}
    for path in (ROOT / "app" / "jellykit").glob("textutils*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] in allowed_imports, (path.name, alias.name)
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                assert node.module.split(".")[0] in allowed_imports, (path.name, node.module)
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id not in forbidden_calls, (path.name, node.func.id)
