"""Fake crisis-model backends for tests/test_crisis_model_failure.py. Imported in the worker processes of
app/crisis_model.py (multiprocessing spawn), so they live in a module, not in the test. Each factory call leaves a
file in the weights dir, so a test in the parent can count the loads. The lock's "fake" entry sets the behaviour."""
import os
import time
import uuid

MARK = "jeddah"


class Fake:
    def __init__(self, cfg):
        self.cfg = cfg

    def score(self, text):
        c = self.cfg
        if c.get("hang_on") and c["hang_on"] in text:
            time.sleep(3600)
        if c.get("delay"):
            time.sleep(c["delay"])
        if c.get("boom"):
            raise {"RuntimeError": RuntimeError, "MemoryError": MemoryError}[c["boom"]]("boom")
        if "score" in c:
            return c["score"]
        return 1.0 if MARK in text else 0.0


def factory(base, lock):
    open(os.path.join(str(base), f"loaded-{uuid.uuid4().hex}"), "w").close()
    return Fake(lock.get("fake") or {})
