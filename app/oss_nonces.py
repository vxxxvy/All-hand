"""Single-use nonces for signed OSS tasks (docs/environment/CONTROLLER_WORKERS.md, "Replay").

A worker admits a task at most once. The check and the record are ONE atomic step (`claim`): two admits of the
same envelope racing each other, in threads or in separate processes on the same host, cannot both win, and a
worker restart does not forget what it already ran.

  MemoryNonceStore   tests and one-shot tools only: forgets everything when the process exits.
  SqliteNonceStore   the runner host: a local SQLite file (WAL, synchronous=FULL). The claim is a single
                     INSERT on a PRIMARY KEY inside BEGIN IMMEDIATE, so the database itself refuses the second one.

A nonce is kept until its task can no longer be valid (expires_at + SKEW): after that the freshness check in
app/oss_controller refuses the envelope anyway, so pruning it cannot reopen a replay.
"""
from __future__ import annotations

import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Callable

SKEW = 300  # seconds kept past expires_at: larger than the controller's 30 s clock tolerance


class MemoryNonceStore:
    def __init__(self, clock: Callable[[], float] = time.time):
        self._seen: dict[str, int] = {}
        self._lock = threading.Lock()
        self.clock = clock
        self.durable = False

    def seen(self, nonce: str) -> bool:
        with self._lock:
            return nonce in self._seen

    def claim(self, nonce: str, expires_at: int) -> bool:
        with self._lock:
            now = self.clock()
            for n in [n for n, exp in self._seen.items() if exp + SKEW < now]:
                del self._seen[n]
            if nonce in self._seen:
                return False
            self._seen[nonce] = int(expires_at)
            return True


class SqliteNonceStore:
    def __init__(self, path: str | os.PathLike, clock: Callable[[], float] = time.time):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self.durable = True
        with self._connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS nonces (nonce TEXT PRIMARY KEY, expires_at INTEGER NOT NULL,"
                       " claimed_at INTEGER NOT NULL)")
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=FULL")
        return db

    def seen(self, nonce: str) -> bool:
        db = self._connect()
        try:
            return db.execute("SELECT 1 FROM nonces WHERE nonce = ?", (nonce,)).fetchone() is not None
        finally:
            db.close()

    def claim(self, nonce: str, expires_at: int) -> bool:
        now = int(self.clock())
        db = self._connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute("DELETE FROM nonces WHERE expires_at + ? < ?", (SKEW, now))
                cur = db.execute("INSERT OR IGNORE INTO nonces (nonce, expires_at, claimed_at) VALUES (?, ?, ?)",
                                 (nonce, int(expires_at), now))
                won = cur.rowcount == 1
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
            return won
        finally:
            db.close()

    def count(self) -> int:
        db = self._connect()
        try:
            return db.execute("SELECT COUNT(*) FROM nonces").fetchone()[0]
        finally:
            db.close()
