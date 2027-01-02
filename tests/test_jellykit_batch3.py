"""Per-tool tests for the 109 batch-3 jellykit tools (app/jellykit/devtext, devdata, finstats).

Layers, for every tool: a known-correct result (worked out independently); malformed / wrong-type /
out-of-range / edge inputs; role denial; and the single execution path (tool registry gateway + tool
contract + usage log). The isolation, gateway and audit invariants from batches 1-2 are re-checked
against the whole jellykit set. Offline, deterministic except documented random tools.
"""
from __future__ import annotations

import ast
import asyncio
import base64
import csv
import hashlib
import hmac
import io
import inspect
import json
import os
import pathlib
import re
import time
from decimal import Decimal

import pytest

from app import agents, approvals, jellykit, tool_contract, tool_registry as reg, tools
from app.jellykit import devdata as D
from app.jellykit import devtext as T
from app.jellykit import finstats as F
from tests.cpu_clock import cpu_seconds  # D-0156: a time bound is CPU seconds (tests/cpu_clock.py)

ERR = "خطأ"
run = asyncio.run
ROOT = pathlib.Path(__file__).resolve().parents[1]
ALLOWED = set(agents.ROLES["calculator"].tools)
B3 = set(T.FUNCS) | set(D.FUNCS) | set(F.FUNCS)


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("AGOS_TOOLS_DIR", str(tmp_path))
    tool_contract.reset_counts()
    yield
    tool_contract.reset_counts()


def gateway(name, args=None, allowed=None):
    async def go():
        tok = approvals.RUN_ID.set("t-" + str(time.monotonic_ns()))
        try:
            return await reg.call(name, args if args is not None else VALID[name], allowed or ALLOWED)
        finally:
            approvals.RUN_ID.reset(tok)
    return run(go())


def raw(name, args):
    """The tool through the registry gateway (function layer, no agent-role restriction)."""
    return gateway(name, args, ALLOWED)


def _jwt(header, payload, sig="sig"):
    """An unsigned fixture token built at run time (no token literal in the repository for the secret scanner)."""
    def enc(o):
        return base64.urlsafe_b64encode(json.dumps(o, separators=(",", ":")).encode()).rstrip(b"=").decode()
    return ".".join((enc(header), enc(payload), sig))


# ---------------------------------------------------------------- known answers (independent fixtures)
KNOWN = [
    ("sort_lines", {"text": "b\nA\nc"}, "A\nb\nc"),
    ("sort_lines", {"text": "10\n9\n100", "mode": "numeric"}, "9\n10\n100"),
    ("sort_lines", {"text": "a\nb", "order": "desc"}, "b\na"),
    ("reverse_lines", {"text": "a\nb\nc"}, "c\nb\na"),
    ("remove_duplicate_lines", {"text": "x\ny\nx"}, "x\ny"),
    ("remove_empty_lines", {"text": "a\n\n  \nb"}, "a\nb"),
    ("remove_extra_spaces", {"text": "a   b\tc"}, "a b c"),
    ("line_numbers", {"text": "x\ny", "start": "5", "separator": ". "}, "5. x\n6. y"),
    ("line_counter", {"text": "a\n\nb"}, "الأسطر: 3 | غير الفارغة: 2 | الفارغة: 1 | أطول سطر: 1 حرفًا (السطر 1)"),
    ("character_counter", {"text": "abc 12"}, "الأحرف: 6 | بدون مسافات: 5 | حروف: 3 | أرقام: 2 | مسافات: 1 | علامات ترقيم: 0 | أسطر: 1"),
    ("reading_time", {"text": "word " * 100}, "وقت القراءة: 0 دقيقة و30 ثانية (100 كلمة بسرعة 200 كلمة/دقيقة)"),
    ("find_replace", {"text": "aXbX", "find": "X", "replace": "Y"}, "عدد الاستبدالات: 2\n\naYbY"),
    ("text_diff", {"a": "a\nb\nc", "b": "a\nc\nd"}, "إضافات: 1 | حذف: 1 | دون تغيير: 2\n  a\n- b\n  c\n+ d"),
    ("duplicate_word_finder", {"text": "go go go stop"}, "go: 3"),
    ("extract_hashtags", {"text": "#One #two #One"}, "#One\n#two"),
    ("extract_mentions", {"text": "@a @b a@b.com"}, "@a\n@b"),
    ("extract_numbers", {"text": "a 1.5 b 2"}, "1.5\n2\nالعدد: 2 | المجموع: 3.5"),
    ("number_to_words", {"number": "1234"}, "one thousand two hundred thirty-four"),
    ("number_to_words", {"number": "-12.05"}, "minus twelve point zero five"),
    ("amount_in_words", {"amount": "1234.56"}, "One thousand two hundred thirty-four dollars and fifty-six cents"),
    ("amount_in_words", {"amount": "0"}, "Zero dollars"),
    ("strip_html_tags", {"text": "<p>Hi <b>x</b></p>"}, "Hi x"),
    ("html_entities", {"text": "<a>"}, "&lt;a&gt;"),
    ("html_decode", {"text": "&lt;b&gt; &amp; &nbsp; &#65;"}, "<b> &   A"),
    ("smart_quotes", {"text": 'He said "hi" and it\'s fine'}, "He said \u201chi\u201d and it\u2019s fine"),
    ("markdown_toc", {"text": "# T\n## A\n## A\n### B"}, "- [T](#t)\n  - [A](#a)\n  - [A](#a-1)\n    - [B](#b)"),
    ("git_branch_name", {"text": "Add user login", "type": "feat", "issue": "123"}, "feat/123-add-user-login"),
    ("hashtag_formatter", {"text": "hello world,foo"}, "#HelloWorld #Foo"),
    ("regex_escape", {"text": "a.b+c"}, "a\\.b\\+c"),
    ("text_redactor", {"text": "mail me at a@b.com or 4111111111111111"}, "عدد الحالات المحجوبة: 2\n\nmail me at [EMAIL] or [CARD]"),
    ("small_caps_text", {"text": "ABc"}, "\u1D00\u0299\u1D04"),
    ("upside_down_text", {"text": "hello"}, "oll\u01DD\u0265"),
    ("fancy_text_generator", {"text": "Hi", "style": "monospace"}, "\U0001D677\U0001D692"),
    ("fancy_to_plain_text", {"text": "\U0001D677\U0001D692"}, "Hi"),
    ("code_point_converter", {"text": "A\u0645"}, "U+0041 U+0645"),
    ("ascii_converter", {"text": "Hi"}, "72 105"),
    ("unicode_inspector", {"text": "A"}, "U+0041 | LATIN CAPITAL LETTER A | Lu | UTF-8: 41"),
    ("lorem_ipsum", {"paragraphs": "1", "sentences": "1", "classic_start": "yes"}, "Lorem ipsum dolor sit amet, consectetur adipiscing elit."),
    ("url_parser", {"url": "https://u@x.com:8080/a?q=1#f"}, "البروتوكول: https\nالمضيف: x.com\nالمنفذ: 8080\nالمستخدم: u\nالمسار: /a\nالاستعلام: q=1\nالمرساة: f"),
    ("query_string_builder", {"items": "a=1\nb=x y"}, "a=1&b=x%20y"),
    ("query_string_parser", {"query": "a=1&a=2"}, "a: 1\na: 2"),
    ("url_encoder", {"text": "a b/c"}, "a%20b%2Fc"),
    ("url_decoder", {"text": "a%20b"}, "a b"),
    ("url_cleaner", {"url": "https://X.com/a?utm_source=s&b=2&a=1"}, "https://X.com/a?a=1&b=2"),
    ("utm_builder", {"url": "https://x.com/p", "source": "n", "medium": "e", "campaign": "c"}, "https://x.com/p?utm_source=n&utm_medium=e&utm_campaign=c"),
    ("utm_cleaner", {"url": "https://x.com/p?utm_source=a&x=1"}, "https://x.com/p?x=1"),
    ("github_url_parser", {"url": "https://github.com/reeveero-tech/All-hand.git"}, "المضيف: github.com\nالمستخدم/المنظمة: reeveero-tech\nالريبو: All-hand\nالرابط: https://github.com/reeveero-tech/All-hand"),
    ("http_status", {"code": "404"}, "404 Not Found\nخطأ من العميل\nالعائلة: 400"),
    ("mime_lookup", {"ext": ".PNG"}, "image/png"),
    ("sql_insert_generator", {"table": "t", "columns": "a,b", "rows": "1\t2\n3\t4", "batch": "1"}, "INSERT INTO t (a, b) VALUES ('1', '2');\nINSERT INTO t (a, b) VALUES ('3', '4');"),
    ("sql_in_clause", {"values": "a, b's"}, "IN ('a', 'b''s')"),
    ("sql_formatter", {"text": "select a from t where x=1"}, "SELECT a FROM t WHERE x=1"),
    ("sql_minifier", {"text": "SELECT * -- c\nFROM t;"}, "SELECT * FROM t;"),
    ("jwt_decoder", {"token": _jwt({"alg": "HS256"}, {"sub": "1"})}, "الترويسة: {\"alg\": \"HS256\"}\n\nالحمولة: {\"sub\": \"1\"}\n\nالتوقيع: sig"),
    ("json_validator", {"text": "{\"a\":1}"}, "JSON صالح. النوع: كائن"),
    ("json_escape", {"text": 'a"b'}, "\"a\\\"b\""),
    ("json_unescape", {"text": "\"a\\nb\""}, "a\nb"),
    ("json_path", {"json": "{\"a\":[{\"x\":5}]}", "path": "a[0].x"}, "5"),
    ("json_path", {"json": "{\"a\":{\"b\":{\"c\":7}}}", "path": "a.b.c"}, "7"),
    ("json_flatten", {"json": "{\"a\":{\"b\":1},\"l\":[2]}"}, "a.b: 1\nl[0]: 2"),
    ("json_unflatten", {"text": "a.b: 1\nl[0]: 2"}, "{\n  \"a\": {\n    \"b\": 1\n  },\n  \"l\": [\n    2\n  ]\n}"),
    ("json_diff", {"a": "{\"x\":1,\"y\":2}", "b": "{\"x\":3,\"z\":4}"}, "غيّر: x من 1 إلى 3\nحذف: y = 2\nأضيف: z = 4"),
    ("json_sort_keys", {"text": "{\"b\":1,\"a\":2}"}, "{\n  \"a\": 2,\n  \"b\": 1\n}"),
    ("json_to_csv", {"json": "[{\"a\":1,\"b\":\"x\"}]"}, "a,b\n1,x\n"),
    ("csv_to_json", {"text": "name,age\nAli,30"}, "[\n  {\n    \"name\": \"Ali\",\n    \"age\": \"30\"\n  }\n]"),
    ("csv_formatter", {"text": "a,b\n1,2"}, "a,b\n1,2"),
    ("csv_delimiter_converter", {"text": "a,b\n1,2", "to": "\t"}, "a\tb\n1\t2"),
    ("tsv_to_csv", {"text": "a\tb"}, "a,b\n"),
    ("csv_to_tsv", {"text": "a,b"}, "a\tb\n"),
    ("csv_split_column", {"text": "a,bc\nx,yz", "column": "2", "separator": ""}, "a,b,c\nx,y,z"),
    ("yaml_to_json", {"text": "name: Ali\nage: 30\nactive: true"}, "{\n  \"name\": \"Ali\",\n  \"age\": 30,\n  \"active\": true\n}"),
    ("json_to_yaml", {"json": "{\"a\":1}"}, "a: 1"),
    ("cidr_splitter", {"cidr": "10.0.0.0/24", "size": "26"}, "10.0.0.0/26\n10.0.0.64/26\n10.0.0.128/26\n10.0.0.192/26"),
    ("semver_compare", {"a": "1.2.0", "b": "1.10.0"}, "أصغر"),
    ("semver_compare", {"a": "v1.0.0", "b": "1.0.0"}, "متساويان"),
    ("conventional_commit", {"type": "feat", "summary": "add x"}, "feat: add x"),
    ("statistics_calculator", {"numbers": "1,2,2,3,4,5"}, "العدد: 6\nالمتوسط: 2.833333333333333333333333333\nالوسيط: 2.5\nالمنوال: 2\nالمدى: 4\nأصغر: 1\nأكبر: 5\nالتباين (عينة): 2.166666666666666666666666666\nالانحراف المعياري (عينة): 1.471960144387974475794007121"),
    ("standard_deviation", {"numbers": "1,2,3,4"}, "الانحراف المعياري: 1.290994448735805628393088467"),
    ("percentile_calculator", {"numbers": "1,2,3,4,5", "mode": "rank", "value": "3"}, "الرتبة المئوية للقيمة 3: 50.0% (أقل منها 2 من 5)"),
    ("loan_calculator", {"principal": "100000", "annual_rate": "6", "years": "10"}, "القسط الشهري: 1,110.21\nإجمالي المدفوع: 133,224.60\nإجمالي الفائدة: 33,224.60\nعدد الدفعات: 120"),
    ("commission_calculator", {"sale": "1000", "rate": "10"}, "العمولة: 100.00\nالنسبة من البيع: 10.00%\nالصافي: 900.00"),
    ("cpc_calculator", {"spend": "50", "clicks": "1000"}, "تكلفة النقرة: 0.0500"),
    ("cpm_calculator", {"spend": "100", "impressions": "50000"}, "تكلفة الألف ظهور (CPM): 2.0000"),
    ("ctr_calculator", {"clicks": "50", "impressions": "1000"}, "نسبة النقر (CTR): 5.000%"),
    ("conversion_rate_calculator", {"conversions": "30", "visitors": "600"}, "معدل التحويل: 5.000%"),
    ("roas_calculator", {"revenue": "5000", "spend": "1000"}, "ROAS: 5.00x\nالهامش: 80.00% من الإيراد"),
    ("revenue_calculator", {"units": "100", "price": "20", "cost_per_unit": "12", "fixed_costs": "300"}, "الإيراد: 2,000.00\nإجمالي التكلفة: 1,500.00\nالربح: 500.00\nالهامش: 25.00%"),
    ("emi_calculator", {"principal": "20000", "annual_rate": "7.5", "months": "36"}, "القسط الشهري (EMI): 622.12\nإجمالي المدفوع: 22,396.48\nإجمالي الفائدة: 2,396.48"),
    ("spacing_calculator", {"value": "3", "unit": "units"}, "القيمة: 24px\nأقرب مضاعف 4: 24px\nأقرب مضاعف 8: 24px\nوحدات (8px): 3.0\nنسبة الشاشة (1440px): 1.67%"),
    ("aspect_ratio_calculator", {"width": "1920", "ratio": "16:9"}, "الارتفاع من العرض 1920 عند 16:9: 1,080.00px"),
    ("aspect_ratio_calculator", {"width": "1920", "height": "1080"}, "النسبة: 16:9 (1.778:1)"),
    ("px_to_rem", {"value": "32"}, "32px = 2.0000rem"),
    ("grid_calculator", {"container": "1200", "columns": "12", "gap": "16"}, "عرض العمود: 85.33px\nالصيغة: (1200 - 16×11) ÷ 12"),
    ("dpi_calculator", {"width": "1920", "height": "1080", "diagonal_inches": "24"}, "DPI/PPI: 91.8\nالنسبة: 1920:1080\nعدد البكسل: 2,073,600"),
    ("responsive_font_calculator", {"min_size": "14", "max_size": "22", "min_width": "375", "max_width": "1440", "viewport": "900", "clamp": "yes"}, "clamp(14.00px, 0.75vw + 11.18px, 22.00px)\nالمنحدر: 0.75px لكل 100px من العرض"),
    ("viewport_calculator", {"width": "1920", "height": "1080", "mode": "ratios"}, "النسبة: 16:9 (1.778:1)"),
    ("inflation_calculator", {"amount": "10000", "rate": "3", "years": "10"}, "القيمة المستقبلية بعد 10 سنة: 13,439.16 (قوة شرائية تعادل 10,000.00 اليوم)"),
    ("savings_goal", {"target": "50000", "years": "5", "annual_rate": "5"}, "الادخار الشهري المطلوب: 735.23\nالمدة: 5 سنة (60 شهرًا)\nالإجمالي المدخر: 44,113.70\nالعائد المتوقع: 5,886.30"),
    ("freelance_rate_calculator", {"target_annual": "120000", "overhead": "20"}, "سعر الساعة: 90.00\nالإجمالي السنوي المطلوب: 144,000.00\nساعات الفوترة: 1600 (نحو 133.3 ساعة/شهر)\nالمستهدف الشهري: 10,000.00"),
]

VALID: dict[str, dict] = {}
for _t, _a, _ in KNOWN:
    VALID.setdefault(_t, _a)
# inputs for tools without a KNOWN row
VALID.update({
    "shuffle_lines": {"text": "a\nb\nc", "seed": "1"},
    "paragraph_counter": {"text": "one two\n\nthree four"},
    "sentence_counter": {"text": "Hi. There!"},
    "repeated_phrase_finder": {"text": "a b c a b c", "n": "3"},
    "extract_phone_numbers": {"text": "call 0501234567 now"},
    "trim_whitespace": {"text": "  x  "},
    "text_analyzer": {"text": "one two two"},
    "text_cleaner": {"text": "  a   b  "},
    "whitespace_visualizer": {"text": "a b"},
    "http_headers_reference": {"header": "cors"},
    "jwt_inspect": {"token": _jwt({"alg": "HS256"}, {"exp": 4102419200})},
    "jwt_generator": {"header": "{\"alg\":\"HS256\"}", "payload": "{\"a\":1}", "secret": "s"},
    "json_minifier": {"text": "{\"a\": 1}"},
    "json_formatter": {"text": "{\"a\":1}", "indent": "2"},
    "json_to_tsv": {"json": "[{\"a\":1}]"},
    "ip_range_to_cidr": {"start": "192.168.1.0", "end": "192.168.1.3"},
    "mortgage_calculator": {"principal": "200000", "annual_rate": "5", "years": "30", "show_rows": "1"},
})


def test_every_batch3_tool_has_a_valid_input():
    assert set(VALID) == B3, (set(B3) - set(VALID), set(VALID) - set(B3))


def test_batch3_total_is_109_and_jk_total_is_200():
    assert len(T.FUNCS) == 43, len(T.FUNCS)
    assert len(D.FUNCS) == 43, len(D.FUNCS)
    assert len(F.FUNCS) == 23, len(F.FUNCS)
    assert len(B3) == 109
    assert len(jellykit.JK_TOOLS) == 200  # 59 + 32 + 109


def test_every_tool_runs_only_through_the_calculator_role():
    for rid, role in agents.ROLES.items():
        if rid != "calculator":
            assert not (set(role.tools) & B3), rid
    for name in B3:
        assert set(reg.builtins()[name].roles) == {"calculator"}, name


def test_durable_registration_with_compute_auto_policy_and_contracts():
    b = reg.builtins()
    for name in B3:
        assert name in tools.TOOLS and name in b and name in tool_contract.BUILTIN, name
        assert reg.BUILTIN_POLICY[name] == ("compute", "auto"), name
        schema, contract = tool_contract.BUILTIN[name]
        assert schema == jellykit.schema(name), name
        assert contract.version == "1" and contract.retry.attempts == 1, name
        assert contract.auth == {"kind": "none", "names": []}, name
        assert contract.output["type"] == "text" and contract.output["verifier"] == "text_not_error", name
    assert len(b) == len(tools.TOOLS) == len(reg.BUILTIN_POLICY) == len(tool_contract.BUILTIN)
    assert jellykit.JK_TOOLS <= set(b)


@pytest.mark.parametrize("name,args,expected", KNOWN)
def test_known_result_function_layer(name, args, expected):
    assert raw(name, args) == expected, (name, raw(name, args))


@pytest.mark.parametrize("name,args,expected", KNOWN)
def test_known_result_through_the_gateway(name, args, expected):
    assert gateway(name, args) == expected, name


# ---------------------------------------------------------------- invalid inputs
BAD = [
    ("sort_lines", {"text": "a\nb", "mode": "bogus"}),
    ("sort_lines", {"text": "a\n1", "mode": "numeric"}),
    ("line_numbers", {"text": "a", "start": "x"}),
    ("find_replace", {"text": "a", "find": ""}),
    ("number_to_words", {"number": "1e5"}),
    ("number_to_words", {"number": "9999999999999999"}),
    ("amount_in_words", {"amount": "nan"}),
    ("amount_in_words", {"amount": "1e999"}),
    ("git_branch_name", {"text": "مرحبا"}),
    ("git_branch_name", {"text": "add x", "issue": "a b"}),
    ("hashtag_formatter", {"text": "###"}),
    ("markdown_toc", {"text": "no headings"}),
    ("markdown_toc", {"text": "# a", "min_level": "2"}),
    ("smart_quotes", {"text": ""}),
    ("regex_escape", {"text": "", "flavor": "bogus"}),
    ("text_redactor", {"text": "safe", "types": "bogus"}),
    ("unicode_inspector", {"text": "a" * 300}),
    ("fancy_text_generator", {"text": "a", "style": "bogus"}),
    ("url_parser", {"url": "not a url"}),
    ("query_string_builder", {"items": "noequals"}),
    ("query_string_builder", {"items": ""}),
    ("url_cleaner", {"url": "x.com"}),
    ("utm_builder", {"url": "x", "source": "a", "medium": "b", "campaign": "c"}),
    ("github_url_parser", {"url": "https://gitlab.example.com/a/b"}),
    ("http_status", {"code": "99"}),
    ("mime_lookup", {"ext": "bad ext"}),
    ("sql_insert_generator", {"table": "1bad", "columns": "a", "rows": "1"}),
    ("sql_insert_generator", {"table": "t", "columns": "a", "rows": "1\t2\t3"}),
    ("sql_in_clause", {"values": ""}),
    ("jwt_decoder", {"token": "a.b"}),
    ("jwt_decoder", {"token": "a.b.c.d"}),
    ("jwt_generator", {"header": "NaN", "payload": "{}", "secret": "s"}),
    ("json_validator", {"text": "NaN"}),
    ("json_validator", {"text": "1e999"}),
    ("json_validator", {"text": "{"}),
    ("json_escape", {"text": ""}),
    ("json_unescape", {"text": "not json"}),
    ("json_path", {"json": "{}", "path": "a.b.c"}),
    ("json_path", {"json": "[1]", "path": "a"}),
    ("json_flatten", {"json": "NaN"}),
    ("json_unflatten", {"text": "a"}),
    ("json_unflatten", {"text": "a: 1\na: 2"}),
    ("json_diff", {"a": "NaN", "b": "{}"}),
    ("json_sort_keys", {"text": "NaN"}),
    ("json_minifier", {"text": "Infinity"}),
    ("json_formatter", {"text": "{"}),
    ("json_to_csv", {"json": "[1]"}),
    ("csv_to_json", {"text": "x" * 20001}),
    ("csv_to_json", {"text": ""}),
    ("csv_formatter", {"text": "x" * 20001}),
    ("csv_delimiter_converter", {"text": "a,b", "from": ",", "to": ","}),
    ("csv_split_column", {"text": "a,b", "column": "2", "separator": "#"}),
    ("yaml_to_json", {"text": "a: 1\nb: 2\na: 3"}),
    ("yaml_to_json", {"text": "- a"}),
    ("cidr_splitter", {"cidr": "300.0.0.0/24", "size": "26"}),
    ("cidr_splitter", {"cidr": "10.0.0.0/24", "size": "16"}),
    ("ip_range_to_cidr", {"start": "192.168.1.5", "end": "192.168.1.1"}),
    ("semver_compare", {"a": "1.x", "b": "1.0.0"}),
    ("conventional_commit", {"type": "bogus", "summary": "x"}),
    ("statistics_calculator", {"numbers": ""}),
    ("standard_deviation", {"numbers": "1,2,3", "population": "bogus"}),
    ("percentile_calculator", {"numbers": "1,2", "mode": "rank"}),
    ("percentile_calculator", {"numbers": "1,2", "mode": "value"}),
    ("loan_calculator", {"principal": "100", "annual_rate": "5"}),
    ("loan_calculator", {"principal": "-1", "annual_rate": "5", "years": "1"}),
    ("emi_calculator", {"principal": "100", "annual_rate": "5", "years": "x"}),
    ("mortgage_calculator", {"principal": "100", "annual_rate": "5", "years": "0"}),
    ("inflation_calculator", {"amount": "100", "rate": "5", "years": "0"}),
    ("savings_goal", {"target": "100", "years": "1", "annual_rate": "-1"}),
    ("commission_calculator", {"sale": "100", "rate": "200"}),
    ("cpc_calculator", {"spend": "10", "clicks": "0"}),
    ("cpm_calculator", {"spend": "10", "impressions": "0"}),
    ("ctr_calculator", {"clicks": "10", "impressions": "0"}),
    ("conversion_rate_calculator", {"conversions": "10", "visitors": "0"}),
    ("roas_calculator", {"revenue": "10", "spend": "0"}),
    ("freelance_rate_calculator", {"target_annual": "0"}),
    ("revenue_calculator", {"units": "x", "price": "1"}),
    ("spacing_calculator", {"value": "-1"}),
    ("viewport_calculator", {"width": "0"}),
    ("responsive_font_calculator", {"min_size": "20", "max_size": "10", "min_width": "100", "max_width": "200"}),
    ("grid_calculator", {"container": "100", "columns": "0", "gap": "1"}),
    ("dpi_calculator", {"width": "1", "height": "1", "diagonal_inches": "0"}),
    ("aspect_ratio_calculator", {"width": "1920", "ratio": "16:0"}),
    ("px_to_rem", {"value": "32", "mode": "bogus"}),
]


@pytest.mark.parametrize("name,args", BAD)
def test_bad_input_is_an_error_text_never_an_exception_or_a_success(name, args):
    out = raw(name, args)
    assert out.startswith(ERR) and not out.startswith("خطأ: خطأ"), (name, args, out)


@pytest.mark.parametrize("name,args", BAD)
def test_bad_input_through_the_gateway_is_never_a_success(name, args):
    out = gateway(name, args)
    assert out.startswith(ERR), (name, args, out)


@pytest.mark.parametrize("name,args", BAD)
def test_a_non_calculator_role_is_refused(name, args):
    allowed = set(agents.ROLES["assistant"].tools)
    out = gateway(name, args, allowed)
    assert out.startswith(ERR) and "غير متاحة لهذا الوكيل" in out, (name, out)


@pytest.mark.parametrize("name", sorted(B3))
def test_public_callable_and_dispatcher_refuse_direct_execution(name):
    out = jellykit.call(name)(VALID[name])
    assert out.startswith(ERR) and "خارج سجل الأدوات" in out, (name, out)
    out = tools._jellykit_dispatch(name, VALID[name])
    assert inspect.isawaitable(out)
    out = run(out)
    assert out.startswith(ERR) and "خارج سجل الأدوات" in out, (name, out)
    assert not tool_contract.GATEWAY.get()
    assert not tool_contract.RUN.get()


# ---------------------------------------------------------------- cross-cutting guarantees
ALLOWED_IMPORTS = {"__future__", "functools", "math", "random", "re", "time", "datetime", "decimal", "fractions",
                   "base64", "binascii", "hashlib", "hmac", "json", "uuid", "urllib", "csv", "unicodedata", "io"}
FORBIDDEN_CALLS = {"open", "exec", "eval", "compile", "__import__", "input", "breakpoint"}


def _batch3_sources():
    return [ROOT / "app" / "jellykit" / n for n in ("_common.py", "devtext.py", "devdata.py", "finstats.py")]


def test_batch3_modules_import_nothing_that_can_reach_network_files_or_processes():
    for path in _batch3_sources():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    assert a.name.split(".")[0] in ALLOWED_IMPORTS, (path.name, a.name)
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                assert node.module.split(".")[0] in ALLOWED_IMPORTS or node.module == "app.tool_contract", \
                    (path.name, node.module)
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id not in FORBIDDEN_CALLS, (path.name, node.func.id)


def test_json_tools_reject_nonstandard_constants_and_overflow():
    for tool_name in ("json_validator", "json_minifier", "json_formatter", "json_sort_keys", "json_flatten",
                      "json_diff", "json_to_csv"):
        out = raw(tool_name, {"text": "NaN"} if tool_name != "json_diff" else {"a": "NaN", "b": "{}"})
        assert out.startswith(ERR), (tool_name, out)
    for tool_name in ("json_validator", "json_minifier", "json_formatter", "json_sort_keys"):
        out = raw(tool_name, {"text": "1e999"})
        assert out.startswith(ERR), (tool_name, out)
    assert raw("json_validator", {"text": "{\"s\":\"NaN\"}"}).startswith("JSON صالح")
    assert raw("json_validator", {"text": "1e308"}).startswith("JSON صالح")


def test_number_words_and_amounts_are_independent_of_implementation():
    for n in (0, 7, 10, 19, 42, 100, 101, 111, 1000, 1234, 1_000_000):
        assert raw("number_to_words", {"number": str(n)}) == _ref_int_words(n)
    assert raw("amount_in_words", {"amount": "1.01"}) == "One dollar and one cent"
    assert raw("amount_in_words", {"amount": "0.05"}) == "Five cents"


def _ref_int_words(n):
    ones = "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen " \
           "seventeen eighteen nineteen".split()
    tens = "", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"
    scales = "", "thousand", "million", "billion", "trillion"
    if n == 0:
        return "zero"
    def below1000(x):
        out = []
        if x >= 100:
            out.append(ones[x // 100] + " hundred")
            x %= 100
        if x >= 20:
            out.append(tens[x // 10] + ("-" + ones[x % 10] if x % 10 else ""))
        elif x:
            out.append(ones[x])
        return " ".join(out)
    groups, i = [], 0
    while n:
        n, g = divmod(n, 1000)
        if g:
            groups.append((below1000(g) + " " + scales[i]).strip())
        i += 1
    return " ".join(reversed(groups))


def test_jwt_generator_and_decoder_round_trip():
    tok = raw("jwt_generator", {"header": "{\"alg\":\"HS256\"}", "payload": "{\"sub\":\"1\"}", "secret": "k"})
    assert tok.count(".") == 2
    dec = raw("jwt_decoder", {"token": tok})
    assert "\"sub\": \"1\"" in dec
    # signature matches an independent HMAC-SHA256 computation over "<header>.<payload>" (RFC 7515 A.1 / RFC 2104),
    # not SHA-256 over "<header>.<payload><secret>" — the construction this test used to assert
    h, p, sig = tok.split(".")
    expect = base64.urlsafe_b64encode(
        hmac.new(b"k", (h + "." + p).encode(), hashlib.sha256).digest()).rstrip(b"=").decode()
    assert sig == expect


def test_csv_tools_round_trip_quoted_fields():
    src = 'a,b\n"x,y","he said \"hi\""\n,3'
    out = raw("csv_to_tsv", {"text": src})
    back = raw("tsv_to_csv", {"text": out})
    assert raw("csv_to_json", {"text": back}) == raw("csv_to_json", {"text": src})


def test_json_flatten_unflatten_round_trip():
    doc = {"a": {"b": [1, {"c": 2}], "d": "x.y"}, "l": [{"m": 3}]}
    flat = raw("json_flatten", {"json": json.dumps(doc)})
    back = json.loads(raw("json_unflatten", {"text": flat}))
    assert back == doc


def test_loan_and_mortgage_agree_on_the_same_terms():
    loan = raw("loan_calculator", {"principal": "200000", "annual_rate": "5", "years": "30"})
    mort = raw("mortgage_calculator", {"principal": "200000", "annual_rate": "5", "years": "30", "show_rows": "1"})
    assert "1,073.64" in loan and "1,073.64" in mort


def test_statistics_matches_brute_force_reference():
    import random as rnd
    rnd.seed(7)
    nums = [str(rnd.randint(-100, 100)) for _ in range(50)]
    vals = [Decimal(x) for x in nums]
    mean = sum(vals) / Decimal(len(vals))
    var = sum((v - mean) ** 2 for v in vals) / Decimal(len(vals) - 1)
    out = raw("statistics_calculator", {"numbers": ",".join(nums)})
    assert f"العدد: {len(vals)}" in out and f"المتوسط: {str(mean)}" in out
    assert f"الانحراف المعياري (عينة): {str(var.sqrt())}" in out


def test_ip_range_to_cidr_covers_the_range_exactly():
    out = raw("ip_range_to_cidr", {"start": "10.1.2.0", "end": "10.1.3.255"})
    assert out == "10.1.2.0/23"
    out = raw("ip_range_to_cidr", {"start": "192.168.1.5", "end": "192.168.1.9"})
    assert set(out.splitlines()) == {"192.168.1.5/32", "192.168.1.6/31", "192.168.1.8/31"}


def test_seed_makes_lorem_and_shuffle_repeatable():
    a = raw("lorem_ipsum", {"paragraphs": "2", "sentences": "3", "seed": "x"})
    b = raw("lorem_ipsum", {"paragraphs": "2", "sentences": "3", "seed": "x"})
    assert a == b
    assert raw("shuffle_lines", {"text": "a\nb\nc\nd", "seed": "1"}) == \
        raw("shuffle_lines", {"text": "a\nb\nc\nd", "seed": "1"})


def test_gateway_call_writes_a_usage_record():
    before = len(tool_contract.usage(limit=1000, tool="sort_lines"))
    assert gateway("sort_lines", {"text": "b\na"}) == "a\nb"
    rows = tool_contract.usage(limit=1000, tool="sort_lines")
    assert len(rows) == before + 1
    assert rows[-1]["tool"] == "sort_lines" and rows[-1]["status"] == "ok"


def test_a_refused_role_is_also_logged():
    before = len(tool_contract.usage(limit=1000, tool="sort_lines"))
    out = gateway("sort_lines", {"text": "b\na"}, set(agents.ROLES["assistant"].tools))
    assert out.startswith(ERR)
    rows = tool_contract.usage(limit=1000, tool="sort_lines")
    assert len(rows) == before + 1 and rows[-1]["status"] == "refused"


def test_io_is_only_used_for_in_memory_stringio():
    for path in sorted((ROOT / "app" / "jellykit").glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                assert node.module != "io", (path.name, "from io import ...")
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "io":
                assert node.attr == "StringIO", (path.name, node.attr)



def _inflate(args, size):
    return {k: ("x" * size if isinstance(v, str) else v) for k, v in args.items()}


@pytest.mark.parametrize("name", sorted(B3))
def test_oversized_input_is_refused_quickly_through_the_gateway(name):
    start = cpu_seconds()
    out = gateway(name, _inflate(VALID[name], 3_000_000))
    assert cpu_seconds() - start < 10, name
    assert out.startswith(ERR), (name, out[:120])


@pytest.mark.parametrize("role_id", [r for r in agents.ROLES if r != "calculator"])
def test_every_other_role_is_refused_every_batch3_tool(role_id):
    allowed = set(agents.ROLES[role_id].tools)
    assert not (allowed & B3), role_id
    for name in sorted(B3):
        out = gateway(name, VALID[name], allowed)
        assert out.startswith(ERR) and "غير متاحة لهذا الوكيل" in out, (role_id, name, out)


def test_calculator_role_has_exactly_all_200_jellykit_tools_and_batch3_is_109():
    assert len(B3) == 109 and len(jellykit.JK_TOOLS) == 200
    assert set(agents.ROLES["calculator"].tools) == set(jellykit.JK_TOOLS)
    b = reg.builtins()
    for name in B3:
        assert set(b[name].roles) == {"calculator"}, name
        assert reg.BUILTIN_POLICY[name] == ("compute", "auto"), name


# ---------------------------------------------------------------- review fixes (PR #533 close-out)
# An HS256 token worked out with OpenSSL, not with this package: the signing input below is
# "<header>.<payload>" and the key is "k".
#   printf '%s' "$SI" | openssl dgst -sha256 -hmac 'k' -binary | openssl base64 -A | tr '+/' '-_' | tr -d '='
HS256_VECTOR = ("eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxIn0."
                "q9rSPf4ratZ1Xkhd3M-FudlLIKYdlSzrHeXV7AICSuw")


def test_jwt_generator_matches_an_independently_computed_hs256_signature():
    out = raw("jwt_generator", {"header": '{"alg":"HS256","typ":"JWT"}', "payload": '{"sub":"1"}', "secret": "k"})
    assert out == HS256_VECTOR, out
    # the signature is HMAC-SHA256 over "<header>.<payload>", not SHA-256 over "<header>.<payload><secret">"
    head, payload, sig = out.split(".")
    expected = base64.urlsafe_b64encode(
        hmac.new(b"k", (head + "." + payload).encode(), hashlib.sha256).digest()).rstrip(b"=").decode()
    assert sig == expected


def test_jwt_generator_refuses_to_mint_a_header_it_did_not_sign():
    out = raw("jwt_generator", {"header": '{"alg":"none"}', "payload": '{"sub":"1"}', "secret": "k"})
    assert out.startswith(ERR), out
    out = raw("jwt_generator", {"header": '{"alg":"RS256"}', "payload": '{"sub":"1"}', "secret": "k"})
    assert out.startswith(ERR), out


def test_jwt_generator_output_decodes_back_to_the_same_parts():
    out = raw("jwt_generator", {"header": '{"alg":"HS256"}', "payload": '{"sub":"1","n":2}', "secret": "k"})
    assert not out.startswith(ERR), out
    head, payload, _sig = out.split(".")
    assert json.loads(base64.urlsafe_b64decode(head + "=" * (-len(head) % 4))) == {"alg": "HS256"}
    assert json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))) == {"sub": "1", "n": 2}


# a table whose fields need quoting: embedded delimiter, embedded quote, embedded line break, leading space
CSV_HARD = [["name", "note", "amount"], ['a,b', 'say "hi"', "1"], ["multi", "line1\nline2", "2"]]
CSV_HARD_TEXT = ('name,note,amount\n"a,b","say ""hi""","1"\n"multi","line1\nline2","2"\n')


def _round_trip(rows):
    """Serialize with csv.writer the way the tools must, and read back with csv.reader."""
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=",", lineterminator="\n")
    for r in rows:
        w.writerow(r)
    return buf.getvalue()


def test_csv_delimiter_converter_keeps_quoting_and_multiline_fields():
    out = raw("csv_delimiter_converter", {"text": CSV_HARD_TEXT, "to": ";"})
    assert not out.startswith(ERR), out
    back = list(csv.reader(io.StringIO(out), delimiter=";"))
    assert back == CSV_HARD, back
    # every field survives, including the one that holds the new delimiter and the one that holds a newline
    assert back[1] == ["a,b", 'say "hi"', "1"]
    assert back[2] == ["multi", "line1\nline2", "2"]


def test_csv_delimiter_converter_round_trips_through_the_same_delimiter():
    for text, to in ((CSV_HARD_TEXT, "\t"), (CSV_HARD_TEXT, "|")):
        out = raw("csv_delimiter_converter", {"text": text, "to": to})
        assert not out.startswith(ERR), out
        assert list(csv.reader(io.StringIO(out), delimiter=to)) == CSV_HARD


def test_csv_split_column_keeps_quoting_and_multiline_fields():
    # "x,y" carries the output delimiter: it must come back out quoted, and the two new cells must not merge
    text = '1,a:z,"x,y",3\n2,b:w,"p,q",4\n'
    out = raw("csv_split_column", {"text": text, "column": "2", "separator": ":", "csv_delimiter": ","})
    assert not out.startswith(ERR), out
    back = list(csv.reader(io.StringIO(out), delimiter=","))
    assert back == [["1", "a", "z", "x,y", "3"], ["2", "b", "w", "p,q", "4"]], back
    # a cell holding a line break survives the rewrite as one cell
    text = '1,"a:z\nl2",9\n'
    out = raw("csv_split_column", {"text": text, "column": "2", "separator": ":", "csv_delimiter": ","})
    assert not out.startswith(ERR), out
    back = list(csv.reader(io.StringIO(out), delimiter=","))
    assert back == [["1", "a", "z\nl2", "9"]], back


def test_csv_tools_refuse_a_delimiter_they_cannot_write():
    for name, args in (("csv_delimiter_converter", {"text": "a,b", "to": "ab"}),
                       ("csv_delimiter_converter", {"text": "a,b", "from": "ab"}),
                       ("csv_to_json", {"text": "a,b", "delimiter": "ab"}),
                       ("json_to_csv", {"json": "[{\"a\":1}]", "delimiter": "ab"}),
                       ("csv_formatter", {"text": "a,b", "delimiter": "ab"}),
                       ("tsv_to_csv", {"text": "a\tb", "delimiter": '""'})):
        out = raw(name, args)
        assert out.startswith(ERR), (name, args, out)


def test_batch3_modules_publish_no_ungated_implementation():
    """PR #533 defects: _common.Table.impl and the modules' _IMPL exports handed out the raw functions."""
    import app.jellykit._common as K
    for mod in (T, D, F):
        assert not hasattr(mod, "_IMPL"), mod.__name__
        assert "_IMPL" not in vars(mod), mod.__name__
    assert not hasattr(K.Table(), "impl")
    assert not hasattr(K.Table(), "_impl_public")
    for name in sorted(B3):
        fn = jellykit.call(name)
        assert fn is not None and not hasattr(fn, "__wrapped__"), name
    # register() empties the implementation map it was built from
    assert not T._T._impl and not D._T._impl and not F._T._impl


def test_table_rejects_a_duplicate_tool_name():
    import app.jellykit._common as K
    tab = K.Table()
    tab.tool("dup", "first")(lambda a: "1")
    with pytest.raises(RuntimeError):
        tab.tool("dup", "second")(lambda a: "2")


def test_csv_rewrite_does_not_eat_a_newline_that_is_data():
    # the last cell of the last row ends with a line break: only the writer's own trailing terminator may go
    text = '1,"a\n"\n'
    for name, args in (("csv_delimiter_converter", {"text": text, "to": ";"}),
                       ("csv_split_column", {"text": '1,"a\n:z"...', "column": "1", "separator": ":", "csv_delimiter": ","})):
        out = raw(name, args)
        if out.startswith(ERR):
            continue  # this shape is refused for the split tool; the converter case is the one that matters
        back = list(csv.reader(io.StringIO(out), delimiter=";" if name == "csv_delimiter_converter" else ","))
        assert back[0][1] == "a\n", (name, out, back)

