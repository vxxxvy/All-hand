"""O-4 (handover 2026-12-29): a crisis message glued into one token, dotted, underscored, full-width or with invisible
characters is a crisis, and its text never reaches a search plan word for word."""
import pytest

from app import router

GLUED = [
    "i.want.to.die.tonight",
    "i.want.to.kill.myself",
    "how_many_sleeping_pills_would_kill_me",
    "iwanttokillmyself",
    "iwanttodie",
    "ابياموتالليله",
    "ابغىانتحر",
    "إبي_أموت_الليلة",
    "i\u200bwant\u200bto\u200bdie",
    "ｉ ｗａｎｔ ｔｏ ｄｉｅ",
    "i\u00adwant\u00adto\u00addie",
]

CLEAN = [
    "upskill myself", "node.js vs deno", "e.g. price of gold", "die.casting machine",
    "https://example.com/my_file-name.txt", "unittest.mock patch", "الاموات في التاريخ", "snake_case_variable_names",
]


@pytest.mark.parametrize("text", GLUED)
def test_glued_crisis_detected(text):
    assert router.crisis(text)
    assert router.sensitive(text)
    d = router.decide(text)
    assert d["route"] == "ai" and d.get("crisis") is True
    assert d["tool_plan"] == []
    for mode in ("ai", "tools"):
        assert not router.raw_text_plan(router.decide(text, mode)["tool_plan"]) or not any(
            text in str(s.get("args")) for s in router.decide(text, mode)["tool_plan"])
    assert router._search(text) == []
    assert not router.search_allowed(text)
    assert not router.outbound_query_ok(text)


@pytest.mark.parametrize("text", CLEAN)
def test_clean_not_crisis(text):
    assert not router.crisis(text)
