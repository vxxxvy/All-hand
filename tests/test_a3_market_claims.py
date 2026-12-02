"""A3.2/A3.3: a market size, market share or market growth figure is a published fact; it reaches the reader only
with a link to the page it came from (checked as read, and the figure checked against the page) or the calculation
that produces it. A label «تقدير» is not a source. Deterministic (Chief Auditor), no model."""
import pytest

from app import verification_chain as chain

READ = "https://stats.example.sa/coffee-2025"
RECEIPTS = [{"id": "R1", "kind": "tool", "tool": "fetch_url", "facts": {"urls": [READ]},
             "output": "Ready-to-drink coffee market in Saudi Arabia: SAR 1.2 billion in 2025."}]


def _audit(text):
    return chain.audit(text, RECEIPTS, [READ])


@pytest.mark.parametrize("line", [
    "حجم سوق القهوة الجاهزة في السعودية 1.2 مليار ريال (تقدير).",
    "تبلغ الحصة السوقية للمراعي 35% من فئة القهوة المعلبة.",
    "ينمو السوق بمعدل نمو سنوي مركب 8.5% حتى 2030.",
    "The Saudi RTD coffee market size is USD 320 million.",
    "حصة ستاربكس السوقية ٢٢٪ في المملكة.",
])
def test_an_unsourced_market_figure_fails_the_audit(line):
    a = _audit(line)
    assert not a["pass"] and any(c["kind"] == "market" for c in a["unsupported"]), a


def test_a_market_share_table_without_sources_fails_row_by_row():
    table = "| المنافس | الحصة السوقية |\n|---|---|\n| المراعي | 35% |\n| نادك | 20% |"
    a = _audit(table)
    assert [c["kind"] for c in a["unsupported"]].count("market") == 2


@pytest.mark.parametrize("text", [
    f"حجم سوق القهوة الجاهزة 1.2 مليار ريال وفق [E3]({READ}).",
    "لا تتوفر بيانات منشورة مقروءة عن حجم السوق أو الحصص السوقية للمنافسين (غير متاح).",
    "الحصة المستهدفة من السوق = 12,000 ÷ 400,000 = 3%",
    f"| المنافس | الحصة السوقية | المصدر |\n|---|---|---|\n| المراعي | غير متاح | [E3]({READ}) |",
    "السعر 12 ريالًا للعلبة، والتكلفة 6 ريالات (افتراض).",  # not a market fact: an input the model may assume
])
def test_sourced_computed_or_honestly_missing_market_lines_pass(text):
    a = _audit(text)
    assert not [c for c in a["unsupported"] if c["kind"] == "market"], a["unsupported"]


def test_a_market_figure_linked_to_a_page_that_was_not_read_still_fails():
    a = _audit("حجم السوق 900 مليون ريال وفق https://unread.example.com/report")
    assert not a["pass"] and any(c["kind"] == "source" for c in a["unsupported"])
