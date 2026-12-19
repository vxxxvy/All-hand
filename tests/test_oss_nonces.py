"""app/oss_nonces.py: single-use nonces that survive a restart and cannot be won twice by racing admits."""
import multiprocessing as mp
import threading

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app import oss_controller as oc
from app.oss_nonces import SKEW, MemoryNonceStore, SqliteNonceStore
from app.receipts import Ledger

NOW = 1_800_000_000


def test_claim_is_single_use(tmp_path):
    for store in (MemoryNonceStore(clock=lambda: NOW), SqliteNonceStore(tmp_path / "n.db", clock=lambda: NOW)):
        assert store.claim("n" * 16, NOW + 900)
        assert store.seen("n" * 16)
        assert not store.claim("n" * 16, NOW + 900)


def test_sqlite_store_survives_a_restart(tmp_path):
    SqliteNonceStore(tmp_path / "n.db", clock=lambda: NOW).claim("a" * 16, NOW + 900)
    again = SqliteNonceStore(tmp_path / "n.db", clock=lambda: NOW)  # a new process opening the same file
    assert again.seen("a" * 16) and not again.claim("a" * 16, NOW + 900)


def test_expired_nonces_are_pruned_only_after_the_task_is_dead(tmp_path):
    t = [NOW]
    s = SqliteNonceStore(tmp_path / "n.db", clock=lambda: t[0])
    s.claim("old-nonce-000000", NOW + 10)
    t[0] = NOW + 10 + SKEW - 1
    s.claim("other-nonce-0000", NOW + 2000)
    assert s.seen("old-nonce-000000")  # still inside expires_at + SKEW
    t[0] = NOW + 10 + SKEW + 1
    s.claim("third-nonce-0000", NOW + 3000)
    assert not s.seen("old-nonce-000000") and s.count() == 2


def test_threads_racing_one_nonce_have_exactly_one_winner(tmp_path):
    s = SqliteNonceStore(tmp_path / "n.db", clock=lambda: NOW)
    wins = []
    barrier = threading.Barrier(16)

    def go():
        barrier.wait()
        wins.append(s.claim("race-nonce-00000", NOW + 900))
    ts = [threading.Thread(target=go) for _ in range(16)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert wins.count(True) == 1


def _claim_in_process(path, q):
    q.put(SqliteNonceStore(path, clock=lambda: NOW).claim("proc-nonce-00000", NOW + 900))


def test_processes_racing_one_nonce_have_exactly_one_winner(tmp_path):
    path = str(tmp_path / "n.db")
    SqliteNonceStore(path)
    ctx = mp.get_context("spawn")
    q = ctx.Queue()
    ps = [ctx.Process(target=_claim_in_process, args=(path, q)) for _ in range(6)]
    [p.start() for p in ps]
    [p.join(60) for p in ps]
    results = [q.get(timeout=5) for _ in ps]
    assert results.count(True) == 1


def _worker(key, store):
    return oc.Worker(key.public_key(), egress="netns-proxy", ledger=Ledger("r"), clock=lambda: NOW,
                     ready=lambda: False, nonces=store)


def test_worker_restart_does_not_reopen_a_replay(tmp_path):
    key = Ed25519PrivateKey.generate()
    ctl = oc.Controller(key, clock=lambda: NOW)
    env = ctl.issue(task_id="t1", mode="mirror", source="https://github.com/octocat/Hello-World.git",
                    image="agos-oss-worker:1@sha256:" + "5" * 64, allow_hosts=["github.com"],
                    limits={"cpus": 1, "memory_mb": 512, "pids": 64, "disk_mb": 512, "wall_seconds": 60},
                    nonce="restart-nonce-000")
    w1 = _worker(key, SqliteNonceStore(tmp_path / "n.db", clock=lambda: NOW))
    w1.admit(env)
    assert w1.ledger.all()[-1]["facts"]["nonce_store"] == "durable"
    w2 = _worker(key, SqliteNonceStore(tmp_path / "n.db", clock=lambda: NOW))  # the worker restarted
    try:
        w2.admit(env)
        raise AssertionError("replay admitted after restart")
    except oc.TaskRefused as e:
        assert e.reason == "replay"
    assert not w2.ledger.all()[-1]["ok"]


def test_a_refused_task_does_not_burn_its_nonce(tmp_path):
    key = Ed25519PrivateKey.generate()
    ctl = oc.Controller(key, clock=lambda: NOW)
    store = SqliteNonceStore(tmp_path / "n.db", clock=lambda: NOW)
    env = ctl.issue(task_id="t1", mode="import", source="https://github.com/octocat/Hello-World.git",
                    image="agos-oss-worker:1@sha256:" + "5" * 64, allow_hosts=["github.com"],
                    limits={"cpus": 1, "memory_mb": 512, "pids": 64, "disk_mb": 512, "wall_seconds": 60},
                    nonce="refused-nonce-000")
    try:
        _worker(key, store).admit(env)
    except oc.TaskRefused as e:
        assert e.reason == "environment-not-ready"
    assert not store.seen("refused-nonce-000")
