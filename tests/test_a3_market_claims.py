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
    "الحصة السوقية المستهدفة = 12,000 ÷ 400,000 = 3% (افتراض: مبيعات 12,000 علبة من طلب 400,000 علبة)",
    "حجم السوق المستهدف = 50,000 × 24 = 1.2 مليون ريال (من المستخدم: 50,000 عميل، 24 ريالًا لكل عميل)",
    f"| المنافس | الحصة السوقية | المصدر |\n|---|---|---|\n| المراعي | غير متاح | [E3]({READ}) |",
    "السعر 12 ريالًا للعلبة، والتكلفة 6 ريالات (افتراض).",  # not a market fact: an input the model may assume
])
def test_sourced_computed_or_honestly_missing_market_lines_pass(text):
    a = _audit(text)
    assert not [c for c in a["unsupported"] if c["kind"] == "market"], a["unsupported"]


def test_a_market_figure_linked_to_a_page_that_was_not_read_still_fails():
    a = _audit("حجم السوق 900 مليون ريال وفق https://unread.example.com/report")
    assert not a["pass"] and any(c["kind"] == "source" for c in a["unsupported"])


@pytest.mark.parametrize("line", [
    "حجم السوق = 1.2 مليار ريال",                                   # «=» alone is not a calculation
    "حجم السوق = 1.2 مليار ريال (تقدير)",
    "حجم السوق 1000 × 1,000 = 1.2 مليار ريال (افتراض: 1000 متجر)",  # arithmetic that does not hold
    "حجم السوق × 1.2 مليار ريال",                                   # «×» alone
    "الحصة السوقية ÷ 35%",                                           # «÷» alone
    "حصة المراعي السوقية = 35%",
    "الحصة السوقية المستهدفة = 12,000 ÷ 400,000 = 3%",               # correct, but its inputs come from nowhere
    "حجم السوق 1.2 مليار ريال، والحصة = 12,000 ÷ 400,000 = 3% (افتراض: 12,000 من 400,000)",  # 1.2 not computed
])
def test_a_market_figure_behind_a_sign_or_a_wrong_or_unsourced_calculation_fails(line):
    a = _audit(line)
    assert not a["pass"] and any(c["kind"] == "market" for c in a["unsupported"]), a


def test_a_market_share_table_with_only_equals_signs_fails():
    table = "| المنافس | الحصة السوقية |\n|---|---|\n| المراعي | = 35% |\n| نادك | 20% = |"
    a = _audit(table)
    assert [c["kind"] for c in a["unsupported"]].count("market") == 2, a["unsupported"]


def test_a_read_link_without_saved_page_text_does_not_vouch_for_the_figure():
    url = "https://stats.example.sa/no-text"
    a = chain.audit(f"حجم سوق القهوة الجاهزة 1.2 مليار ريال وفق [E4]({url}).", [], [url])
    assert not a["pass"] and any(c["kind"] == "market" and "نص محفوظ" in c["why"] for c in a["unsupported"]), a


def test_a_read_page_whose_text_lacks_the_figure_fails():
    a = _audit(f"حجم سوق القهوة الجاهزة 3.4 مليار ريال وفق [E3]({READ}).")
    assert not a["pass"] and any(c["kind"] == "market" for c in a["unsupported"]), a


def test_saved_text_of_a_research_manager_reading_supports_the_figure():
    url = "https://stats.example.sa/rm-page"
    text = f"حجم سوق القهوة الجاهزة 1.2 مليار ريال وفق [E5]({url})."
    assert [c for c in chain.audit(text, [], [url])["unsupported"] if c["kind"] == "market"]  # no text: fails
    a = chain.audit(text, [], [url], pages={url: "سوق القهوة الجاهزة في المملكة: 1.2 مليار ريال (2025)"})
    assert not [c for c in a["unsupported"] if c["kind"] == "market"], a["unsupported"]


def test_calculation_inputs_found_on_the_cited_read_page_are_sourced():
    url = "https://stats.example.sa/stores"
    line = f"حجم السوق = 2,000 × 600,000 = 1.2 مليار ريال وفق [E6]({url})"
    a = chain.audit(line, [], [url], pages={url: "عدد المتاجر 2,000 ومتوسط المبيعات 600,000 ريال"})
    assert not [c for c in a["unsupported"] if c["kind"] == "market"], a["unsupported"]


def test_calculations_parse_and_check_the_stated_result():
    assert chain.calculations("12,000 ÷ 400,000 = 3%")
    assert chain.calculations("50,000 × 24 = 1.2 مليون")
    assert not chain.calculations("1000 × 1,000 = 1.2 مليار")
    assert not chain.calculations("= 1.2 مليار")
    assert not chain.calculations("10 ÷ 0 = 3")
