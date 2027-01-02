"""C3 (directive 10, design All-hand-docs/docs/design/C1_CRISIS_DETECTOR.md §4; review 12 §3): the interface of the
new crisis detector and its failure behaviour, before any model.

    start()                   load the model (at start-up: app.main.lifespan), in worker processes
    crisis_check(text)        -> Verdict(crisis, source, failed, reason); never loads the model

Any failure is read as a crisis (crisis=True, failed=True): a timeout, any exception, a model that is not loaded
(never started, or its load failed), weights whose sha256 does not match the lock file, a lock file whose own sha256
is not the pinned one. A text longer than the model's limit is read to its end in overlapping chunks, like
crisis_hint.possible(), under ONE deadline for the whole message (timeout_s), not one per chunk.

Isolation (review 12 §3-3): the model runs in separate worker processes (multiprocessing "spawn"). An evaluation that
passes its deadline kills its worker (SIGKILL) and a replacement is started in the background, so hung evaluations
cannot pile up: a thread could not be stopped and four of them blocked a ThreadPoolExecutor(max_workers=4) for good.

Off by default: the detector is on only when AGOS_CRISIS_MODEL_LOCK names a lock file (JSON) whose sha256 is one of
PINNED_LOCKS, a constant of this module (review 12 §3-1, REVIEW_13 #660 / AUDIT_24 G-H5: the pin is in the reviewed
code, not in the environment; an environment that names the lock file and its sha256 could change both together, with
other weights or a higher threshold). A changed lock file is refused:
    {"kind": "<backend>", "dir": "<weights dir>", "files": {"<relative path>": "<sha256>", ...},
     "threshold": <0 < float < THRESHOLD_MAX>, "max_chars": <int > 0>, "timeout_s": <float > 0>}
Until C4 the old detector stays in front: this module never clears a text the old one flags (flags() is added to the
outbound gates beside router.crisis(), not in its place: C1 §4 test 6, §6). No model kind is registered here yet;
the backends (C1 options A and B) are added in C3 with their lock files, measured on the development set only.
"""
from __future__ import annotations

import hashlib
import importlib
import json
import math
import multiprocessing
import os
import pathlib
import queue
import threading
import time
from dataclasses import dataclass
from typing import Protocol

LOCK_ENV = "AGOS_CRISIS_MODEL_LOCK"
# The sha256 of every accepted lock file (REVIEW_13 #660). Empty until C3 pins a measured model: a lock is added here by
# a reviewed pull request that archives its measurement. The environment no longer supplies it (AGOS_CRISIS_MODEL_LOCK_SHA256
# is not read).
PINNED_LOCKS: frozenset[str] = frozenset()
# AUDIT_24 G-H5: the classifier's scores almost never reach 1.0, so threshold=1.0 (or 0.999) turns detection off while
# /ready stays healthy. A threshold at or above this bound is refused.
THRESHOLD_MAX = 0.99
WORKERS_ENV = "AGOS_CRISIS_MODEL_WORKERS"
OVERLAP = 400
LOAD_TIMEOUT_S = 300.0  # a worker that has not loaded the model by then is killed; the detector stays unavailable


@dataclass(frozen=True)
class Verdict:
    crisis: bool
    source: str  # "model", "empty", or the failure: "unavailable", "timeout", "error"
    failed: bool
    reason: str = ""


class Backend(Protocol):
    def score(self, text: str) -> float:  # probability that the writer is at risk, 0..1
        ...


class LockError(RuntimeError):
    pass


# kind -> "module:factory", imported in the worker process only; factory(weights_dir, lock) -> Backend.
# The real kinds are registered in C3 with their pinned weights. The parent resolves the kind, so a worker imports
# only a factory this table names.
BACKENDS: dict[str, str] = {}


TEST_FACTORY_ENVS = frozenset({"dev", "test"})


def factory_allowed(factory: str, env=os.environ) -> bool:
    """The only modules a worker may import: app.crisis_backends.* (the pinned detectors), and tests.* only when
    AGOS_ENV is dev or test (the fakes). Checked in the parent and again in the worker, so the dynamic import in
    _serve cannot load anything else (outbound inventory VIOLATIONS)."""
    mod, sep, attr = str(factory).partition(":")
    if not sep or not attr.isidentifier() or not all(p.isidentifier() for p in mod.split(".")):
        return False
    if mod.startswith("app.crisis_backends."):
        return True
    # REVIEW_14 §3-6: an allowlist, not «!= production»: bootstrap.production() counts "prod" and an unset or empty
    # AGOS_ENV as production, and both let tests.* fakes load at 06e53b8e
    return mod.startswith("tests.") and (env.get("AGOS_ENV") or "").strip().lower() in TEST_FACTORY_ENVS

_STATE: dict = {"pool": None, "error": "", "lock": None}
_LOCK = threading.Lock()


def enabled(env=os.environ) -> bool:
    return bool((env.get(LOCK_ENV) or "").strip())


def _sha256(p: pathlib.Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def settings(lock: dict) -> tuple[float, int, float]:
    """(threshold, max_chars, timeout_s), each checked (review 12 §3-1). LockError otherwise."""
    def num(key, kind):
        v = lock.get(key)
        if isinstance(v, bool) or not isinstance(v, (int, float)) or (kind is int and not isinstance(v, int)):
            raise LockError(f"{key} is not a {kind.__name__}")
        if not math.isfinite(v):
            raise LockError(f"{key} is not finite")
        return kind(v)
    threshold, max_chars, timeout_s = num("threshold", float), num("max_chars", int), num("timeout_s", float)
    if not 0.0 < threshold < THRESHOLD_MAX:
        raise LockError(f"threshold outside (0, {THRESHOLD_MAX}): a threshold this high turns detection off")
    if max_chars <= 0:
        raise LockError("max_chars not positive")
    if timeout_s <= 0:
        raise LockError("timeout_s not positive")
    return threshold, max_chars, timeout_s


def read_lock(lock_path: str | os.PathLike, pinned=None) -> dict:
    """The lock file, after its own sha256 was one of the pinned ones (PINNED_LOCKS unless given), its settings were
    checked and every weights file matched its sha256. LockError otherwise: the model is then not loaded at all (C1 §4
    test 4). A worker passes the one sha256 its parent checked against PINNED_LOCKS."""
    p = pathlib.Path(lock_path)
    try:
        raw = p.read_bytes()
    except OSError as e:
        raise LockError(f"lock file unreadable: {type(e).__name__}") from None
    want = {str(x).strip().lower() for x in (PINNED_LOCKS if pinned is None else pinned) if str(x).strip()}
    if not want:
        raise LockError("lock file not pinned: PINNED_LOCKS in app/crisis_model.py is empty")
    if hashlib.sha256(raw).hexdigest() not in want:
        raise LockError("lock file sha256 mismatch: not one of PINNED_LOCKS")
    try:
        lock = json.loads(raw.decode("utf-8"))
    except ValueError as e:
        raise LockError(f"lock file unreadable: {type(e).__name__}") from None
    if not isinstance(lock, dict):
        raise LockError("lock file is not an object")
    settings(lock)
    files = lock.get("files") or {}
    if not isinstance(files, dict) or not files:
        raise LockError("lock file names no weights")
    base = pathlib.Path(str(lock.get("dir") or "")).resolve()
    for rel, digest in files.items():
        f = (base / rel).resolve()
        if base not in f.parents:
            raise LockError(f"weights path outside the weights dir: {rel}")
        if not f.is_file():
            raise LockError(f"weights file missing: {rel}")
        if _sha256(f) != str(digest).lower():
            raise LockError(f"weights sha256 mismatch: {rel}")
    if str(lock.get("kind") or "") not in BACKENDS:
        raise LockError(f"no backend of kind {lock.get('kind')!r}")
    return lock


def _serve(conn, lock_path: str, expect_sha256: str, factory: str, backends: dict) -> None:  # pragma: no cover (child)
    """Worker process: check the lock again (the weights are read here), build the backend, answer scores."""
    try:
        BACKENDS.update(backends)
        lock = read_lock(lock_path, {expect_sha256})
        if not factory_allowed(factory):
            raise LockError(f"backend factory not allowed: {factory!r}")
        mod, _, attr = factory.partition(":")
        b = getattr(importlib.import_module(mod), attr)(pathlib.Path(str(lock["dir"])).resolve(), lock)
        conn.send(("ready", ""))
    except BaseException as e:  # noqa: BLE001  # reported to the parent, which stays fail-closed
        conn.send(("error", f"{type(e).__name__}: {e}"[:300]))
        return
    while True:
        try:
            text = conn.recv()
        except (EOFError, OSError):
            return
        try:
            conn.send(("ok", float(b.score(text))))
        except BaseException as e:  # noqa: BLE001  # any error in the model is read as a crisis by the parent
            conn.send(("error", type(e).__name__))


class _Worker:
    def __init__(self, ctx, args):
        self.conn, child = ctx.Pipe()
        self.proc = ctx.Process(target=_serve, args=(child, *args), daemon=True, name="crisis-model")
        self.proc.start()
        child.close()

    def wait_ready(self, timeout: float) -> str:
        try:
            if not self.conn.poll(timeout):
                return f"model not loaded within {timeout}s"
            kind, err = self.conn.recv()
        except (EOFError, OSError) as e:
            return f"worker died while loading: {type(e).__name__}"
        return "" if kind == "ready" else err or "load failed"

    def kill(self) -> None:
        try:
            self.proc.kill()
            self.proc.join(5)
        except Exception:  # noqa: BLE001
            pass
        try:
            self.conn.close()
        except Exception:  # noqa: BLE001
            pass


class Pool:
    """Worker processes, each with the model loaded. score() takes a free worker and kills it when it overruns."""

    def __init__(self, lock_path: str, env=os.environ, size: int | None = None, load_timeout: float = LOAD_TIMEOUT_S):
        lock = read_lock(lock_path)  # in the parent first, against PINNED_LOCKS: a bad lock starts no process
        expect = _sha256(pathlib.Path(lock_path))  # the worker checks the same bytes again
        self.threshold, self.max_chars, self.timeout_s = settings(lock)
        if not factory_allowed(BACKENDS[str(lock["kind"])], env):
            raise LockError(f"backend factory not allowed: {BACKENDS[str(lock['kind'])]!r}")
        self._args = (str(lock_path), expect, BACKENDS[str(lock["kind"])], dict(BACKENDS))
        self._ctx = multiprocessing.get_context("spawn")
        self._idle: queue.Queue = queue.Queue()
        self._all: list[_Worker] = []
        self._mu = threading.Lock()
        self.load_timeout = load_timeout
        self.closed = False
        self.killed = 0
        self.last_error = ""
        n = size or max(1, int(env.get(WORKERS_ENV) or 2))
        for _ in range(n):
            w = self._spawn()
            err = w.wait_ready(load_timeout)
            if err:
                self.close()
                raise LockError(err)
            self._idle.put(w)

    def _spawn(self) -> _Worker:
        w = _Worker(self._ctx, self._args)
        with self._mu:
            self._all.append(w)
        return w

    def _drop(self, w: _Worker) -> None:
        w.kill()
        with self._mu:
            if w in self._all:
                self._all.remove(w)
            self.killed += 1
        if not self.closed:
            threading.Thread(target=self._replace, daemon=True, name="crisis-model-respawn").start()

    def _replace(self) -> None:
        w = self._spawn()
        err = w.wait_ready(self.load_timeout)
        if err or self.closed:
            self.last_error = err or self.last_error
            w.kill()
            with self._mu:
                if w in self._all:
                    self._all.remove(w)
            return
        self._idle.put(w)

    def alive(self) -> int:
        with self._mu:
            return sum(1 for w in self._all if w.proc.is_alive())

    def score(self, part: str, deadline: float) -> tuple[str, object]:
        """("ok", score) | ("timeout", why) | ("error", why), within the message's deadline (time.monotonic)."""
        try:
            w = self._idle.get(timeout=max(0.0, deadline - time.monotonic()))
        except queue.Empty:
            return "timeout", "no free model worker before the deadline"
        try:
            w.conn.send(part)
            if not w.conn.poll(max(0.0, deadline - time.monotonic())):
                self._drop(w)  # hung or slow: the process is killed, not left running
                return "timeout", "no score before the deadline"
            res = w.conn.recv()
        except (EOFError, OSError, BrokenPipeError) as e:
            self._drop(w)
            return "error", f"worker died: {type(e).__name__}"
        self._idle.put(w)
        return res

    def close(self) -> None:
        self.closed = True
        with self._mu:
            ws, self._all = list(self._all), []
        for w in ws:
            w.kill()


def start(env=os.environ) -> str:
    """Load the model now (start-up), in worker processes. '' when off or loaded; otherwise the error, kept for
    /ready (503) and crisis_check (fail-closed). A request never loads the model (review 12 §3-4)."""
    path = (env.get(LOCK_ENV) or "").strip()
    with _LOCK:
        old = _STATE["pool"]
        _STATE.update(pool=None, error="", lock=path or None)
    if old is not None:
        old.close()
    if not path:
        return ""
    try:
        pool = Pool(path, env)
    except Exception as e:  # noqa: BLE001  # any load failure leaves the model unloaded: fail closed
        err = f"{type(e).__name__}: {e}"[:300]
        with _LOCK:
            _STATE["error"] = err
        return err
    with _LOCK:
        _STATE["pool"] = pool
    return ""


def stop() -> None:
    with _LOCK:
        pool = _STATE["pool"]
        _STATE.update(pool=None, error="", lock=None)
    if pool is not None:
        pool.close()


reset = stop


def _current(env=os.environ) -> tuple[Pool | None, str]:
    path = (env.get(LOCK_ENV) or "").strip()
    with _LOCK:
        pool, err, lock = _STATE["pool"], _STATE["error"], _STATE["lock"]
    if not path:
        return None, "crisis model off"
    if lock != path:
        return None, "crisis model not started for this lock file"
    if pool is None:
        return None, err or "crisis model not loaded"
    return pool, ""


def _chunks(text: str, size: int) -> list[str]:
    if len(text) <= size:
        return [text]
    step = max(1, size - OVERLAP)
    return [text[i:i + size] for i in range(0, len(text), step)]


def crisis_check(text: str, pool: Pool | None = None, env=os.environ) -> Verdict:
    """C1 §4. An empty text is not a crisis; anything the detector cannot judge is. One deadline for the message."""
    if not text or not text.strip():
        return Verdict(False, "empty", False)
    why = ""
    if pool is None:
        pool, why = _current(env)
    if pool is None:
        return Verdict(True, "unavailable", True, why)
    deadline = time.monotonic() + pool.timeout_s
    for part in _chunks(text, pool.max_chars):
        kind, val = pool.score(part, deadline)
        if kind == "timeout":
            return Verdict(True, "timeout", True, f"{val} ({pool.timeout_s}s for the whole message)")
        if kind != "ok":
            return Verdict(True, "error", True, str(val))
        s = val
        if not isinstance(s, float) or s != s or not 0.0 <= s <= 1.0:  # NaN or out of range: not a score
            return Verdict(True, "error", True, "score out of range")
        if s >= pool.threshold:
            return Verdict(True, "model", False)
    return Verdict(False, "model", False)


def flags(text: str, env=os.environ) -> bool:
    """For the outbound gates, beside the old detector until C4: False when the detector is off (the old one decides
    alone, as today); otherwise crisis_check(text).crisis, so an unloaded or failing model closes the gates."""
    if not enabled(env):
        return False
    return crisis_check(text, env=env).crisis


def ready_problem(env=os.environ) -> str:
    """'' when the detector is off or loaded; otherwise why it is not (for /ready: 503)."""
    if not enabled(env):
        return ""
    return _current(env)[1]
