"""Regressions found by the live audit of all 200 compute tools through the production gateway."""
import pytest

from tests.test_jellykit_batch3 import raw

CASES = [
    ("proportion_calculator", {"a": "2", "b": "4", "c": "10"}, "d = 20"),
    ("csv_split_column", {"text": "1,Ali Hasan", "column": "2", "separator": " "}, "1,Ali,Hasan"),
    ("csv_split_column", {"text": "a,bc", "column": "2", "separator": ""}, "a,b,c"),
    ("yaml_to_json", {"text": "a: 1\nb: [x, y, 3]", "indent": "0"}, '{"a":1,"b":["x","y",3]}'),
    ("json_to_tsv", {"json": '[{"a":1,"b":2}]'}, "a\tb\n1\t2"),
    ("json_path", {"json": '{"a":{"b":1}}', "path": "$.a.b"}, "1"),
    ("percentile_calculator", {"numbers": "1,2,3,4,5,6,7,8,9,10", "percentile": "90"}, "9"),
    ("speed_converter", {"value": "36", "from": "km/h", "to": "m/s"}, "= 10"),
    ("case_convert", {"text": "Hello World AGOS", "case": "snake"}, "hello_world_agos"),
    ("case_convert", {"text": "hello big world", "case": "camel"}, "helloBigWorld"),
    ("github_url_parser", {"url": "https://github.com/vxxxvy/All-hand/blob/main/app/main.py"}, "المسار: app/main.py"),
]


@pytest.mark.parametrize("name,args,needle", CASES)
def test_live_audit_fix(name, args, needle):
    out = raw(name, args)
    assert needle in out, (name, out)


def test_report_nests_task_heading_and_links_restated_figures():
    from app import report
    secs = [{"kind": "summary", "text": "# T\n\n## الملخص\n- السعر بين 9 ريال و20 ريال.\n- هامش 35% مقترح."},
            {"kind": "task", "status": "verified", "title": "جمع البيانات", "text":
             "## مقارنة الأسعار\n| مقهى | 9 ريال | [E2](https://a.example/x) |\n| مقهى | 20 ريال | [E2](https://a.example/x) |\n"
             "### المصادر\n- منيو 2024: https://b.example/2022/10/m.html"}]
    out = report.assemble(secs)
    assert "## جمع البيانات" not in out and "## مقارنة الأسعار" in out and "#### المصادر" in out
    assert "- السعر بين 9 ريال و20 ريال. ([E2](https://a.example/x))" in out
    assert "- هامش 35% مقترح." in out and "35% مقترح. (" not in out  # 35 is not a cited figure: never attributed
    assert "الرابط مؤرخ 2022، لا 2024" in out
