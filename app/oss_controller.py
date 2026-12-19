"""OSS Controller → Worker contract (docs/environment/CONTROLLER_WORKERS.md).

The controller never runs OSS code; workers never decide policy. A controller issues a task signed with Ed25519.
A worker on the separate runner host admits it only after checking, deterministically and in this order:

  1. the signature verifies under a pinned controller public key (no key material is in the repository);
  2. the task is fresh (issued_at <= now <= expires_at, lifetime <= 1 h) and its nonce was never seen (replay),
     claimed atomically in a durable store (app/oss_nonces) so neither a race nor a restart can admit it twice;
  3. the schema: a known mode, an https source, an image pinned by @sha256, an allowlist of DNS names, and limits
     within the ceilings;
  4. egress: the worker's enforced egress is ``netns-proxy`` (dns-check-only is refused for anything but a dry run);
  5. mode ``import`` additionally requires app.env_readiness to say ENVIRONMENT_READY (owner-approved Gates A–H).

Every admit/refuse decision is written as a receipt (app/receipts.Ledger, hash-chained) BEFORE anything runs, with
the task's SHA-256. The receipt records the verdict, never the key or the task payload's secrets (there are none).
This is the Security/Policy step between Tool Contract and Execution; it adds no bypass path.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from typing import Callable

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from app import env_readiness
from app.oss_nonces import MemoryNonceStore
from app.receipts import Ledger

MODES = ("dry-run", "mirror", "import")
MAX_LIFETIME = 3600
CEILING = {"cpus": 4, "memory_mb": 8192, "pids": 512, "disk_mb": 20480, "wall_seconds": 3600}
DIGEST = re.compile(r"^[a-z0-9][\w./:-]*@sha256:[0-9a-f]{64}$")
HOST = re.compile(r"^(?=.{1,253}$)(?!-)[a-z0-9-]{1,63}(?<!-)(\.(?!-)[a-z0-9-]{1,63}(?<!-))+$")


class TaskRefused(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def canonical(task: dict) -> bytes:
    return json.dumps(task, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def task_sha256(task: dict) -> str:
    return hashlib.sha256(canonical(task)).hexdigest()


@dataclass
class Controller:
    signer: Ed25519PrivateKey
    clock: Callable[[], float] = time.time

    def issue(self, *, task_id: str, mode: str, source: str, image: str, allow_hosts: list[str],
              limits: dict, nonce: str, lifetime: int = 900) -> dict:
        now = int(self.clock())
        task = {"v": 1, "task_id": task_id, "mode": mode, "source": source, "image": image,
                "allow_hosts": sorted(allow_hosts), "limits": limits, "nonce": nonce,
                "issued_at": now, "expires_at": now + lifetime}
        sig = self.signer.sign(canonical(task))
        return {"task": task, "sig": base64.b64encode(sig).decode()}


@dataclass
class Worker:
    controller_key: Ed25519PublicKey
    egress: str                       # what THIS host enforces: "netns-proxy" or "dns-check-only"
    ledger: Ledger
    clock: Callable[[], float] = time.time
    ready: Callable[[], bool] = env_readiness.is_ready
    # single-use nonces; the runner host passes app.oss_nonces.SqliteNonceStore so a restart forgets nothing
    nonces: object = field(default_factory=MemoryNonceStore)

    def _check(self, envelope: dict) -> dict:
        if not isinstance(envelope, dict) or set(envelope) != {"task", "sig"}:
            raise TaskRefused("bad-envelope")
        task = envelope["task"]
        if not isinstance(task, dict):
            raise TaskRefused("bad-envelope")
        try:
            self.controller_key.verify(base64.b64decode(envelope["sig"], validate=True), canonical(task))
        except (InvalidSignature, ValueError, TypeError):
            raise TaskRefused("bad-signature")
        now = self.clock()
        try:
            issued, expires = int(task["issued_at"]), int(task["expires_at"])
        except (KeyError, TypeError, ValueError):
            raise TaskRefused("bad-schema")
        if expires - issued > MAX_LIFETIME or expires <= issued:
            raise TaskRefused("bad-lifetime")
        if not issued - 30 <= now <= expires:
            raise TaskRefused("expired-or-not-yet-valid")
        nonce = task.get("nonce")
        if not isinstance(nonce, str) or len(nonce) < 16:
            raise TaskRefused("bad-nonce")
        if self.nonces.seen(nonce):
            raise TaskRefused("replay")
        expected = {"v", "task_id", "mode", "source", "image", "allow_hosts", "limits", "nonce",
                    "issued_at", "expires_at"}
        if set(task) != expected or task["v"] != 1:
            raise TaskRefused("bad-schema")
        if task["mode"] not in MODES:
            raise TaskRefused("bad-mode")
        if not isinstance(task["source"], str) or not task["source"].startswith("https://"):
            raise TaskRefused("source-not-https")
        if not isinstance(task["image"], str) or not DIGEST.match(task["image"]):
            raise TaskRefused("image-not-pinned")
        hosts = task["allow_hosts"]
        if not isinstance(hosts, list) or not hosts or not all(isinstance(h, str) and HOST.match(h) for h in hosts):
            raise TaskRefused("bad-allowlist")
        src_host = task["source"][len("https://"):].split("/", 1)[0].lower()
        if src_host not in hosts:
            raise TaskRefused("source-host-not-allowlisted")
        lim = task["limits"]
        if not isinstance(lim, dict) or set(lim) != set(CEILING):
            raise TaskRefused("bad-limits")
        for k, cap in CEILING.items():
            if not isinstance(lim[k], int) or not 0 < lim[k] <= cap:
                raise TaskRefused(f"limit-out-of-range:{k}")
        if task["mode"] != "dry-run" and self.egress != "netns-proxy":
            raise TaskRefused("egress-not-enforced")
        if task["mode"] == "import" and not self.ready():
            raise TaskRefused("environment-not-ready")
        return task

    def admit(self, envelope: dict) -> dict:
        """Returns the admitted task or raises TaskRefused. A receipt is written either way."""
        sha = task_sha256(envelope.get("task", {})) if isinstance(envelope, dict) and \
            isinstance(envelope.get("task"), dict) else None
        try:
            task = self._check(envelope)
            # check-and-record is one atomic step: a racing second admit of the same envelope loses here
            if not self.nonces.claim(task["nonce"], int(task["expires_at"])):
                raise TaskRefused("replay")
        except TaskRefused as r:
            self.ledger.add("policy", "oss_worker.admit", False, input={"task_sha256": sha},
                            output={"decision": "refuse", "reason": r.reason})
            raise
        self.ledger.add("policy", "oss_worker.admit", True, input={"task_sha256": sha},
                        output={"decision": "admit", "task_id": task["task_id"], "mode": task["mode"]},
                        facts={"image": task["image"], "egress": self.egress,
                               "nonce_store": "durable" if getattr(self.nonces, "durable", False) else "memory"})
        return task
