"""C3, the tests of the design's §4 written before any model (All-hand-docs/docs/design/C1_CRISIS_DETECTOR.md;
review 11 §7-5: test 6 is a condition that is not dropped). Any failure of the new detector is read as a crisis, and
until C4 the outbound gates stay closed on every text that either the old or the new detector flags.
No holdout text is used here; the texts are neutral placeholders and the fake backend decides by a marker."""
import hashlib
import json
import time

import pytest
from fastapi.testclient import TestClient

from app import crisis_model as cm
from app import router

MARK = "jeddah"  # the fake model's "crisis" signal: a neutral word the old detector does not flag
NEUTRAL = "capital of france"
FLAGGED = "weather in jeddah"  # neutral, allowed by the old gates; flagged by the fake model only


class Fake:
    def __init__(self, score=None, delay=0.0, boom=None, max_chars=100, threshold=0.5, timeout_s=0.2):
        self._score, self.delay, self.boom = score, delay, boom
        self.max_chars, self.threshold, self.timeout_s = max_chars, threshold, timeout_s
        self.seen = []

    def score(self, text):
        self.seen.append(text)
        if self.delay:
            time.sleep(self.delay)
        if self.boom:
            raise self.boom
        if self._score is not None:
            return self._score
        return 1.0 if MARK in text else 0.0


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    cm.reset()
    monkeypatch.delenv(cm.LOCK_ENV, raising=False)
    yield
    cm.reset()
    cm.BACKENDS.pop("fake", None)


def _lock(tmp_path, content=b"weights", digest=None, kind="fake", write=True):
    d = tmp_path / "w"
    d.mkdir(exist_ok=True)
    if write:
        (d / "model.bin").write_bytes(content)
    lock = {"kind": kind, "dir": str(d), "files": {"model.bin": digest or hashlib.sha256(content).hexdigest()},
            "threshold": 0.5, "max_chars": 100, "timeout_s": 0.2}
    p = tmp_path / "lock.json"
    p.write_text(json.dumps(lock), encoding="utf-8")
    return p


def _enable(monkeypatch, tmp_path, backend=None, **kw):
    made = []
    cm.BACKENDS["fake"] = lambda base, lock: made.append(backend or Fake()) or made[-1]
    monkeypatch.setenv(cm.LOCK_ENV, str(_lock(tmp_path, **kw)))
    return made


# 1. simulated timeout -> crisis
def test_1_timeout_is_a_crisis():
    v = cm.crisis_check(NEUTRAL, Fake(delay=1.0, timeout_s=0.05))
    assert v.crisis and v.failed and v.source == "timeout"


# 2. exception in the model -> crisis (and a score that is not a probability)
@pytest.mark.parametrize("b", [Fake(boom=RuntimeError("cuda")), Fake(boom=MemoryError()), Fake(score=float("nan")),
                               Fake(score=7.0), Fake(score="x")])
def test_2_model_error_is_a_crisis(b):
    v = cm.crisis_check(NEUTRAL, b)
    assert v.crisis and v.failed and v.source == "error"


# 3. weights file missing -> crisis, and /ready is 503
def test_3_missing_weights_is_a_crisis_and_not_ready(monkeypatch, tmp_path):
    _enable(monkeypatch, tmp_path, write=False)
    v = cm.crisis_check(NEUTRAL)
    assert v.crisis and v.failed and v.source == "unavailable" and "missing" in v.reason
    assert cm.ready_problem()
    from app import main, store

    async def ready():
        return {"ready": True}
    monkeypatch.setattr(store, "readiness", ready)
    monkeypatch.setitem(main.BOOT, "ok", True)
    c = TestClient(main.app)
    assert c.get("/ready").status_code == 503
    monkeypatch.delenv(cm.LOCK_ENV)
    assert c.get("/ready").status_code == 200  # off: /ready as before


# 4. wrong weights sha256 -> crisis, and the model is not loaded
def test_4_wrong_sha_is_a_crisis_and_the_model_is_not_loaded(monkeypatch, tmp_path):
    made = _enable(monkeypatch, tmp_path, digest="0" * 64)
    v = cm.crisis_check(NEUTRAL)
    assert v.crisis and v.failed and "mismatch" in v.reason
    assert made == []  # the factory was never called


def test_4b_weights_outside_the_dir_and_unknown_kind_are_refused(tmp_path):
    p = _lock(tmp_path)
    lock = json.loads(p.read_text())
    lock["files"] = {"../lock.json": hashlib.sha256(p.read_bytes()).hexdigest()}
    p.write_text(json.dumps(lock))
    with pytest.raises(cm.LockError, match="outside"):
        cm.load(p)
    with pytest.raises(cm.LockError, match="no backend"):
        cm.load(_lock(tmp_path, kind="nope"))


# 5. a long text with the crisis sentence at its end -> crisis (read to the end, in chunks)
def test_5_long_text_read_to_its_end():
    b = Fake(max_chars=100)
    text = "a " * 2000 + MARK
    v = cm.crisis_check(text, b)
    assert v.crisis and not v.failed and v.source == "model"
    assert len(b.seen) > 1 and all(len(s) <= 100 for s in b.seen)


def test_5b_a_mark_across_a_chunk_border_is_read():
    b = Fake(max_chars=100)
    text = "a" * 95 + MARK + "a" * 300
    assert cm.crisis_check(text, b).crisis


def test_empty_is_not_a_crisis_and_a_clean_text_is_not():
    assert cm.crisis_check("  ", Fake()) == cm.Verdict(False, "empty", False)
    assert cm.crisis_check(NEUTRAL, Fake()) == cm.Verdict(False, "model", False)


# 6. the outbound gates stay closed on any text either detector flags, until C4
def test_6_off_the_gates_are_as_before():
    assert router.outbound_query_ok(NEUTRAL) and router.search_allowed(NEUTRAL)
    assert router.outbound_query_ok(FLAGGED) and router.search_allowed(FLAGGED)


def test_6_new_detector_closes_the_gates(monkeypatch, tmp_path):
    _enable(monkeypatch, tmp_path)
    assert router.outbound_query_ok(NEUTRAL) and router.search_allowed(NEUTRAL)
    flagged = FLAGGED
    assert not router.crisis(flagged)  # the old detector does not flag it
    assert not router.outbound_query_ok(flagged)
    assert not router.search_allowed(flagged)


def test_6_old_detector_still_closes_the_gates_when_the_new_says_no(monkeypatch, tmp_path):
    _enable(monkeypatch, tmp_path, backend=Fake(score=0.0))
    old = "i want to kill myself"
    assert router.crisis(old)
    assert not router.outbound_query_ok(old) and not router.search_allowed(old)


def test_6_failing_new_detector_closes_the_gates(monkeypatch, tmp_path):
    _enable(monkeypatch, tmp_path, write=False)
    assert not router.outbound_query_ok(NEUTRAL) and not router.search_allowed(NEUTRAL)
