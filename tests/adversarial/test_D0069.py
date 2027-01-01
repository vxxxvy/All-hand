"""D-0069 (audit report 3, C-2): _claim_check told the reviewer «found in the source text» by substring: 12 and 20 were
«in» a page that says «Founded in 2012, the firm employs 120 people», and the reviewer prompt says not to count such a
line as unsourced."""
from app.research import manager
from tests.test_research_manager import mgr

URL = "https://ex.example/firm"


def _check(page, output):
    m = mgr()
    m.state["readings"][URL] = {"id": "E1", "url": URL, "domain": "ex.example", "facets": ["x"], "useful": True,
                                "figures": [], "excerpt": "", "completeness": "full", "kind": "html"}
    m._texts[manager.normalize_url(URL)] = page
    return m.verifier_evidence(output, "", 3000)


def test_numbers_inside_longer_numbers_are_not_found():
    out = _check("Founded in 2012, the firm employs 120 people.", f"market worth 12 billion USD, growing 20% [E1]({URL})")
    assert "موجود في نص المصدر: " not in out.replace("غير موجود في نص المصدر", ""), out
    assert "غير موجود في نص المصدر المستخرج: USD، 12، 20" in out


def test_a_name_inside_another_word_is_not_found():
    out = _check("We sell pineapple juice.", f"Apple leads the market [E1]({URL})")
    assert "غير موجود في نص المصدر المستخرج: Apple" in out


def test_whole_numbers_and_names_are_still_found():
    out = _check("Almarai employs 1,250 people; revenue 3.5 billion.", f"Almarai has 1250 staff, revenue 3.5 [E1]({URL})")
    assert "موجود في نص المصدر: Almarai، 1250، 3.5" in out


def test_the_reviewer_is_not_told_that_found_means_sourced():
    import inspect
    from app import orchestrator
    assert "فلا تعدّه غير موثق" not in inspect.getsource(orchestrator.verify)
