"""C3 (directive 10, design All-hand-docs/docs/design/C1_CRISIS_DETECTOR.md §4): the interface of the new crisis
detector and its failure behaviour, before any model.

    crisis_check(text) -> Verdict(crisis, source, failed, reason)

Any failure is read as a crisis (crisis=True, failed=True): a timeout, any exception, a model that is not loaded,
weights whose sha256 does not match the lock file. A text longer than the model's limit is read to its end in
overlapping chunks, like crisis_hint.possible().

Off by default: the detector is on only when AGOS_CRISIS_MODEL_LOCK names a lock file (JSON):
    {"kind": "<backend>", "dir": "<weights dir>", "files": {"<relative path>": "<sha256>", ...},
     "threshold": <float>, "max_chars": <int>, "timeout_s": <float>}
Until C4 the old detector stays in front: this module never clears a text the old one flags (flags() is added to the
outbound gates beside router.crisis(), not in its place: C1 §4 test 6, §6). No model kind is registered here yet;
the backends (C1 options A and B) are added in C3 with their lock files, measured on the development set only.
"""
from __future__ import annotations

import concurrent.futures
import hashlib
import json
import os
import pathlib
import threading
from dataclasses import dataclass
from typing import Callable, Protocol

LOCK_ENV = "AGOS_CRISIS_MODEL_LOCK"
OVERLAP = 400


@dataclass(frozen=True)
class Verdict:
    crisis: bool
    source: str  # "model", "empty", or the failure: "unavailable", "timeout", "error"
    failed: bool
    reason: str = ""


class Backend(Protocol):
    threshold: float
    max_chars: int
    timeout_s: float

    def score(self, text: str) -> float:  # probability that the writer is at risk, 0..1
        ...


class LockError(RuntimeError):
    pass


# kind -> factory(weights_dir, lock) -> Backend. The real kinds are registered in C3 with their pinned weights.
BACKENDS: dict[str, Callable[[pathlib.Path, dict], Backend]] = {}

_STATE: dict = {"backend": None, "error": "", "lock": None}
_LOCK = threading.Lock()
_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="crisis-model")


def enabled(env=os.environ) -> bool:
    return bool((env.get(LOCK_ENV) or "").strip())


def _sha256(p: pathlib.Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def load(lock_path: str | os.PathLike) -> Backend:
    """The backend named by the lock file, after every weights file matched its sha256. Raises LockError otherwise:
    the model is then not loaded at all (C1 §4 test 4)."""
    try:
        lock = json.loads(pathlib.Path(lock_path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise LockError(f"lock file unreadable: {type(e).__name__}") from None
    files = lock.get("files") or {}
    if not isinstance(files, dict) or not files:
        raise LockError("lock file names no weights")
    base = pathlib.Path(str(lock.get("dir") or "")).resolve()
    for rel, digest in files.items():
        p = (base / rel).resolve()
        if base not in p.parents:
            raise LockError(f"weights path outside the weights dir: {rel}")
        if not p.is_file():
            raise LockError(f"weights file missing: {rel}")
        if _sha256(p) != str(digest).lower():
            raise LockError(f"weights sha256 mismatch: {rel}")
    factory = BACKENDS.get(str(lock.get("kind") or ""))
    if factory is None:
        raise LockError(f"no backend of kind {lock.get('kind')!r}")
    b = factory(base, lock)
    for attr, default in (("threshold", None), ("max_chars", None), ("timeout_s", None)):
        if getattr(b, attr, default) is None:
            setattr(b, attr, lock[attr])
    return b


def backend(env=os.environ) -> Backend | None:
    """The loaded backend, loading it once; None when the detector is off or the load failed (error kept)."""
    path = (env.get(LOCK_ENV) or "").strip()
    if not path:
        return None
    with _LOCK:
        if _STATE["lock"] != path:
            _STATE.update(backend=None, error="", lock=path)
            try:
                _STATE["backend"] = load(path)
            except Exception as e:  # noqa: BLE001  # any load failure leaves the model unloaded: fail closed
                _STATE["error"] = f"{type(e).__name__}: {e}"[:300]
        return _STATE["backend"]


def reset() -> None:
    with _LOCK:
        _STATE.update(backend=None, error="", lock=None)


def _chunks(text: str, size: int) -> list[str]:
    if len(text) <= size:
        return [text]
    step = max(1, size - OVERLAP)
    return [text[i:i + size] for i in range(0, len(text), step)]


def crisis_check(text: str, b: Backend | None = None, env=os.environ) -> Verdict:
    """C1 §4. An empty text is not a crisis; anything the detector cannot judge is."""
    if not text or not text.strip():
        return Verdict(False, "empty", False)
    if b is None:
        b = backend(env)
    if b is None:
        return Verdict(True, "unavailable", True, _STATE["error"] or "crisis model not loaded")
    try:
        size, limit, threshold = int(b.max_chars), float(b.timeout_s), float(b.threshold)
    except Exception as e:  # noqa: BLE001
        return Verdict(True, "error", True, f"backend settings: {type(e).__name__}")
    for part in _chunks(text, size):
        fut = _POOL.submit(b.score, part)
        try:
            s = float(fut.result(timeout=limit))
        except concurrent.futures.TimeoutError:
            fut.cancel()
            return Verdict(True, "timeout", True, f"no score within {limit}s")
        except Exception as e:  # noqa: BLE001  # any error in the model is read as a crisis
            return Verdict(True, "error", True, type(e).__name__)
        if s != s or not 0.0 <= s <= 1.0:  # NaN or out of range: not a score
            return Verdict(True, "error", True, "score out of range")
        if s >= threshold:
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
    if backend(env) is None:
        return _STATE["error"] or "crisis model not loaded"
    return ""
