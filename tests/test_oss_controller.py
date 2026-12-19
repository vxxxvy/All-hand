"""app/oss_controller.py: signed tasks, replay and freshness, schema ceilings, egress and readiness gates, receipts."""
import base64
import copy

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app import oss_controller as oc
from app.receipts import Ledger

NOW = 1_800_000_000
IMG = "agos-oss-worker:1@sha256:" + "5" * 64
LIM = {"cpus": 2, "memory_mb": 2048, "pids": 256, "disk_mb": 4096, "wall_seconds": 900}


def setup(egress="netns-proxy", ready=False, clock=NOW):
    key = Ed25519PrivateKey.generate()  # ephemeral: no key material lives in the repository
    ctl = oc.Controller(key, clock=lambda: NOW)
    ledger = Ledger("run-test")
    w = oc.Worker(key.public_key(), egress=egress, ledger=ledger, clock=lambda: clock, ready=lambda: ready)
    return ctl, w, ledger


def issue(ctl, n=1, **kw):
    args = dict(task_id=f"t{n}", mode="mirror", source="https://github.com/octocat/Hello-World.git", image=IMG,
                allow_hosts=["github.com", "codeload.github.com"], limits=dict(LIM), nonce=f"nonce-{n:016d}")
    args.update(kw)
    return ctl.issue(**args)


def refused(w, env, reason):
    with pytest.raises(oc.TaskRefused) as e:
        w.admit(env)
    assert e.value.reason == reason
    return True


def test_valid_signed_mirror_task_is_admitted_with_a_receipt():
    ctl, w, ledger = setup()
    t = w.admit(issue(ctl))
    assert t["task_id"] == "t1"
    rec = ledger.all()[-1]
    assert rec["ok"] and rec["tool"] == "oss_worker.admit"
    assert ledger.verify() == (True, None)


def test_every_refusal_is_receipted_too():
    ctl, w, ledger = setup()
    env = issue(ctl)
    env["task"]["mode"] = "import"
    refused(w, env, "bad-signature")
    assert len(ledger) == 1 and not ledger.all()[0]["ok"]


@pytest.mark.parametrize("field,value", [("source", "https://evil.example/x.git"), ("allow_hosts", ["evil.example"]),
                                         ("image", "agos-oss-worker:1"), ("limits", {**LIM, "cpus": 64}),
                                         ("nonce", "nonce-9999999999999999")])
def test_tampering_with_any_field_breaks_the_signature(field, value):
    ctl, w, _ = setup()
    env = issue(ctl)
    env["task"][field] = value
    assert refused(w, env, "bad-signature")


def test_signature_from_another_key_is_refused():
    ctl, w, _ = setup()
    other = oc.Controller(Ed25519PrivateKey.generate(), clock=lambda: NOW)
    assert refused(w, issue(other), "bad-signature")


@pytest.mark.parametrize("env", [{}, {"task": {}}, {"task": "x", "sig": ""}, {"task": {}, "sig": "!!", "x": 1}])
def test_malformed_envelopes(env):
    _, w, _ = setup()
    with pytest.raises(oc.TaskRefused):
        w.admit(env)


def test_replay_is_refused():
    ctl, w, _ = setup()
    env = issue(ctl)
    w.admit(env)
    assert refused(w, copy.deepcopy(env), "replay")


def test_expired_and_future_tasks_are_refused():
    ctl, _, _ = setup()
    env = issue(ctl, lifetime=600)
    _, w_late, _ = setup(clock=NOW + 601)
    w_late.controller_key = ctl.signer.public_key()
    assert refused(w_late, env, "expired-or-not-yet-valid")
    _, w_early, _ = setup(clock=NOW - 120)
    w_early.controller_key = ctl.signer.public_key()
    assert refused(w_early, env, "expired-or-not-yet-valid")


def test_lifetime_over_one_hour_is_refused():
    ctl, w, _ = setup()
    assert refused(w, issue(ctl, lifetime=7200), "bad-lifetime")


@pytest.mark.parametrize("kw,reason", [
    ({"mode": "exec-anything"}, "bad-mode"),
    ({"source": "http://github.com/x.git"}, "source-not-https"),
    ({"source": "git://github.com/x.git"}, "source-not-https"),
    ({"source": "file:///etc/passwd"}, "source-not-https"),
    ({"image": "agos-oss-worker:1"}, "image-not-pinned"),
    ({"image": "python@sha256:abc"}, "image-not-pinned"),
    ({"allow_hosts": []}, "bad-allowlist"),
    ({"allow_hosts": ["127.0.0.1"]}, "source-host-not-allowlisted"),
    ({"allow_hosts": ["*.github.com"]}, "bad-allowlist"),
    ({"allow_hosts": ["pypi.org"]}, "source-host-not-allowlisted"),
    ({"limits": {**LIM, "memory_mb": 999999}}, "limit-out-of-range:memory_mb"),
    ({"limits": {**LIM, "pids": 0}}, "limit-out-of-range:pids"),
    ({"limits": {k: v for k, v in LIM.items() if k != "wall_seconds"}}, "bad-limits"),
    ({"nonce": "short"}, "bad-nonce"),
])
def test_schema_and_ceilings(kw, reason):
    ctl, w, _ = setup()
    assert refused(w, issue(ctl, **kw), reason)


def test_dns_check_only_host_may_only_dry_run():
    ctl, w, _ = setup(egress="dns-check-only")
    assert refused(w, issue(ctl, mode="mirror"), "egress-not-enforced")
    assert w.admit(issue(ctl, n=2, mode="dry-run"))["mode"] == "dry-run"


def test_import_requires_environment_ready():
    ctl, w, _ = setup(ready=False)
    assert refused(w, issue(ctl, mode="import"), "environment-not-ready")
    ctl2, w2, _ = setup(ready=True)
    assert w2.admit(issue(ctl2, mode="import"))["mode"] == "import"


def test_default_readiness_is_the_real_gate_and_it_is_closed_today():
    key = Ed25519PrivateKey.generate()
    ctl = oc.Controller(key, clock=lambda: NOW)
    w = oc.Worker(key.public_key(), egress="netns-proxy", ledger=Ledger("r"), clock=lambda: NOW)
    assert refused(w, issue(ctl, mode="import"), "environment-not-ready")


def test_receipts_never_contain_the_signature_or_key():
    ctl, w, ledger = setup()
    env = issue(ctl)
    w.admit(env)
    dumped = repr(ledger.export())
    assert env["sig"] not in dumped
    assert base64.b64encode(ctl.signer.public_key().public_bytes_raw()).decode() not in dumped
