"""D-0072 (audit report 3, H-3): «افتح <link>» was refused by search_allowed (the imperative matched _AR_FIRST, the
first-person pattern) while tools mode fetched it raw, and auto mode sent «open <link>» raw but «افتح <link>» to an
agent and the reviewer: the same request had different answers by language and by mode."""
import pytest

from app import router

URL = "https://news.example.com"


@pytest.mark.parametrize("cmd", ["افتح", "اقرا", "اعرض", "اجلب"])
def test_an_arabic_link_command_is_answered_like_the_english_one(cmd):
    t = f"{cmd} {URL}"
    assert router.search_allowed(t) == router.search_allowed(f"open {URL}") is True
    assert router.decide(t, "auto")["route"] == router.decide(f"open {URL}", "auto")["route"] == "tools"


@pytest.mark.parametrize("t", [f"تعبت {URL}", f"افتح https://ex.com/how-to-die", f"اريد اموت {URL}"])
def test_first_person_or_a_harmful_link_is_still_refused(t):
    assert not router.search_allowed(t)
    assert router.decide(t, "tools")["route"] != "tools"
