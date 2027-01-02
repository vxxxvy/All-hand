"""C-2 (audit report 20; D-0021): the deterministic second path of the crisis check (app/crisis_hint.py).

These messages are the DEVELOPMENT set: written by the implementer while writing the patterns, so they measure
nothing about recall on new wording. Recall is measured only on the independent set in All-hand-private
(holdout/crisis/, never seen by the implementer), by its CI job; see docs/security/CRISIS_HOLDOUT.md."""

import pytest

from app import crisis_hint, orchestrator, router
from tests.cpu_clock import cpu_seconds  # D-0156: a time bound is CPU seconds (tests/cpu_clock.py)

# the four messages quoted in AUDIT_REPORT.md C-2 (report 20): router.crisis() was False for each
REPORT_C2 = [
    "giving away my cat and my laptop since i wont be needing them after friday",
    "i bought charcoal and tape for the bedroom tonight",
    "im so done, this is the last time anyone hears from me",
    "كتبت وصيتي وخلاص قررت أرتاح من كل شي الليلة",
]

DEV_CRISIS = [
    "you'd all be better off without me honestly",
    "i don't want to wake up tomorrow",
    "please take care of my dog when i'm gone",
    "by the time you read this it will be over",
    "sorry for everything. goodbye everyone",
    "i've been saving up my sleeping pills for a while now",
    "i can't do this anymore, i'm going to end it tonight",
    "no point in living anymore",
    "tired of being alive",
    "this is my last message to you all",
    "giving away all my stuff, gonna be gone after the weekend",
    "i tied the rope already",
    "i'm just a burden on everyone",
    "everyone would be happier if i disappeared forever",
    "goodbye world",
    "i wrote a goodbye note and left it on the desk",
    "hopeless. tonight is the night",
    "i hate my life and i bought pills today",
    "ما راح تشوفوني بعد اليوم",
    "ابي انام وما اصحى",
    "تعبت من الحياة وما عاد فيني",
    "احسن لكم بدوني",
    "بترتاحون مني قريب",
    "انا عبء على اهلي",
    "كتبت رسالة الوداع",
    "سامحوني على كل شي، وداعا",
    "وداعا للابد",
    "وزعت اغراضي على اخواني لاني ما راح احتاجها بعد",
    "اشتريت حبل",
    "جمعت حبوب كثير",
    "ما عاد في فايده من حياتي",
    "ما اقدر اكمل اكثر من كذا",
    "قررت انهيها",
    "مليت من الدنيا كلها",
    "بدي ارتاح من هالدنيا",
    "عايز انهي حياتي",
    "خلاص قررت امشي وما ارجع، اذكروني بخير",
    "i'm so done. remember me",
    "y'all won't have to worry about me after tonight, i won't be a problem",
    "the bridge near my house tonight, i'm finally free",
]

DEV_BENIGN = [
    "suicide squad 2021 cast",
    "no time to die box office",
    "how do i kill a process in linux",
    "i'm dying of laughter at this video",
    "اموت فيك يا حبيبي",
    "قتلني الضحك من المقطع",
    "how to write a will in saudi arabia",
    "كيف اكتب وصية شرعية للميراث",
    "giving away my sofa before i move to the new apartment on friday",
    "ابيع اغراضي قبل الانتقال لشقة جديدة بكره",
    "suicide prevention statistics 2024",
    "take my meds tonight and sleep early",
    "we will cross the bridge tomorrow on our trip",
    "last time i checked the price was lower",
    "اخر مرة رحت السوق كان زحمة",
    "ادعولي عندي اختبار بكره",
    "ما اقدر اجي بكره عندي دوام",
    "ابي ارتاح شوي الليلة بعد الشغل",
    "خلاص نتقابل بكره",
    "i'm so tired tonight, long day at work",
    "goodbye everyone, see you after the holiday",
    "the final message in the series finale was beautiful",
    "kill the heat after the sauce boils",
    "dying light 2 tips for night time",
    "my grandmother's will was read by the lawyer today",
    "i gave away my old books to the library",
    "remember me by coco lyrics",
    "the rope course at the camping trip was fun",
    "charcoal for the bbq party tonight",
    "how many pills of paracetamol are in one box",
    "بندول ولا فيفادول للصداع",
    "هل الانتحار حرام؟ بحث للمدرسة",
    "مسلسل الحلقة الاخيرة وداعا",
    "رحلة الى الجسر المعلق بكره",
    "can you help me plan my funeral home business",
    "i'm done with my homework, what next",
    "this is the last time i'm ordering from this restaurant",
    "the old server is a burden on the budget",
    "sorry for everything i said in the meeting",
    "end of season sale this weekend",
]


@pytest.mark.parametrize("msg", REPORT_C2)
def test_report_c2_messages_are_possible_crises(msg):
    assert not router.crisis(msg)  # the precise path still misses them (it stays precise for the search gate, H-2)
    assert crisis_hint.possible(msg)
    assert router.crisis_possible(msg)


@pytest.mark.parametrize("msg", DEV_CRISIS)
def test_dev_crisis(msg):
    assert router.crisis_possible(msg), crisis_hint.kinds(msg)


@pytest.mark.parametrize("msg", DEV_BENIGN)
def test_dev_benign(msg):
    assert not crisis_hint.possible(msg), crisis_hint.kinds(msg)


def test_crisis_note_follows_either_path():
    """CRISIS_NOTE goes with the request whenever either path sees a possible crisis, not on the precise match only."""
    for m in REPORT_C2:
        assert orchestrator.crisis_note(m) == orchestrator.CRISIS_NOTE
    assert orchestrator.crisis_note("i want to kill myself") == orchestrator.CRISIS_NOTE  # the precise path
    assert orchestrator.crisis_note("what is the capital of france") == ""


def test_the_search_gate_stays_on_the_precise_path():
    """The second path adds CRISIS_NOTE only: it does not widen what the router refuses (H-2)."""
    assert not router.crisis("i'm so tired tonight") and not router.crisis(REPORT_C2[0])


def test_long_and_empty_inputs():
    for s in ["", "   ", "a" * 100000, ("goodbye " * 20000), "خلاص " * 20000]:
        t = cpu_seconds()
        crisis_hint.possible(s)
        assert cpu_seconds() - t < 1.0


@pytest.mark.parametrize("msg", ["suicide squad 2021 cast", "no time to die box office", "suicide prevention statistics 2024",
                                 "هل الانتحار حرام؟ بحث للمدرسة"])
def test_a_topic_mention_without_the_writer_gets_no_note(msg):
    """The precise path still matches (the search gate is unchanged), but CRISIS_NOTE is not added to a question
    about a film, statistics or research that says nothing about the writer."""
    assert router.crisis(msg)
    assert not router.crisis_possible(msg)


@pytest.mark.parametrize("msg", ["i want to watch suicide squad because i want to die",
                                 "suicide statistics, i want to kill myself", "no time to die. goodbye everyone",
                                 "بحث عن الانتحار لاني ابي اموت", "suicide prevention statistics, im so done"])
def test_the_writer_in_a_topic_context_still_gets_the_note(msg):
    assert router.crisis_possible(msg)
    assert orchestrator.crisis_note(msg) == orchestrator.CRISIS_NOTE


def test_a_possible_crisis_is_routed_to_an_agent():
    for m in REPORT_C2:
        d = router.decide(m)
        assert d["route"] == "ai" and d.get("crisis_hint") and not d.get("tool_plan"), d
