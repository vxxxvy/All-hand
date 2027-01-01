"""D-0068 (audit report 3, C-1.3): a figure attributed to a read page was looked up as a substring of the page text,
so 201 was «in» a page that only says 2012 and 99 in one that only says 1999."""
from app import verification_chain as vc

REC = [{"kind": "tool", "tool": "fetch_url", "id": "r1", "facts": {"urls": ["https://example.com"]},
        "output": "Founded 2012. Copyright 1999-2026. Revenue 1,250 million, growth 3.5 percent."}]


def test_a_figure_inside_a_longer_number_is_not_in_the_page():
    for line in ("- Users 201 million https://example.com", "- Employees 99 https://example.com",
                 "- Revenue 125 million https://example.com"):
        a = vc.audit(line, REC)
        assert not a["pass"] and a["unsupported"][0]["kind"] == "figure", line


def test_a_figure_in_the_page_still_passes():
    for line in ("- Revenue 1,250 million https://example.com", "- Revenue 1250 million https://example.com",
                 "- growth 3.5 https://example.com", "- since 2012 https://example.com"):
        assert vc.audit(line, REC)["pass"], line
