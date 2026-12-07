"""Per-tool tests for the 32 jellykit text & data utility tools (app/jellykit, batch 2).

Expected values are worked out independently of the implementation (by hand, by the
identities noted next to them, or by a separate brute-force reference in this file),
not copied from tool output. Four layers, for every tool: a known-correct result;
malformed, wrong-type, out-of-range and edge input; role denial; and the single
execution path (tool registry gateway + tool contract). Offline.
"""
from __future__ import annotations

import ast
import asyncio
import base64
import hashlib
import json
import pathlib
import re
import time
import uuid

import pytest

from app import agents, approvals, jellykit, tool_contract, tool_registry as reg, tools
from app.jellykit import textutils as T

ERR = 'خطأ'
run = asyncio.run
ROOT = pathlib.Path(__file__).resolve().parents[1]
ALLOWED = set(agents.ROLES['calculator'].tools)


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv('AGOS_TOOLS_DIR', str(tmp_path))
    tool_contract.reset_counts()
    yield
    tool_contract.reset_counts()


_REAL_EXECUTE = reg.execute


def contract_run(name, runner, args=None):
    async def wrapper(spec, a):
        return await runner(spec, a)

    async def go():
        tok = approvals.RUN_ID.set('t-' + str(time.monotonic_ns()))
        try:
            with pytest.MonkeyPatch.context() as mp:
                mp.setattr(reg, 'execute', wrapper)
                text = await reg.call(name, VALID.get(name, {}) if args is None else args, {name})
            return text, tool_contract.LAST_STATUS.get(), None
        finally:
            approvals.RUN_ID.reset(tok)
    return run(go())


def admitted(name, fn):
    box = {}

    async def probe(_name, _args):
        try:
            box['r'] = fn()
        except BaseException as e:  # noqa: BLE001
            box['e'] = e
        return 'ok'
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(tools, 'call_builtin', probe)
        text, status, _ = contract_run(name, _REAL_EXECUTE)
    if 'e' in box:
        raise box['e']
    assert 'r' in box, ('the probe never ran inside the gateway', name, text, status)
    return box['r']


def direct(name, args):
    return admitted(name, lambda: T.FUNCS[name]['fn'](args))


def gateway(name, args, allowed=None):
    return run(tools.call_tool(name, args, ALLOWED if allowed is None else allowed))


# (tool, args, substring that must appear). Values: hand-computed, see the comment on each group.
KNOWN = [
    # text
    ('slugify', {'text': 'Hello World!'}, 'hello-world'),
    ('slugify', {'text': '  Multiple   Spaces  '}, 'multiple-spaces'),
    ('slugify', {'text': 'مرحبا بالعالم'}, 'مرحبا-بالعالم'),
    ('slugify', {'text': 'a_b-c.d'}, 'a-b-c-d'),
    ('word_count', {'text': 'مرحبا بالعالم'}, 'كلمات: 2'),
    ('word_count', {'text': 'one two three'}, 'كلمات: 3'),
    ('word_count', {'text': 'a\nb\nc'}, 'أسطر: 3'),
    ('reverse_string', {'text': 'abc'}, 'cba'),
    ('reverse_string', {'text': 'مرحبا'}, 'ابحرم'),
    ('palindrome_check', {'text': 'racecar'}, 'نعم'),
    ('palindrome_check', {'text': 'A man a plan a canal Panama'}, 'نعم'),
    ('palindrome_check', {'text': 'hello'}, 'لا'),
    ('anagram_check', {'a': 'listen', 'b': 'silent'}, 'نعم'),
    ('anagram_check', {'a': 'hello', 'b': 'world'}, 'لا'),
    # encoding
    ('base64_encode', {'text': 'hello'}, 'aGVsbG8='),
    ('base64_decode', {'text': 'aGVsbG8='}, 'hello'),
    ('hex_encode', {'text': 'hello'}, '68656c6c6f'),
    ('hex_decode', {'text': '68656c6c6f'}, 'hello'),
    ('url_encode', {'text': 'a b&c'}, 'a%20b%26c'),
    ('url_decode', {'text': 'a%20b%26c'}, 'a b&c'),
    # data
    ('json_validate', {'text': '{"a":1}'}, 'JSON صالح'),
    ('json_pretty', {'text': '{"a":1}'}, '"a": 1'),
    ('csv_to_table', {'text': 'a,b\nc,d'}, 'a | b'),
    ('csv_to_table', {'text': 'name,age\nAli,30'}, 'Ali'),
    # hashing
    ('md5_hash', {'text': 'hello'}, '5d41402abc4b2a76b9719d911017c592'),
    ('sha1_hash', {'text': 'hello'}, 'aaf4c61ddcc5e8a2dabede0f3b482cd9aea9434d'),
    ('sha256_hash', {'text': 'hello'}, '2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824'),
    ('uuid_generate', {}, '-'),
    # validation
    ('luhn_check', {'number': '79927398713'}, 'صالح'),
    ('luhn_check', {'number': '79927398710'}, 'غير صالح'),
    ('isbn_check', {'isbn': '9780306406157'}, 'ISBN-13 صالح'),
    ('isbn_check', {'isbn': '0306406152'}, 'ISBN-10 صالح'),
    ('isbn_check', {'isbn': '0306406153'}, 'ISBN-10 غير صالح'),
    ('password_strength', {'password': 'Abc123!@#'}, 'قوية'),
    ('password_strength', {'password': 'abc'}, 'ضعيفة'),
    # transform
    ('case_convert', {'text': 'hello', 'case': 'upper'}, 'HELLO'),
    ('case_convert', {'text': 'HELLO', 'case': 'lower'}, 'hello'),
    ('case_convert', {'text': 'hello world', 'case': 'title'}, 'Hello World'),
    ('truncate_text', {'text': 'abc', 'length': '2'}, 'ab...'),
    ('truncate_text', {'text': 'abc', 'length': '5'}, 'abc'),
    # extraction
    ('extract_urls', {'text': 'see https://x.com and http://a.io'}, 'https://x.com'),
    ('extract_urls', {'text': 'no links here'}, 'لا توجد روابط'),
    ('extract_emails', {'text': 'mail a@b.com now'}, 'a@b.com'),
    ('extract_emails', {'text': 'no email'}, 'لا توجد عناوين'),
    # distance
    ('levenshtein', {'a': 'kitten', 'b': 'sitting'}, '3'),
    ('levenshtein', {'a': 'abc', 'b': 'abc'}, '0'),
    # ciphers (educational, reversible, no secrets)
    ('rot13', {'text': 'hello'}, 'uryyb'),
    ('rot13', {'text': 'uryyb'}, 'hello'),
    ('caesar_cipher', {'text': 'abc', 'shift': '3'}, 'def'),
    ('caesar_cipher', {'text': 'xyz', 'shift': '3'}, 'abc'),
    ('caesar_cipher', {'text': 'ABC', 'shift': '1'}, 'BCD'),
    ('morse_encode', {'text': 'SOS'}, '... --- ...'),
    ('morse_decode', {'text': '... --- ...'}, 'SOS'),
    ('binary_encode', {'text': 'hi'}, '01101000 01101001'),
    ('binary_decode', {'text': '01101000 01101001'}, 'hi'),
]

VALID: dict[str, dict] = {}
for _t, _a, _ in KNOWN:
    VALID.setdefault(_t, _a)
IDS = [f'{t}-{i}' for i, (t, _, _) in enumerate(KNOWN)]

# Malformed or out-of-range input that must come back as an error text (never an exception).
BAD = [
    ('slugify', {'text': '!!!'}),
    ('base64_decode', {'text': 'not base64!!'}),
    ('hex_decode', {'text': 'zz'}),
    ('json_validate', {'text': 'not json'}),
    ('json_pretty', {'text': 'not json'}),
    ('luhn_check', {'number': '1'}),
    ('luhn_check', {'number': 'abc'}),
    ('isbn_check', {'isbn': '123'}),
    ('isbn_check', {'isbn': '123456789012'}),
    ('case_convert', {'text': 'hi', 'case': 'bogus'}),
    ('truncate_text', {'text': 'abc', 'length': '-1'}),
    ('truncate_text', {'text': 'abc', 'length': 'x'}),
    ('caesar_cipher', {'text': 'abc', 'shift': 'x'}),
    ('binary_decode', {'text': 'not binary'}),
    ('binary_decode', {'text': '2'}),
    ('csv_to_table', {'text': ''}),
    ('palindrome_check', {'text': '!!!'}),
]


# ------------------------------------------------------------------ coverage
def test_exactly_32_tools_and_each_has_a_known_answer_case():
    assert len(T.FUNCS) == 32
    assert {t for t, _, _ in KNOWN} == set(T.FUNCS)
    assert {t for t, _ in BAD} <= set(T.FUNCS)
    for name in T.FUNCS:
        assert name in {t for t, _, _ in KNOWN}, name
        assert sum(1 for t, _, _ in KNOWN if t == name) >= 1
        assert jellykit.desc(name).strip(), name
        assert jellykit.schema(name)['type'] == 'object'


# Tools whose input can actually be malformed (a format, a range, a choice, or a non-empty requirement the
# function itself enforces). Free-text tools accept any text, so the gateway schema is their only guard.
_NEEDS_BAD = {'slugify', 'base64_decode', 'hex_decode', 'json_validate', 'json_pretty', 'luhn_check',
              'isbn_check', 'case_convert', 'truncate_text', 'caesar_cipher', 'binary_decode',
              'palindrome_check', 'csv_to_table'}


def test_every_tool_with_a_malformable_input_has_an_error_case():
    assert _NEEDS_BAD - {t for t, _ in BAD} == set(), 'a tool has no malformed-input test'


# ------------------------------------------------------------------ known results
@pytest.mark.parametrize('name,args,expected', KNOWN, ids=IDS)
def test_known_result_function_layer(name, args, expected):
    out = direct(name, args)
    assert not out.startswith(ERR), out
    assert expected in out, out


@pytest.mark.parametrize('name,args,expected', KNOWN, ids=IDS)
def test_known_result_through_the_gateway(name, args, expected):
    out = gateway(name, args)
    assert not out.startswith(ERR), out
    assert expected in out, out


def test_hashes_match_stdlib_reference():
    for text in ('hello', 'world', 'مرحبا'):
        b = text.encode('utf-8')
        assert direct('md5_hash', {'text': text}) == hashlib.md5(b).hexdigest()
        assert direct('sha1_hash', {'text': text}) == hashlib.sha1(b).hexdigest()
        assert direct('sha256_hash', {'text': text}) == hashlib.sha256(b).hexdigest()


def test_base64_and_hex_round_trip():
    for text in ('hello', 'مرحبا بالعالم', 'a b&c=+/'):
        enc = direct('base64_encode', {'text': text})
        assert direct('base64_decode', {'text': enc}) == text
        hx = direct('hex_encode', {'text': text})
        assert direct('hex_decode', {'text': hx}) == text


def test_url_encode_decode_round_trip():
    for text in ('a b&c', 'مرحبا', 'x/y?z=1'):
        enc = direct('url_encode', {'text': text})
        assert direct('url_decode', {'text': enc}) == text


def test_uuid_is_a_valid_v4():
    u = direct('uuid_generate', {})
    parsed = uuid.UUID(u)
    assert parsed.version == 4


def test_levenshtein_matches_brute_force():
    def ref(a, b):
        dp = list(range(len(b) + 1))
        for i, ca in enumerate(a, 1):
            cur = [i]
            for j, cb in enumerate(b, 1):
                cur.append(min(dp[j] + 1, cur[j - 1] + 1, dp[j - 1] + (ca != cb)))
            dp = cur
        return dp[-1]
    for a, b in (('kitten', 'sitting'), ('flaw', 'lawn'), ('', 'abc'), ('abc', ''), ('مرحبا', 'مرحبا')):
        got = int(direct('levenshtein', {'a': a, 'b': b}).rsplit(': ', 1)[1])
        assert got == ref(a, b), (a, b)


def test_ciphers_are_reversible():
    for text in ('hello world', 'AGOS', 'مرحبا'):
        assert direct('rot13', {'text': direct('rot13', {'text': text})}) == text
        for shift in ('3', '13', '25'):
            enc = direct('caesar_cipher', {'text': text, 'shift': shift})
            dec = direct('caesar_cipher', {'text': enc, 'shift': str(26 - int(shift) % 26)})
            assert dec == text, (text, shift)


def test_morse_and_binary_round_trip():
    for text in ('SOS', 'HELLO', 'AGOS 123'):
        assert direct('morse_decode', {'text': direct('morse_encode', {'text': text})}) == text
        assert direct('binary_decode', {'text': direct('binary_encode', {'text': text})}) == text


def test_csv_to_table_aligns_columns():
    out = direct('csv_to_table', {'text': 'name,age\nAli,30\nMohammed,25'})
    lines = out.splitlines()
    assert 'name' in lines[0] and 'age' in lines[0]
    assert 'Mohammed' in lines[3]


# ------------------------------------------------------------------ bad and edge input
@pytest.mark.parametrize('name,args', BAD, ids=[f'{t}-{i}' for i, (t, _) in enumerate(BAD)])
def test_bad_input_is_an_error_text_never_an_exception_or_a_number(name, args):
    out = direct(name, args)
    assert isinstance(out, str) and out.startswith(ERR), out


@pytest.mark.parametrize('name,args', BAD, ids=[f'{t}-{i}' for i, (t, _) in enumerate(BAD)])
def test_bad_input_through_the_gateway_is_never_a_success(name, args):
    out = gateway(name, args)
    assert out.startswith(ERR), out


# Tools whose fields expect a specific format (a number, a unit, a case name, valid base64/hex/JSON/binary):
# a clearly-invalid value like 'zz!' must be refused. Free-text tools (slugify, word_count, hashes, etc.) accept
# any text, so they are not listed here.
_STRUCTURED = {
    'luhn_check': ['number'], 'isbn_check': ['isbn'], 'truncate_text': ['length'],
    'caesar_cipher': ['shift'], 'case_convert': ['case'], 'binary_decode': ['text'],
    'base64_decode': ['text'], 'hex_decode': ['text'], 'json_validate': ['text'], 'json_pretty': ['text'],
}


def _non_text_cases():
    for name, fields in _STRUCTURED.items():
        for field in fields:
            yield name, field


@pytest.mark.parametrize('name,field', list(_non_text_cases()))
def test_a_non_numeric_value_in_each_field_is_refused(name, field):
    args = dict(VALID[name])
    args[field] = 'zz!'
    assert direct(name, args).startswith(ERR)


@pytest.mark.parametrize('name', sorted(T.FUNCS))
def test_schema_rejects_wrong_type_missing_empty_and_oversized(name):
    required = jellykit.schema(name)['required']
    if not required:
        assert str(uuid.UUID(gateway(name, {}))).startswith('-') is False  # uuid_generate takes no input
        return
    field = required[0]
    bad_inputs = [
        {**VALID[name], field: 5},
        {k: v for k, v in VALID[name].items() if k != field},
        {**VALID[name], field: ''},
        {**VALID[name], field: 'x' * 25000},
    ]
    for args in bad_inputs:
        out = gateway(name, args)
        # oversized input is refused by the contract's byte limit before the schema check, so accept either message
        assert out.startswith(ERR) and ('لا يطابق مخططها' in out or 'أكبر من حدها' in out), (name, args, out)


# ------------------------------------------------------------------ roles
def test_only_the_calculator_role_has_the_tools():
    for rid, role in agents.ROLES.items():
        if rid != 'calculator':
            assert not (set(role.tools) & set(T.FUNCS)), rid
    b = reg.builtins()
    for name in T.FUNCS:
        assert set(b[name].roles) == {'calculator'}, name


@pytest.mark.parametrize('role_id', [r for r in agents.ROLES if r != 'calculator'])
def test_every_other_role_is_refused_every_tool(role_id):
    allowed = set(agents.ROLES[role_id].tools)
    for name in sorted(T.FUNCS):
        out = gateway(name, VALID[name], allowed)
        assert out.startswith(ERR) and 'غير متاحة لهذا الوكيل' in out, (role_id, name, out)


def test_an_empty_or_unrelated_allow_list_is_refused():
    for allowed in (set(), {'web_search'}, {'calculate'}):
        assert gateway('slugify', {'text': 'x'}, allowed).startswith(ERR)


# ------------------------------------------------------------------ single execution path, policy, contract
@pytest.mark.parametrize('name', sorted(T.FUNCS))
def test_direct_execution_outside_the_gateway_is_refused(name):
    out = run(tools.call_builtin(name, VALID[name]))
    assert out.startswith(ERR) and 'خارج سجل الأدوات' in out, out
    out2 = run(tools._jellykit_dispatch(name, VALID[name]))
    assert out2.startswith(ERR) and 'خارج سجل الأدوات' in out2, out2


def _refused(out):
    return isinstance(out, str) and out.startswith(ERR) and 'خارج سجل الأدوات' in out


@pytest.mark.parametrize('name', sorted(T.FUNCS))
def test_the_public_callable_refuses_a_direct_call(name):
    fn = jellykit.call(name)
    assert callable(fn)
    assert _refused(fn(VALID[name])), name
    assert _refused(fn({})), name
    assert _refused(T.FUNCS[name]['fn'](VALID[name])), name
    assert _refused(getattr(T, name)(VALID[name])), name
    assert not hasattr(fn, '__wrapped__'), name
    assert not tool_contract.GATEWAY.get()


@pytest.mark.parametrize('name', sorted(T.FUNCS))
def test_the_callable_refuses_when_the_gateway_admitted_a_different_tool(name):
    other = 'slugify' if name != 'slugify' else 'word_count'
    assert _refused(admitted(other, lambda: jellykit.call(name)(VALID[name]))), (name, other)


@pytest.mark.parametrize('name', sorted(T.FUNCS))
def test_the_callable_runs_only_inside_its_own_gateway(name):
    out = admitted(name, lambda: jellykit.call(name)(VALID[name]))
    assert isinstance(out, str) and out and not out.startswith(ERR), (name, out)
    assert not tool_contract.GATEWAY.get()
    assert not _refused(gateway(name, VALID[name]))


@pytest.mark.parametrize('name', sorted(T.FUNCS))
def test_opening_the_gateway_by_hand_is_refused_and_admits_nothing(name):
    with pytest.raises(PermissionError):
        tool_contract.GATEWAY.set(name)
    assert not tool_contract.GATEWAY.get()
    assert _refused(jellykit.call(name)(VALID[name])), name
    assert _refused(T.FUNCS[name]['fn'](VALID[name])), name
    assert _refused(run(tools.call_builtin(name, VALID[name]))), name


# ---- the per-run call limit (contract: max_calls_per_run=10) is enforced before the tool runs, and logged
@pytest.mark.parametrize('name', sorted(T.FUNCS))
def test_the_eleventh_call_in_one_run_is_refused_before_it_runs_and_is_logged(name, monkeypatch):
    assert tool_contract.BUILTIN[name][1].limits.max_calls_per_run == 10
    ran = []
    orig_call = jellykit.call

    def counting_call(n):
        fn = orig_call(n)

        def counted(args):
            if n == name:
                ran.append(n)
            return fn(args)
        return counted
    monkeypatch.setattr(jellykit, 'call', counting_call)
    other = 'slugify' if name != 'slugify' else 'word_count'
    approvals.RUN_ID.set('run-limit-' + name)
    try:
        outs = [gateway(name, VALID[name]) for _ in range(11)]
        assert not any(o.startswith(ERR) for o in outs[:10]), outs[:10]
        assert outs[10].startswith(ERR) and 'حدها في هذه المهمة' in outs[10] and '(10 ' in outs[10], outs[10]
        assert len(ran) == 10
        rows = tool_contract.usage(12, tool=name)
        assert [r['status'] for r in rows[:11]] == ['limit'] + ['ok'] * 10, [r['status'] for r in rows]
        assert rows[0].get('error') == 'per-run limit' and rows[0]['out_chars'] > 0
        assert not gateway(other, VALID[other]).startswith(ERR)
        approvals.RUN_ID.set('run-limit-other-' + name)
        assert not gateway(name, VALID[name]).startswith(ERR)
        assert len(ran) == 11
    finally:
        approvals.RUN_ID.set('')


def test_an_unregistered_name_has_no_callable():
    assert jellykit.call('not_a_jellykit_tool') is None
    assert jellykit.call('calculate') is None


def test_registered_everywhere_with_compute_auto_policy_and_a_contract():
    b = reg.builtins()
    for name in T.FUNCS:
        assert name in tools.TOOLS and name in b and name in tool_contract.BUILTIN, name
        assert reg.BUILTIN_POLICY[name] == ('compute', 'auto'), name
        schema, contract = tool_contract.BUILTIN[name]
        assert schema == jellykit.schema(name) and schema['type'] == 'object'
        assert contract.version == '1' and contract.retry.attempts == 1
        assert contract.auth == {'kind': 'none', 'names': []}
        assert contract.output['verifier'] == 'text_not_error'


def test_the_audit_identity_invariant_still_holds_with_the_textutils_tools():
    b = reg.builtins()
    assert set(b) == set(tools.TOOLS) == set(reg.BUILTIN_POLICY) == set(tool_contract.BUILTIN)
    assert len(jellykit.JK_TOOLS) == 91 and jellykit.JK_TOOLS <= set(b)


def test_a_call_through_the_gateway_is_logged_in_the_usage_record():
    gateway('slugify', {'text': 'x'})
    log_dir = pathlib.Path(__import__('os').environ['AGOS_TOOLS_DIR'])
    files = [p for p in log_dir.rglob('*') if p.is_file()]
    assert files, 'no usage record was written for a gateway call'


# ------------------------------------------------------------------ no hidden side effects
ALLOWED_IMPORTS = {'__future__', 'functools', 're', 'base64', 'binascii', 'hashlib', 'json', 'uuid', 'urllib'}
FORBIDDEN_CALLS = {'open', 'exec', 'eval', 'compile', '__import__', 'input', 'breakpoint'}


def test_textutils_module_imports_nothing_that_can_reach_the_network_files_or_processes():
    path = ROOT / 'app' / 'jellykit' / 'textutils.py'
    tree = ast.parse(path.read_text(encoding='utf-8'))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                assert a.name.split('.')[0] in ALLOWED_IMPORTS, a.name
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            assert node.module.split('.')[0] in ALLOWED_IMPORTS or node.module == 'app.tool_contract', node.module
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in FORBIDDEN_CALLS, node.func.id


def test_no_function_depends_on_a_name_that_is_not_defined():
    import builtins
    tree = ast.parse((ROOT / 'app' / 'jellykit' / 'textutils.py').read_text(encoding='utf-8'))
    defined = set(dir(builtins))
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            defined.add(node.name)
        elif isinstance(node, ast.Import):
            defined |= {(a.asname or a.name).split('.')[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            defined |= {a.asname or a.name for a in node.names}
        elif isinstance(node, (ast.Name, ast.arg)) and isinstance(getattr(node, 'ctx', ast.Store()), ast.Store):
            defined.add(node.id if isinstance(node, ast.Name) else node.arg)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            defined.add(node.name)
    used = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}
    assert used - defined == set(), used - defined
