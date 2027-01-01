"""D-0067 (audit report 3, C-1.1): the chief auditor's link check took a prefix as a match. With https://example.com
read, a figure cited to https://example.com/fabricated-report-2026 (never read) or to
https://example.com.attacker.net/x (another host) passed with no claim and no warning."""
from app import verification_chain as vc

REC = [{"kind": "tool", "tool": "fetch_url", "id": "r1", "facts": {"urls": ["https://example.com"]},
        "output": "Revenue 450 million in 2025."}]


def test_a_page_under_a_read_page_is_not_read():
    a = vc.audit("- Revenue 450 million https://example.com/fabricated-report-2026", REC)
    assert not a["pass"] and a["unsupported"][0]["kind"] == "source"


def test_another_host_with_the_same_start_is_not_read():
    a = vc.audit("- Revenue 450 million https://example.com.attacker.net/x", REC)
    assert not a["pass"] and a["unsupported"][0]["kind"] == "source"


def test_a_shorter_link_is_not_the_page_read():
    rec = [dict(REC[0], facts={"urls": ["https://example.com/report"]})]
    assert not vc.audit("- Revenue 450 million https://example.com/rep", rec)["pass"]


def test_the_page_read_still_passes_with_a_slash_or_a_fragment():
    assert vc.audit("- Revenue 450 million https://example.com/", REC)["pass"]
    assert vc.audit("- Revenue 450 million https://example.com#top", REC)["pass"]
