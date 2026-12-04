"""Roadmap phase 1.5: every approved mail.send goes through the tool registry, the tool contract and the effects
ledger (app/admin.py _execute_mail_request → approved_mail_send), under a key derived from the request id only.
Gmail is a mock transport; no real message is sent."""
import ast
import asyncio
import json
import os
import threading

import httpx
import pytest

from app import admin, approvals, effects, tool_contract, tool_registry
from tests.test_approvals import H  # noqa: F401
from tests.test_approvals_mail_outcome import (ACCOUNT, TO, _msg, _raw, _req, _status, env,  # noqa: F401
                                               gm)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _approve(c, rid):
    return c.post(f"/api/admin/requests/{rid}/approve", headers=H)


def _row(rid):
    return asyncio.run(effects.row(admin.mail_request_effect_key(rid)))


def _back_to_pending(rid):
    """What a restored/rolled-back requests file would look like: the request is pending again."""
    with approvals._LOCKED():
        d = approvals._load()
        r = next(x for x in d["requests"] if x["id"] == rid)
        r.update(status="pending", result=None)
        for k in ("decided", "decided_by", "claim_v", "lease_until", "started", "finished"):
            r.pop(k, None)
        approvals._save(d)


# ------------------------------------------------------------------ every send through the ledger
def test_a_send_runs_inside_its_ledger_slot_and_links_both_receipts(gm, monkeypatch):
    c, g = gm
    r = _req()
    seen = []
    real = admin.gmail_send

    async def spy(*a, **k):
        seen.append(effects.ACTIVE.get())
        return await real(*a, **k)
    monkeypatch.setattr(admin, "gmail_send", spy)
    resp = _approve(c, r["id"])
    assert resp.status_code == 200, resp.text
    k = admin.mail_request_effect_key(r["id"])
    assert seen == [(k, "approved_mail_send")]  # the recorded slot, for this request
    row = _row(r["id"])
    assert row["status"] == "done" and row["chain"] == admin.mail_request_chain(r["id"])
    led = json.loads(row["result"])
    res = approvals.get(r["id"])["result"]
    for rec in (led, res):
        assert rec["request_id"] == r["id"] and rec["effect_key"] == k
        assert rec["message_id_header"] == admin.request_message_id(r["id"]) and rec["verification"] == "confirmed"
        assert rec["proof"]["sent_label"] is True
    assert _status(r["id"]) == "done" and len(g.sent) == 1


def test_the_key_comes_from_the_request_id_not_the_attempt(env):  # noqa: F811
    a = admin.mail_request_effect_key("req_aaaaaaaaaaaa")
    assert a == admin.mail_request_effect_key("req_aaaaaaaaaaaa") != admin.mail_request_effect_key("req_bbbbbbbbbbbb")
    assert a == effects.key(admin.mail_request_chain("req_aaaaaaaaaaaa"), "mail_request", "approved_mail_send", 1)


def test_the_approved_send_tool_is_registered_and_no_agent_has_it(env):  # noqa: F811
    from app.agents import ROLES
    spec = tool_registry.get("approved_mail_send")
    assert spec and spec.side_effect == "message" and spec.tier == "approval" and spec.native_approval
    assert not any("approved_mail_send" in r.tools for r in ROLES.values())
    out = asyncio.run(tool_registry.call("approved_mail_send", {"spec": {"request_id": "req_aaaaaaaaaaaa",
                                                                          "payload_sha": "0" * 64}},
                                         {t for r in ROLES.values() for t in r.tools}))
    assert out.startswith(tool_contract.ERROR_MARK)


# ------------------------------------------------------------------ no side path
def test_gmail_send_outside_the_ledger_is_refused_before_anything_leaves(gm):
    c, g = gm
    with pytest.raises(admin.MailOutsideLedger):
        asyncio.run(admin.gmail_send(TO, "s", "b"))
    assert not g.sent and not g.queries


def test_an_undeclared_out_of_ledger_path_is_refused(gm):
    c, g = gm
    with pytest.raises(admin.MailOutsideLedger):
        with admin.unledgered_mail("my_side_path"):
            pass
    assert not g.sent


def test_a_slot_of_another_tool_does_not_open_the_gate(gm):
    c, g = gm
    t = effects.ACTIVE.set(("k" * 64, "write_file"))
    try:
        with pytest.raises(admin.MailOutsideLedger):
            asyncio.run(admin.gmail_send(TO, "s", "b"))
    finally:
        effects.ACTIVE.reset(t)
    assert not g.sent


def test_calling_the_builtin_directly_cannot_send(gm):
    """Bypassing the contract and the ledger (calling the builtin itself) reaches gmail_send without a slot: refused,
    and reported as a definite failure (nothing sent)."""
    c, g = gm
    r = _req()
    approvals.claim(r["id"], "o")
    approvals.start(r["id"])
    out = asyncio.run(admin.approved_mail_send({"request_id": r["id"],
                                                "payload_sha": admin.mail_payload_sha(r["payload"])}))
    assert out.startswith("خطأ") and not g.sent


def test_no_out_of_ledger_mail_path_is_declared_any_more(gm):
    """Roadmap 1.7: the monitor's alert mail moved behind the ledger, so the out-of-ledger register is empty and the
    old declared name is refused like any other (tests/test_monitor_alert_ledger.py covers the new path)."""
    c, g = gm
    assert tool_registry.UNLEDGERED_EFFECTS == {}
    assert c.get("/api/admin/tools", headers=H).json()["unledgered_effects"] == {}
    with pytest.raises(admin.MailOutsideLedger):
        with admin.unledgered_mail("monitor_alert_mail"):
            pass
    assert not g.sent


def test_every_gmail_send_call_site_is_known():
    """Static check: the only callers of gmail_send are the three ledgered builtins (LEDGER_MAIL_TOOLS), and
    only gmail_send talks to Gmail's send endpoint."""
    sites = []
    for dirpath, _, files in os.walk(os.path.join(ROOT, "app")):
        for f in files:
            if not f.endswith(".py"):
                continue
            path = os.path.join(dirpath, f)
            src = open(path, encoding="utf-8").read()
            tree = ast.parse(src)
            for fn in ast.walk(tree):
                if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    for n in ast.walk(fn):
                        if isinstance(n, ast.Call):
                            name = getattr(n.func, "attr", None) or getattr(n.func, "id", None)
                            if name == "gmail_send":
                                sites.append((os.path.relpath(path, ROOT), fn.name))
            if "/messages/send" in src:
                assert os.path.relpath(path, ROOT) == os.path.join("app", "admin.py")
    assert sorted(set(sites)) == sorted({("app/admin.py", "approved_mail_send"), ("app/admin.py", "mail_self_test"),
                                         ("app/admin.py", "monitor_alert_mail")}), sites
    src = open(os.path.join(ROOT, "app", "monitor.py"), encoding="utf-8").read()
    assert "gmail_send" not in src and "unledgered_mail" not in src


# ------------------------------------------------------------------ idempotency and concurrency
def test_a_restored_request_approved_again_is_replayed_never_resent(gm):
    """The same request (same key) approved again after its requests file was rolled back: the ledger replays the
    recorded receipt; Gmail is not called again."""
    c, g = gm
    r = _req()
    assert _approve(c, r["id"]).status_code == 200 and len(g.sent) == 1
    first = approvals.get(r["id"])["result"]
    _back_to_pending(r["id"])
    resp = _approve(c, r["id"])
    assert resp.status_code == 200, resp.text
    again = approvals.get(r["id"])["result"]
    assert again["replayed"] is True and again["id"] == first["id"] and len(g.sent) == 1


def test_a_restored_in_doubt_request_approved_again_stays_in_doubt(gm):
    c, g = gm
    g.send_mode, g.search_mode = "accept:500", "fail"
    r = _req()
    assert _approve(c, r["id"]).status_code == 409 and _row(r["id"])["status"] == "unknown"
    _back_to_pending(r["id"])
    g.send_mode, g.search_mode = "ok", "ok"
    assert _approve(c, r["id"]).status_code == 409
    assert _status(r["id"]) == "in_doubt" and len(g.sent) == 1


def test_a_changed_payload_after_approval_is_refused(gm):
    """The ledger slot is the request's: another content under the same request id is not sent."""
    c, g = gm
    r = _req()
    assert _approve(c, r["id"]).status_code == 200
    _back_to_pending(r["id"])
    with approvals._LOCKED():
        d = approvals._load()
        next(x for x in d["requests"] if x["id"] == r["id"])["payload"]["to"] = "other@example.org"
        approvals._save(d)
    assert _approve(c, r["id"]).status_code == 409
    assert _status(r["id"]) == "in_doubt" and len(g.sent) == 1


def test_a_payload_changed_after_the_claim_is_not_sent_by_the_builtin(gm, monkeypatch):
    """Defense in depth below the ledger: the builtin sends only the payload whose hash the executor passed."""
    c, g = gm
    r = _req()
    real = approvals.start

    def start_then_tamper(rid):
        out = real(rid)
        with approvals._LOCKED():
            d = approvals._load()
            next(x for x in d["requests"] if x["id"] == rid)["payload"]["to"] = "other@example.org"
            approvals._save(d)
        return out
    monkeypatch.setattr(approvals, "start", start_then_tamper)
    resp = _approve(c, r["id"])
    assert resp.status_code == 502 and _status(r["id"]) == "failed"
    assert approvals.get(r["id"])["result"]["sent"] is False and not g.sent and not g.queries
    assert _row(r["id"])["status"] == "failed"


def test_a_ledger_receipt_of_another_request_is_never_accepted(gm, monkeypatch):
    c, g = gm
    r = _req()

    async def other_receipt(spec, args, execute):
        tool_contract.LAST_STATUS.set("replayed")
        return json.dumps({"request_id": "req_ffffffffffff", "message_id": "x", "verification": "confirmed"})
    monkeypatch.setattr(tool_contract, "run", other_receipt)
    assert _approve(c, r["id"]).status_code == 409
    assert _status(r["id"]) == "in_doubt" and not g.sent


def test_two_concurrent_executions_of_one_request_send_once(gm, monkeypatch):
    """Two executions of the same request at the same time (claim bypassed: both see it executing): the ledger lets
    one run; the other is in_doubt (the slot is started), never a second send."""
    c, g = gm
    r = _req()
    approvals.claim(r["id"], "o")
    approvals.start(r["id"])
    gate, entered = threading.Event(), threading.Event()
    real = admin.gmail_send

    async def slow(*a, **k):
        entered.set()
        await asyncio.to_thread(gate.wait, 5)
        return await real(*a, **k)
    monkeypatch.setattr(admin, "gmail_send", slow)
    monkeypatch.setattr(approvals, "start", lambda rid: approvals.get(rid))

    async def both():
        a = asyncio.create_task(admin._execute_mail_request(approvals.get(r["id"])))
        await asyncio.to_thread(entered.wait, 5)
        b = asyncio.create_task(admin._execute_mail_request(approvals.get(r["id"])))
        res = await asyncio.gather(b, return_exceptions=True)
        gate.set()
        return res + await asyncio.gather(a, return_exceptions=True)
    rb, ra = asyncio.run(both())
    assert isinstance(rb, Exception) and getattr(rb, "status_code", 0) == 409
    assert len(g.sent) == 1


def test_concurrent_approvals_send_once(gm):
    c, g = gm
    r = _req()
    out = []

    def go():
        out.append(_approve(c, r["id"]).status_code)
    ts = [threading.Thread(target=go) for _ in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert sorted(out).count(200) == 1 and len(g.sent) == 1


# ------------------------------------------------------------------ outcomes recorded in the ledger
@pytest.mark.parametrize("mode", ["accept:500", "accept:503", "drop", "noid"])
def test_unclear_answers_are_unknown_in_the_ledger_and_in_doubt(gm, mode):
    c, g = gm
    g.send_mode, g.search_mode = mode, "fail"
    r = _req()
    assert _approve(c, r["id"]).status_code == 409
    assert _status(r["id"]) == "in_doubt" and _row(r["id"])["status"] == "unknown" and len(g.sent) == 1


@pytest.mark.parametrize("mode,ok", [("refuse:400", False), ("refuse:403", False), ("connect", False)])
def test_definite_refusals_are_failed_in_both(gm, mode, ok):
    c, g = gm
    g.send_mode = mode
    r = _req()
    assert _approve(c, r["id"]).status_code == 502
    st = approvals.get(r["id"])
    assert st["status"] == "failed" and st["result"]["sent"] is False and _row(r["id"])["status"] == "failed"


@pytest.mark.parametrize("who", ["recipient", "sender"])
def test_a_matching_message_with_another_recipient_or_sender_is_in_doubt(gm, who):
    c, g = gm
    g.send_mode = "accept:500"
    r = _req()
    mid = admin.request_message_id(r["id"])
    g.store.clear()
    frm, to = (ACCOUNT, "other@example.org") if who == "recipient" else ("other@example.org", TO)

    def hook(g, k):  # Gmail kept a message with our Message-ID but other headers
        for gid in list(g.store):
            g.store[gid] = _raw(mid, frm, to)
    g.on_search = hook
    assert _approve(c, r["id"]).status_code == 409
    assert _status(r["id"]) == "in_doubt" and _row(r["id"])["status"] == "unknown" and len(g.sent) == 1


def test_not_found_after_the_window_is_in_doubt(gm):
    c, g = gm
    g.send_mode, g.search_mode = "accept:503", "hide"
    r = _req()
    assert _approve(c, r["id"]).status_code == 409
    assert len(g.queries) == len(admin.MAIL_LOOKUP_DELAYS)
    assert _status(r["id"]) == "in_doubt" and "not found" in approvals.get(r["id"])["result"]["why"]


def test_ledger_unavailable_sends_nothing_and_fails(gm, monkeypatch):
    c, g = gm

    async def down():
        raise effects.LedgerUnavailable("down")
    monkeypatch.setattr(effects, "backend", down)
    r = _req()
    assert _approve(c, r["id"]).status_code == 503
    st = approvals.get(r["id"])
    assert st["status"] == "failed" and st["result"]["sent"] is False and not g.sent


def test_the_contract_timeout_is_unknown_never_failed(gm, monkeypatch):
    c, g = gm

    async def slow(*a, **k):
        await asyncio.sleep(5)
    monkeypatch.setattr(admin, "gmail_send", slow)
    spec = tool_registry.get("approved_mail_send")
    c0 = tool_contract.contract_of(spec)
    monkeypatch.setattr(tool_contract, "contract_of", lambda s: c0.__class__(**{**c0.__dict__, "timeout_s": 0.2})
                        if s.name == "approved_mail_send" else c0)
    r = _req()
    assert _approve(c, r["id"]).status_code == 409
    assert _status(r["id"]) == "in_doubt" and _row(r["id"])["status"] == "unknown"


# ------------------------------------------------------------------ reconciliation by Message-ID only
def test_reconcile_after_restart_settles_by_message_id_without_a_second_send(gm):
    from fastapi.testclient import TestClient
    from app.main import app
    c, g = gm
    g.send_mode, g.search_mode = "accept:500", "hide"
    r = _req()
    assert _approve(c, r["id"]).status_code == 409 and len(g.sent) == 1
    g.search_mode = "ok"  # Gmail's index caught up; the service restarts
    with TestClient(app) as c2:
        resp = c2.post(f"/api/admin/requests/{r['id']}/reconcile", headers=H)
        assert resp.status_code == 200, resp.text
    st = approvals.get(r["id"])
    assert st["status"] == "done" and st["result"]["state"] == "confirmed" and st["result"]["in_doubt_result"]
    assert st["result"]["request_id"] == r["id"] and st["result"]["effect_key"] == admin.mail_request_effect_key(r["id"])
    assert _row(r["id"])["status"] == "done" and json.loads(_row(r["id"])["result"])["request_id"] == r["id"]
    assert len(g.sent) == 1


@pytest.mark.parametrize("search", ["hide", "fail", "badjson"])
def test_reconcile_without_proof_stays_in_doubt(gm, search):
    c, g = gm
    g.send_mode, g.search_mode = "accept:500", "hide"
    r = _req()
    assert _approve(c, r["id"]).status_code == 409
    g.search_mode = search
    assert c.post(f"/api/admin/requests/{r['id']}/reconcile", headers=H).status_code == 409
    assert _status(r["id"]) == "in_doubt" and _row(r["id"])["status"] == "unknown" and len(g.sent) == 1


def test_reconcile_with_a_wrong_recipient_stays_in_doubt(gm):
    c, g = gm
    g.send_mode, g.search_mode = "accept:500", "hide"
    r = _req()
    assert _approve(c, r["id"]).status_code == 409
    gid = next(iter(g.store))
    g.store[gid] = _raw(_msg(g.store[gid])["Message-ID"], ACCOUNT, "other@example.org")
    g.search_mode = "ok"
    assert c.post(f"/api/admin/requests/{r['id']}/reconcile", headers=H).status_code == 409
    assert _status(r["id"]) == "in_doubt" and len(g.sent) == 1


def test_reconcile_only_for_in_doubt_mail(gm):
    c, g = gm
    r = _req()
    assert c.post(f"/api/admin/requests/{r['id']}/reconcile", headers=H).status_code == 409  # pending
    assert _approve(c, r["id"]).status_code == 200
    assert c.post(f"/api/admin/requests/{r['id']}/reconcile", headers=H).status_code == 409  # done
    assert len(g.sent) == 1
