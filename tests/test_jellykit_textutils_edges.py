"""Adversarial and boundary tests for csv_to_table, luhn_check, isbn_check and password_strength.

Added after the independent review of PR #532. Expected values come from published vectors and from
independent reference implementations written here, never from the implementation under test.
"""
from __future__ import annotations

import asyncio
import csv
import io
import random
import re
import unicodedata

import pytest

from app import agents, tool_contract, tools

ERR = 'خطأ'
INVALID = 'غير صالح'
run = asyncio.run
ALLOWED = set(agents.ROLES['calculator'].tools)


@pytest.fixture(autouse=True)
def isolated_usage_log(tmp_path, monkeypatch):
    monkeypatch.setenv('AGOS_TOOLS_DIR', str(tmp_path))
    tool_contract.reset_counts()
    yield
    tool_contract.reset_counts()


def call(name, args):
    tool_contract.reset_counts()  # the per-task call limit is not what is under test here
    return run(tools.call_tool(name, args, ALLOWED))


def verdict(out):
    assert isinstance(out, str)
    if out.startswith(ERR):
        return 'error'
    return 'invalid' if INVALID in out else 'valid'


# ----------------------------------------------------------------------------- Luhn
def ref_luhn(digits: str) -> bool:
    nums = [int(c) for c in digits][::-1]
    return (sum(nums[0::2]) + sum(sum(divmod(2 * n, 10)) for n in nums[1::2])) % 10 == 0


LUHN_VALID = ['79927398713', '4111111111111111', '4539148803436467', '4111 1111 1111 1111',
              '4111-1111-1111-1111', '  79927398713  ', '79927398713\n']
LUHN_INVALID = ['4111111111111112', '79927398710', '4539148803436468']
LUHN_ERROR = [
    'abc79927398713', '79927398713abc', '7992 7398 713x', '4111_1111', '4111.1111', '+79927398713',
    '--79927398713', '7992--7398', '7992  7398', '7992 -7398', '7', '0', '1 ', '79927398713\n5',
    '\u0667\u0669\u0669\u0662\u0667\u0663\u0669\u0668\u0667\u0661\u0663',  # Arabic-Indic digits
    '\uff17\uff19\uff19\uff12\uff17\uff13\uff19\uff18\uff17\uff11\uff13',  # full-width digits
    '7992\u200b7398713',  # zero-width space
    '7992\t7398713',
    ' ',
]


@pytest.mark.parametrize('n', LUHN_VALID)
def test_luhn_published_valid_numbers(n):
    assert verdict(call('luhn_check', {'number': n})) == 'valid'


@pytest.mark.parametrize('n', LUHN_INVALID)
def test_luhn_wrong_check_digit_is_invalid_not_error(n):
    assert verdict(call('luhn_check', {'number': n})) == 'invalid'


@pytest.mark.parametrize('n', LUHN_ERROR)
def test_luhn_rejects_letters_foreign_digits_and_bad_separators_instead_of_ignoring_them(n):
    # The old code stripped everything that was not a digit, so garbage around a valid number passed.
    assert verdict(call('luhn_check', {'number': n})) == 'error', n


def test_luhn_matches_independent_reference_on_random_numbers_with_and_without_separators():
    rng = random.Random(532)
    for _ in range(400):
        digits = ''.join(rng.choice('0123456789') for _ in range(rng.randint(2, 24)))
        expected = 'valid' if ref_luhn(digits) else 'invalid'
        assert verdict(call('luhn_check', {'number': digits})) == expected, digits
        grouped = ' '.join(digits[i:i + 4] for i in range(0, len(digits), 4))
        assert verdict(call('luhn_check', {'number': grouped})) == expected, grouped


def test_luhn_every_completed_check_digit_is_accepted_and_only_that_digit():
    rng = random.Random(7)
    for _ in range(60):
        body = ''.join(rng.choice('0123456789') for _ in range(rng.randint(1, 18)))
        good = [d for d in '0123456789' if ref_luhn(body + d)]
        assert len(good) == 1
        for d in '0123456789':
            expected = 'valid' if d == good[0] else 'invalid'
            assert verdict(call('luhn_check', {'number': body + d})) == expected, body + d


# ----------------------------------------------------------------------------- ISBN
def ref_isbn10(code: str) -> bool:
    vals = [10 if ch == 'X' else int(ch) for ch in code]
    return sum(v * w for v, w in zip(vals, range(10, 0, -1))) % 11 == 0


def ref_isbn13(code: str) -> bool:
    return code[:3] in ('978', '979') and sum(int(ch) * (3 if i % 2 else 1) for i, ch in enumerate(code)) % 10 == 0


ISBN_VALID = ['0306406152', '080442957X', '0-8044-2957-X', '080442957x', 'ISBN 0-306-40615-2', 'isbn:0306406152',
              '03064-06152', '9780306406157', '978-0-306-40615-7', 'ISBN 978-0-306-40615-7', ' 9780306406157 ']
ISBN_INVALID = ['0306406153', '030640615X', '9780306406158', '9790306406158',
                '1234567890128']  # 1234567890128 has a correct EAN-13 check digit but is not a 978/979 ISBN
ISBN_ERROR = [
    '0804429X75',  # X anywhere but last in ISBN-10
    'X306406152', '978030640615X', 'abc0306406152', '0306406152abc', '12345', '12345678901', '123456789012',
    '97803064061571', '-0306406152', '0306406152-', '978--0306406157', 'ISBN', 'ISBN:', '\u0660\u0663\u0660\u0666\u0664\u0660\u0666\u0661\u0665\u0662',
    '0306406152\n0', '03064\t06152', '0306 406152 ?',
]


@pytest.mark.parametrize('n', ISBN_VALID)
def test_isbn_published_valid_values(n):
    assert verdict(call('isbn_check', {'isbn': n})) == 'valid', n


@pytest.mark.parametrize('n', ISBN_INVALID)
def test_isbn_wrong_checksum_or_non_isbn_prefix_is_invalid(n):
    assert verdict(call('isbn_check', {'isbn': n})) == 'invalid', n


@pytest.mark.parametrize('n', ISBN_ERROR)
def test_isbn_malformed_input_is_an_error_never_a_crash_or_a_silent_pass(n):
    assert verdict(call('isbn_check', {'isbn': n})) == 'error', n


def test_isbn10_and_isbn13_match_independent_references_including_x_check_digit():
    rng = random.Random(10)
    seen_x = False
    for _ in range(500):
        body = ''.join(rng.choice('0123456789') for _ in range(9))
        last = rng.choice('0123456789X')
        code = body + last
        seen_x = seen_x or last == 'X'
        expected = 'valid' if ref_isbn10(code) else 'invalid'
        assert verdict(call('isbn_check', {'isbn': code})) == expected, code
    assert seen_x
    for _ in range(500):
        code = rng.choice(['978', '979', '123']) + ''.join(rng.choice('0123456789') for _ in range(10))
        expected = 'valid' if ref_isbn13(code) else 'invalid'
        assert verdict(call('isbn_check', {'isbn': code})) == expected, code


def test_isbn10_with_x_in_any_non_final_position_is_rejected():
    for pos in range(9):
        code = list('030640615') + ['2']
        code[pos] = 'X'
        assert verdict(call('isbn_check', {'isbn': ''.join(code)})) == 'error', code


def test_isbn13_with_x_anywhere_is_rejected():
    for pos in range(13):
        code = list('9780306406157')
        code[pos] = 'X'
        assert verdict(call('isbn_check', {'isbn': ''.join(code)})) == 'error', code


# ----------------------------------------------------------------------------- CSV
def width(text: str) -> int:
    """Independent display-width reference (wide = 2, combining/format = 0)."""
    return sum(0 if unicodedata.category(c) in ('Mn', 'Me', 'Cf') else 2 if unicodedata.east_asian_width(c) in 'WF' else 1
               for c in text)


def table(text):
    out = call('csv_to_table', {'text': text})
    assert not out.startswith(ERR), (text, out)
    return out.split('\n')


def test_csv_quoted_field_with_comma_stays_one_cell():
    expected = '\n'.join(['name     | note', '-' * 15, 'Smith, J | ok  '])
    assert call('csv_to_table', {'text': 'name,note\n"Smith, J",ok'}) == expected


def test_csv_escaped_quotes_are_unescaped():
    lines = table('q\n"say ""hi"""')
    assert len(lines) == 3 and lines[2] == 'say "hi"'


def test_csv_newline_inside_quotes_does_not_split_the_record():
    lines = table('a,b\n"x\ny",z')
    assert len(lines) == 3 and lines[2].startswith('x y | z'), lines


def test_csv_short_ragged_row_is_padded_not_dropped():
    lines = table('a,b,c\n1,2')
    assert len(lines) == 3 and all(l.count('|') == 2 for l in (lines[0], lines[2])), lines
    assert lines[2].startswith('1 | 2 |')


def test_csv_long_ragged_row_keeps_extra_columns_and_does_not_crash():
    # The old implementation sized columns with zip() and raised IndexError on a row longer than the shortest.
    lines = table('a,b\n1,2,3,4')
    assert all(l.count('|') == 3 for l in (lines[0], lines[2])), lines
    assert lines[2].startswith('1 | 2 | 3 | 4')
    lines = table('a,b,c\n1\n1,2,3,4,5')
    assert all(l.count('|') == 4 for l in (lines[0], lines[2], lines[3])), lines


@pytest.mark.parametrize('bad', ['a,b\n"oops,1', 'a,"b"c', '"a""', 'a,"b'])
def test_csv_malformed_quoting_is_an_error(bad):
    assert call('csv_to_table', {'text': bad}).startswith(ERR)


def test_csv_bom_and_crlf_are_handled():
    lines = table('\ufeffname,age\r\nAda,37\r\n')
    assert len(lines) == 3 and lines[0].startswith('name | age') and lines[2].startswith('Ada  | 37')


def test_csv_blank_and_whitespace_only_lines_are_skipped():
    assert len(table('a,b\n\n  ,  \n1,2\n')) == 3


def test_csv_trailing_empty_cell_is_kept():
    lines = table('a,b,\n1,2,3')
    assert all(l.count('|') == 2 for l in (lines[0], lines[2])), lines


def test_csv_single_column():
    assert table('a\nbb') == ['a ', '--', 'bb']


def test_csv_tab_in_cell_is_shown_as_space():
    assert '\t' not in call('csv_to_table', {'text': 'a\tb,c'})


def test_csv_wide_and_combining_characters_align_by_display_width():
    lines = table('\u540d\u524d,\u5e74\u9f62\n\u592a\u90ce,3\nabc,\u0627\u0644\u0639\u0631\u0628\u064a\u0629')
    body = [lines[0]] + lines[2:]
    assert len({width(l) for l in body}) == 1, lines


def test_csv_empty_and_blank_input_is_an_error():
    for t in (' \n ', '\n\n', ',,\n,,'):
        assert call('csv_to_table', {'text': t}).startswith(ERR), t


def test_csv_random_ragged_quoted_input_roundtrips_without_crashing():
    rng = random.Random(99)
    alphabet = ['a', 'b', 'Z', ',', '"', ' ', '\n', '\u0627', '\u540d', '7', '|']
    for _ in range(200):
        nrows = rng.randint(1, 6)
        rows = []
        for _ in range(nrows):
            row = [''.join(rng.choice(alphabet) for _ in range(rng.randint(0, 6))) for _ in range(rng.randint(1, 5))]
            rows.append(row)
        buf = io.StringIO()
        csv.writer(buf, lineterminator='\n').writerows(rows)
        kept = [r for r in rows if any(c.strip() for c in r)]
        out = call('csv_to_table', {'text': buf.getvalue()})
        if not kept:
            assert out.startswith(ERR)
            continue
        assert not out.startswith(ERR), (rows, out)
        lines = out.split('\n')
        assert len(lines) == len(kept) + 1, (rows, out)
        body = [lines[0]] + lines[2:]
        assert len({width(l) for l in body}) == 1, (rows, out)
        for r, line in zip(kept, body):
            cells = [' '.join(c.splitlines()).strip() for c in r]
            assert [c.strip() for c in line.split(' | ')][:len(cells)] == cells or '|' in ''.join(cells), (r, line)


# ----------------------------------------------------------------------------- password strength
def pw_score(p):
    out = call('password_strength', {'password': p})
    assert not out.startswith(ERR), out
    m = re.search('([0-9])/6', out)
    assert m, out
    return int(m.group(1))


@pytest.mark.parametrize('p', [
    'password', 'Password1!', 'P@ssw0rd!', 'p4ssw0rd', 'PASSWORD', '12345678', '123456789012', 'qwertyuiop', 'Qwerty123!',
    'iloveyou2024!', 'Admin123!', 'Welcome1!', 'letmein', '1q2w3e4r', 'aaaaaaaaaaaa', 'Aaaaaaaa1!', '1111111111111111',
    'abcdefgh', 'zyxwvuts'])
def test_common_repetitive_or_sequential_passwords_are_weak_even_when_they_use_every_character_class(p):
    assert pw_score(p) <= 2, p


@pytest.mark.parametrize('p', ['password', 'P@ssw0rd!', 'Password1!', 'PASSWORD', 'iloveyou2024!', 'Admin123!'])
def test_common_passwords_are_capped_at_weak_and_explained(p):
    out = call('password_strength', {'password': p})
    assert pw_score(p) <= 1 and '\u0643\u0644\u0645\u0629 \u0645\u0631\u0648\u0631 \u0634\u0627\u0626\u0639\u0629' in out, out


def test_known_strong_inputs_keep_their_exact_scores():
    assert call('password_strength', {'password': 'Tr9#kXm2$vQb'}) == '\u0627\u0644\u0642\u0648\u0629: \u0642\u0648\u064a\u0629 \u062c\u062f\u064b\u0627 (\u0646\u0642\u0627\u0637 6/6).'
    assert pw_score('Xk7#mQ2!p') == 5
    assert pw_score('correcthorsebatterystaple') == 3  # long lowercase passphrase: length points + lowercase only


def test_sequence_penalty_applies_to_the_old_abc123_example():
    assert pw_score('Abc123!@#xyz') < pw_score('Tr9#kXm2$vQb')
    assert pw_score('Abcd1234!') < pw_score('Xk7#mQ2!p')


def test_ordering_weak_below_strong():
    assert pw_score('password') < pw_score('Xk7#mQ2!p') <= pw_score('Tr9#kXm2$vQb')


def test_low_character_variety_is_penalised():
    assert pw_score('aA1!aA1!aA1!') < pw_score('Tr9#kXm2$vQb')


def test_the_password_is_never_echoed_back():
    for p in ('Tr9#kXm2$vQb', 'password', 'Xk7#mQ2!p'):
        assert p not in call('password_strength', {'password': p})


@pytest.mark.parametrize('p', [
    '\u0643\u0644\u0645\u0629-\u0645\u0631\u0648\u0631-\u0642\u0648\u064a\u0629-\u0662\u0660\u0662\u0664!',  # Arabic passphrase
    '\U0001f600\U0001f680\U0001f525 pass', 'a\x00b\x00c\x00d', 'x' * 2000, '\u01c5\u00df\u0130 weird',
])
def test_unusual_input_never_crashes_and_scores_within_range(p):
    assert 0 <= pw_score(p) <= 6


def test_arabic_passphrase_scores_as_good_or_better():
    assert pw_score('\u0643\u0644\u0645\u0629-\u0645\u0631\u0648\u0631-\u0642\u0648\u064a\u0629-\u0662\u0660\u0662\u0664!') >= 3




@pytest.mark.parametrize('p', [' ', '        ', '\t\n'])
def test_whitespace_only_password_is_rejected_at_the_schema_boundary(p):
    assert call('password_strength', {'password': p}).startswith(ERR)
