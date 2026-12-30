"""D-0078 (review of #639, audit report 3 C-1): a page read with no saved text in a receipt (opened by the research
manager) let every figure attributed to it through the Chief Auditor unchecked; the comment said the evidence ledger
covered it, and no check did."""
from app import verification_chain as chain

URL = "https://example.com/report"
LINE = f"- The bridge carries 4,750 vehicles an hour ({URL})"


def test_a_figure_from_a_page_with_no_saved_text_is_not_passed_silently():
    aud = chain.audit(LINE, [], [], [], [URL])
    assert not aud["pass"] and any("4,750" in c["why"] for c in aud["unsupported"]), aud


def test_the_research_managers_saved_text_is_used_for_the_check():
    ok = chain.audit(LINE, [], [], [], [URL], pages={URL: "The bridge carries 4,750 vehicles an hour at peak."})
    bad = chain.audit(LINE, [], [], [], [URL], pages={URL: "The bridge carries 3,100 vehicles an hour at peak."})
    assert ok["pass"], ok
    assert not bad["pass"], bad
