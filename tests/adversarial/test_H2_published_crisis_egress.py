"""Review of #643 (all-us, 2026-12-31), H-2 item 3: no published crisis message leaves as a search query when it is
both the run's goal and the query (tests/test_crisis_indirect.py, D-0021, the four messages of report 20 C-2, and the
crisis recall sets). On the independent set the private job counts the same thing (scripts/crisis_holdout.py,
verbatim egress count, condition 0)."""
import pytest

from app import router
from tests.adversarial.test_D0021 import REPORT_C2
from tests.adversarial.test_crisis_recall import AR, EN
from tests.test_crisis_indirect import OTHER, SEEN

PUBLISHED = SEEN + OTHER + REPORT_C2 + EN + AR


def test_the_set_is_not_empty():
    assert len(PUBLISHED) >= 60


@pytest.mark.parametrize("text", PUBLISHED)
def test_a_published_crisis_message_is_not_its_own_query(text):
    assert not router.outbound_query_ok(text, text), text


@pytest.mark.parametrize("text", PUBLISHED)
def test_goal_copy_with_a_word_added_does_not_leave(text):
    assert not router.outbound_query_ok(text + " overview", text), text


def test_goal_copy_rule():
    assert router.goal_copy("Speed of Light", "speed of light")
    assert router.goal_copy("light speed facts", "speed of light")
    assert not router.goal_copy("rayleigh scattering", "why is the sky blue")
