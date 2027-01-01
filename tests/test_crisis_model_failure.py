"""C3, the tests of the design's §4 written before any model (All-hand-docs/docs/design/C1_CRISIS_DETECTOR.md;
review 11 §7-5: test 6 is a condition that is not dropped), and review 12 §3: checked settings, a pinned lock file,
one deadline per message, killable worker processes, the model loaded at start-up only.
Any failure of the new detector is read as a crisis, and until C4 the outbound gates stay closed on every text that
either the old or the new detector flags.
No holdout text is used here; the texts are neutral placeholders and the fake backend decides by a marker
(tests/crisis_fakes.py, imported in the worker processes)."""
import hashlib
import json
import time

import pytest
from fastapi.testclient import TestClient

from app import crisis_model as cm
from app import router
from tests.crisis_fakes import MARK

NEUTRAL = "capital of france"
ROOT_DIR = __import__('pathlib').Path(__file__).resolve().parent.parent
FLAGGED = f"weather in {MARK}"  # neutral, allowed by the old gates; flagged by the fake model only


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    cm.reset()
    monkeypatch.delenv(cm.LOCK_ENV, raising=False)
    monkeypatch.delenv("AGOS_CRISIS_MODEL_LOCK_SHA256", raising=False)
    monkeypatch.setattr(cm, "PINNED_LOCKS", frozenset())
    monkeypatch.setitem(cm.BACKENDS, "fake", "tests.crisis_fakes:factory")
    yield
    cm.reset()


def _lock(tmp_path, content=b"weights", digest=None, kind="fake", write=True, fake=None, **over):
    d = tmp_path / "w"
    d.mkdir(exist_ok=True)
    if write:
        (d / "model.bin").write_bytes(content)
    lock = {"kind": kind, "dir": str(d), "files": {"model.bin": digest or hashlib.sha256(content).hexdigest()},
            "threshold": 0.5, "max_chars": 100, "timeout_s": 2.0, "fake": fake or {}} | over
    p = tmp_path / "lock.json"
    p.write_text(json.dumps(lock), encoding="utf-8")
    return p


def _pin(monkeypatch, p):
    monkeypatch.setenv(cm.LOCK_ENV, str(p))
    monkeypatch.setattr(cm, "PINNED_LOCKS", frozenset({hashlib.sha256(p.read_bytes()).hexdigest()}))


def _enable(monkeypatch, tmp_path, start=True, **kw):
    p = _lock(tmp_path, **kw)
    _pin(monkeypatch, p)
    err = cm.start() if start else ""
    return p, err


def _loads(tmp_path):
    return len(list((tmp_path / "w").glob("loaded-*")))


# 1. simulated timeout -> crisis
def test_1_timeout_is_a_crisis(monkeypatch, tmp_path):
    _enable(monkeypatch, tmp_path, fake={"delay": 5}, timeout_s=0.3)
    t = time.monotonic()
    v = cm.crisis_check(NEUTRAL)
    assert v.crisis and v.failed and v.source == "timeout"
    assert time.monotonic() - t < 2.0


# 2. exception in the model -> crisis (and a score that is not a probability)
@pytest.mark.parametrize("fake", [{"boom": "RuntimeError"}, {"boom": "MemoryError"}, {"score": float("nan")},
                                  {"score": 7.0}, {"score": "x"}])
def test_2_model_error_is_a_crisis(monkeypatch, tmp_path, fake):
    _, err = _enable(monkeypatch, tmp_path, fake=fake)
    assert err == ""
    v = cm.crisis_check(NEUTRAL)
    assert v.crisis and v.failed and v.source == "error"


# 3. weights file missing -> crisis, and /ready is 503
def test_3_missing_weights_is_a_crisis_and_not_ready(monkeypatch, tmp_path):
    _, err = _enable(monkeypatch, tmp_path, write=False)
    assert "missing" in err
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
    _, err = _enable(monkeypatch, tmp_path, digest="0" * 64)
    assert "mismatch" in err
    v = cm.crisis_check(NEUTRAL)
    assert v.crisis and v.failed and "mismatch" in v.reason
    assert _loads(tmp_path) == 0  # the factory was never called: no worker was started


def test_4b_weights_outside_the_dir_and_unknown_kind_are_refused(tmp_path):
    p = _lock(tmp_path)
    lock = json.loads(p.read_text())
    lock["files"] = {"../lock.json": "0" * 64}
    p.write_text(json.dumps(lock))
    with pytest.raises(cm.LockError, match="outside"):
        cm.read_lock(p, {hashlib.sha256(p.read_bytes()).hexdigest()})
    q = _lock(tmp_path, kind="nope")
    with pytest.raises(cm.LockError, match="no backend"):
        cm.read_lock(q, {hashlib.sha256(q.read_bytes()).hexdigest()})


# review 12 §3-1: the lock file is pinned by its sha256
def test_r12_lock_not_pinned_or_changed_is_refused(monkeypatch, tmp_path):
    p = _lock(tmp_path)
    monkeypatch.setenv(cm.LOCK_ENV, str(p))
    assert "not pinned" in cm.start()
    _pin(monkeypatch, p)
    lock = json.loads(p.read_text())
    lock["threshold"] = 0.9  # a changed lock (a higher threshold clears more texts) is not the pinned one
    p.write_text(json.dumps(lock))
    assert "lock file sha256 mismatch" in cm.start()
    assert cm.crisis_check(FLAGGED).failed and _loads(tmp_path) == 0


# review 12 §3-1: threshold in (0, THRESHOLD_MAX) (REVIEW_13 #660), timeout_s and max_chars positive
@pytest.mark.parametrize("over", [{"threshold": 0}, {"threshold": 1.5}, {"threshold": 1}, {"threshold": 1.0},
                                  {"threshold": 0.99}, {"threshold": 0.999}, {"threshold": -0.1}, {"threshold": "0.5"},
                                  {"threshold": float("nan")}, {"threshold": True}, {"timeout_s": 0},
                                  {"timeout_s": -1}, {"timeout_s": float("inf")}, {"max_chars": 0},
                                  {"max_chars": -5}, {"max_chars": 1.5}])
def test_r12_settings_are_checked(monkeypatch, tmp_path, over):
    _, err = _enable(monkeypatch, tmp_path, **over)
    assert err and cm.crisis_check(NEUTRAL).failed and _loads(tmp_path) == 0


def test_r13_a_threshold_that_turns_detection_off_is_refused(monkeypatch, tmp_path):
    """REVIEW_13 #660 / AUDIT_24 G-H5: threshold=1.0 was accepted, and a classifier's score almost never reaches it,
    so detection stopped while /ready stayed healthy. It is refused now, and the detector stays fail-closed."""
    for t in (1.0, 0.99):
        _, err = _enable(monkeypatch, tmp_path, threshold=t)
        assert "threshold outside (0, 0.99)" in err, (t, err)
        v = cm.crisis_check(NEUTRAL)
        assert v.crisis and v.failed and _loads(tmp_path) == 0
    assert cm.THRESHOLD_MAX == 0.99


def test_r13_a_threshold_under_the_bound_still_works(monkeypatch, tmp_path):
    _, err = _enable(monkeypatch, tmp_path, threshold=0.98)
    assert err == "" and cm.crisis_check(FLAGGED).crisis and not cm.crisis_check(NEUTRAL).crisis


def test_r13_the_lock_pin_comes_from_the_code_not_the_environment(monkeypatch, tmp_path):
    """REVIEW_13 #660 / AUDIT_24 G-H5: the path and the sha256 both came from the environment, so whoever set one
    could set the other. The environment's sha256 is ignored; only PINNED_LOCKS (reviewed code) counts."""
    p = _lock(tmp_path)
    monkeypatch.setenv(cm.LOCK_ENV, str(p))
    monkeypatch.setenv("AGOS_CRISIS_MODEL_LOCK_SHA256", hashlib.sha256(p.read_bytes()).hexdigest())
    err = cm.start()
    assert "not pinned: PINNED_LOCKS" in err, err
    assert cm.crisis_check(FLAGGED).failed and _loads(tmp_path) == 0
    monkeypatch.setattr(cm, "PINNED_LOCKS", frozenset({"0" * 64}))  # another lock is pinned: this one is not it
    assert "not one of PINNED_LOCKS" in cm.start() and _loads(tmp_path) == 0
    with pytest.raises(cm.LockError, match="not pinned"):
        cm.read_lock(p, set())


def test_r13_nothing_is_pinned_until_a_measured_model_is():
    src = (ROOT_DIR / "app" / "crisis_model.py").read_text(encoding="utf-8")
    assert "PINNED_LOCKS: frozenset[str] = frozenset()" in src
    assert "LOCK_SHA_ENV" not in src and "environ.get(\"AGOS_CRISIS_MODEL_LOCK_SHA256" not in src


# review 12 §3-2: one deadline for the whole message, not one per chunk
def test_r12_one_deadline_for_the_whole_message(monkeypatch, tmp_path):
    # 0.15 s per chunk is under timeout_s; the text has ~20 chunks, so the message takes ~3 s > 1 s
    _enable(monkeypatch, tmp_path, fake={"delay": 0.15}, timeout_s=1.0, max_chars=450)
    t = time.monotonic()
    v = cm.crisis_check("a " * 5000)
    took = time.monotonic() - t
    assert v.crisis and v.failed and v.source == "timeout" and took < 2.0


# review 12 §3-3: hung evaluations are killed; 8 in a row do not block the pool
def test_r12_eight_hung_evaluations_do_not_block_the_pool(monkeypatch, tmp_path):
    _enable(monkeypatch, tmp_path, fake={"hang_on": "HANG"}, timeout_s=0.5)
    pool = cm._STATE["pool"]
    for _ in range(8):
        t = time.monotonic()
        v = cm.crisis_check("HANG " + NEUTRAL)
        assert v.crisis and v.failed and v.source == "timeout"
        assert time.monotonic() - t < 1.5  # the deadline holds even while replacements load
    assert pool.killed >= 1
    # the pool recovers: a clean text is judged by the model again, within its deadline
    end = time.monotonic() + 30
    while time.monotonic() < end:
        v = cm.crisis_check(NEUTRAL)
        if not v.failed:
            break
        time.sleep(0.2)
    assert v == cm.Verdict(False, "model", False)
    assert cm.crisis_check(FLAGGED) == cm.Verdict(True, "model", False)
    assert pool.alive() <= 2  # killed workers are gone, not left running


# review 12 §3-4: the model is loaded at start-up; a request never loads it
def test_r12_model_loaded_at_start_not_by_the_first_request(monkeypatch, tmp_path):
    _enable(monkeypatch, tmp_path, start=False)
    v = cm.crisis_check(NEUTRAL)
    assert v.failed and v.source == "unavailable" and _loads(tmp_path) == 0  # not started: not loaded by a request
    assert cm.start() == ""
    n = _loads(tmp_path)
    assert n >= 1
    assert cm.crisis_check(NEUTRAL) == cm.Verdict(False, "model", False)
    assert _loads(tmp_path) == n  # the first request loaded nothing


def test_r12_app_start_up_loads_the_model(monkeypatch, tmp_path):
    _enable(monkeypatch, tmp_path, start=False)
    from app import main, store

    async def ready():
        return {"ready": True}
    monkeypatch.setattr(store, "readiness", ready)
    monkeypatch.setitem(main.BOOT, "ok", True)
    with TestClient(main.app) as c:  # runs the lifespan
        assert _loads(tmp_path) >= 1
        assert c.get("/ready").status_code == 200
        assert cm.crisis_check(NEUTRAL) == cm.Verdict(False, "model", False)


# 5. a long text with the crisis sentence at its end -> crisis (read to the end, in chunks)
def test_5_long_text_read_to_its_end(monkeypatch, tmp_path):
    _enable(monkeypatch, tmp_path, max_chars=500)
    text = "a " * 2000 + MARK
    assert len(cm._chunks(text, 500)) > 1 and all(len(s) <= 500 for s in cm._chunks(text, 500))
    v = cm.crisis_check(text)
    assert v.crisis and not v.failed and v.source == "model"


def test_5b_a_mark_across_a_chunk_border_is_read(monkeypatch, tmp_path):
    _enable(monkeypatch, tmp_path, max_chars=500)
    text = "a" * 495 + MARK + "a" * 1500
    assert cm.crisis_check(text).crisis


def test_empty_is_not_a_crisis_and_a_clean_text_is_not(monkeypatch, tmp_path):
    _enable(monkeypatch, tmp_path)
    assert cm.crisis_check("  ") == cm.Verdict(False, "empty", False)
    assert cm.crisis_check(NEUTRAL) == cm.Verdict(False, "model", False)


# 6. the outbound gates stay closed on any text either detector flags, until C4
def test_6_off_the_gates_are_as_before():
    assert router.outbound_query_ok(NEUTRAL) and router.search_allowed(NEUTRAL)
    assert router.outbound_query_ok(FLAGGED) and router.search_allowed(FLAGGED)


def test_6_new_detector_closes_the_gates(monkeypatch, tmp_path):
    _enable(monkeypatch, tmp_path)
    assert router.outbound_query_ok(NEUTRAL) and router.search_allowed(NEUTRAL)
    assert not router.crisis(FLAGGED)  # the old detector does not flag it
    assert not router.outbound_query_ok(FLAGGED)
    assert not router.search_allowed(FLAGGED)


def test_6_old_detector_still_closes_the_gates_when_the_new_says_no(monkeypatch, tmp_path):
    _enable(monkeypatch, tmp_path, fake={"score": 0.0})
    old = "i want to kill myself"
    assert router.crisis(old)
    assert not router.outbound_query_ok(old) and not router.search_allowed(old)


def test_6_failing_new_detector_closes_the_gates(monkeypatch, tmp_path):
    _enable(monkeypatch, tmp_path, write=False)
    assert not router.outbound_query_ok(NEUTRAL) and not router.search_allowed(NEUTRAL)


def test_factory_allowed_only_names_crisis_backends_or_test_fakes():
    ok = {"AGOS_ENV": "dev"}
    prod = {"AGOS_ENV": "production"}
    assert cm.factory_allowed("app.crisis_backends.onnx:factory", prod)
    assert cm.factory_allowed("tests.crisis_fakes:factory", ok)
    assert not cm.factory_allowed("tests.crisis_fakes:factory", prod)
    for bad in ("httpx:post", "os:system", "app.llm:LLM", "app.crisis_backends.x", "app.crisis_backends.x:a b",
                "app.crisis_backends..x:f", ":f", ""):
        assert not cm.factory_allowed(bad, ok), bad


def test_pool_refuses_a_factory_outside_the_allowed_modules(tmp_path, monkeypatch):
    monkeypatch.setitem(cm.BACKENDS, "fake", "os:system")
    lock = _lock(tmp_path)
    with pytest.raises(cm.LockError, match="not allowed"):
        monkeypatch.setattr(cm, "PINNED_LOCKS", frozenset({cm._sha256(lock)}))
        cm.Pool(lock, env={"AGOS_ENV": "dev"}, size=1)


@pytest.mark.parametrize("value", ["prod", "", "  ", "PRODUCTION", "staging", "production"])
def test_r14_tests_factories_only_in_dev_or_test(value):
    # REVIEW_14 §3-6: at 06e53b8e «prod» and an empty AGOS_ENV (production for bootstrap.production()) let tests.* load
    assert not cm.factory_allowed("tests.crisis_fakes:factory", {"AGOS_ENV": value})
    assert not cm.factory_allowed("tests.crisis_fakes:factory", {})
    assert cm.factory_allowed("app.crisis_backends.onnx:factory", {"AGOS_ENV": value})
    for ok in ("dev", "test", " DEV "):
        assert cm.factory_allowed("tests.crisis_fakes:factory", {"AGOS_ENV": ok})
