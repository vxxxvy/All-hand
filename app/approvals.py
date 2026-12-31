"""AGOS Requests (طلبات AGOS): actions with outside effects wait here for the owner's explicit approval.

An agent never sends mail itself. The `request_email` tool only files a request: recipient, subject and body exactly as
they will be sent. The owner sees it in Settings → AGOS Requests and approves or rejects it; only approval executes it,
and it executes the stored payload, not anything recomputed later. Each request moves one way through
pending → approved → done | failed | in_doubt, or pending → rejected, under a lock, so one approval sends at most one
message. in_doubt: the external action may have happened and nothing proves either way (app/admin.py,
_execute_mail_request); it is final here and never retried automatically.

Every kind that executes (all but effect.review, which only records the owner's decision) adds a durable step before
it acts: approved → executing (start(), fsynced, with a lease longer than the execution budget) → done | failed |
in_doubt. A process killed in between leaves the request approved or executing; recover_stale() (at startup and every
minute, app/main.py) closes it once its lease has passed, per kind, never by executing again:
- effect.review: nothing executes → done (reviewed, executed: false);
- approved by this code (claim_v=3; claim_v=2 for mail.send) but never executing: nothing was executed (execution
  starts only after the executing record is on disk) → failed, with the reason;
- executing (or approved by older code, which had no executing step for that kind): crash_effect() says whether it can
  have changed anything outside AGOS. No (browser.session_read; a tool.call whose recorded AND registered side effect
  is read/compute) → failed (interrupted, no external effect); otherwise (mail, WhatsApp, account registration, tool
  promotion, any other tool) → in_doubt: the owner decides, nothing is retried.
A late finish() after recovery keeps the recovered status and only records the late result (owner decides).

Storage: one JSON file next to the vault (`AGOS_REQUESTS_PATH`, default /data/vault/requests.json, mode 600). It is a
file, not a DB table, so it needs no production migration. Limits: 50 pending requests overall and 3 per run, so a
public visitor's tasks cannot flood the owner's queue.

Kinds: KINDS. A `tool.call` request (a tool in the approval tier, see app/tool_registry.py) stores the tool name, the
exact arguments and their sha256; approval executes exactly those arguments once, after re-checking that the tool still
exists and is not forbidden, inside the effects ledger under the request's own slot (approved_call_chain): a guarded
tool (message / money / write_external) is replayed, never repeated, and an unknown outcome is in_doubt.
"""
from __future__ import annotations

import contextvars
import json
import os
import re
import secrets
import tempfile
import threading
import time

from . import ports

RUN_ID: contextvars.ContextVar[str] = contextvars.ContextVar("approvals_run_id", default="")
KINDS = {"mail.send": "إرسال بريد", "tool.call": "تشغيل أداة", "browser.session_read": "قراءة بجلسة متصفح مصرّح بها",
         "whatsapp.send": "رسالة واتساب", "effect.review": "مراجعة إجراء خارجي لم يُكرَّر",
         "account.register": "تسجيل حساب خدمة", "tool.promote": "ترقية أداة مولّدة"}
# Kinds whose approval records the owner's decision and executes nothing (app/effects.py: replay_conflict, in_doubt).
REVIEW_ONLY = ("effect.review",)
# Kinds whose payload check lives in the module that owns them (outside the orchestrator set); each registers it with
# ports.register_approval_kind at start-up. An unregistered one is refused (fail closed).
_EXTERNAL_KINDS = ("browser.session_read", "account.register", "tool.promote", "whatsapp.send")
# The approved kinds that act outside the requests file, each executed ONLY as its owner-action builtin: app/admin.py
# _gateway_run → tool_registry.run_owner_action → tool_contract.run (schema, limits, usage line) → the effects ledger
# under a key derived from the request id (guarded side effects record their intent before acting; a resumed or
# re-approved request is replayed or held, never executed twice). mail.send has its own builtin (approved_mail_send)
# and tool.call goes through tool_registry.execute_approved. The executor of each kind calls require_gateway(kind)
# first, so a direct call (not inside its builtin, i.e. not admitted by the registry) refuses and does nothing.
GATEWAY_TOOLS = {"browser.session_read": "approved_session_read", "account.register": "approved_account_register",
                 "tool.promote": "approved_tool_promote", "whatsapp.send": "approved_whatsapp_send"}
MAX_TOOL_ARGS = 20_000
MAX_PENDING, MAX_PER_RUN, KEEP = 50, 3, 500
_DROPPABLE = ("done", "failed", "rejected")  # closed for good: nothing executes or waits on them any more
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9.\-]{1,190}\.[A-Za-z]{2,24}$")
_TLOCK = threading.Lock()


class _Locked:
    """The requests file is changed by more than one process (the app, a resumer, tests): load-change-save runs under
    a thread lock and an flock on a sibling lock file, so two processes never both miss the other's new request."""
    def __enter__(self):
        _TLOCK.acquire()
        try:
            import fcntl  # noqa: PLC0415
            p = path() + ".lock"
            os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
            self.fd = os.open(p, os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(self.fd, fcntl.LOCK_EX)
        except BaseException:
            self.fd = None
            _TLOCK.release()
            raise
        return self

    def __exit__(self, *exc):
        try:
            if self.fd is not None:
                os.close(self.fd)  # releases the flock
        finally:
            _TLOCK.release()


def _LOCKED():
    return _Locked()


class ApprovalError(Exception):
    pass


def path() -> str:
    return os.environ.get("AGOS_REQUESTS_PATH") or os.path.join(
        os.path.dirname(os.environ.get("AGOS_VAULT_PATH", "/data/vault/vault.json")), "requests.json")


def enabled() -> bool:
    d = os.path.dirname(path()) or "."
    return os.path.isdir(d) and os.access(d, os.W_OK)


def _load() -> dict:
    try:
        with open(path(), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) and isinstance(d.get("requests"), list) else {"requests": []}
    except FileNotFoundError:
        return {"requests": []}
    except (OSError, ValueError) as e:
        raise ApprovalError("store_unreadable") from e


def _save(d: dict) -> None:
    """Atomic and durable: write a temp file, fsync it, rename it over the store, fsync the directory. Any failure of
    these steps (including the directory fsync) raises ApprovalError("store_not_durable"): the caller must treat the
    transition as not durable and start no external effect on it (fail closed, review of #511)."""
    p = path()
    try:
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(p) or ".", prefix=".req-")
    except OSError as e:
        raise ApprovalError("store_not_durable") from e
    replaced = False
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())  # on disk before any external effect that relies on this record
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)
        replaced = True
        dfd = os.open(os.path.dirname(p) or ".", os.O_RDONLY)  # the rename itself must be durable too
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError as e:
        if not replaced:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        raise ApprovalError("store_not_durable") from e
    except BaseException:
        if not replaced:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        raise


def validate_mail(payload: dict) -> dict:
    to = str(payload.get("to") or "").strip()
    subject = " ".join(str(payload.get("subject") or "").split())[:200]
    body = str(payload.get("body") or "").strip()
    if not EMAIL_RE.match(to):
        raise ApprovalError("bad_recipient")
    if not subject or not body:
        raise ApprovalError("missing_subject_or_body")
    if len(body) > 20_000:
        raise ApprovalError("body_too_long")
    return {"to": to, "subject": subject, "body": body}


def require_gateway(kind: str) -> None:
    """Raises ApprovalError("not_through_gateway") unless the tool registry admitted this kind's builtin (the gateway
    admission is opened only by app/tool_registry.py, inside tool_contract.run). Nothing has been done when it raises."""
    from . import tool_contract  # noqa: PLC0415
    tool = GATEWAY_TOOLS.get(kind)
    if not tool or tool_contract.GATEWAY.get() != tool:
        raise ApprovalError("not_through_gateway")


def args_sha(args) -> str:
    import hashlib
    return hashlib.sha256(json.dumps(args, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def validate_tool_call(payload: dict) -> dict:
    """A tool call waiting for the owner (app/tool_registry.py): the exact arguments that will run, and their hash."""
    tool = str(payload.get("tool") or "")
    args = payload.get("args")
    if not tool or len(tool) > 200:
        raise ApprovalError("bad_tool")
    if not isinstance(args, dict):
        raise ApprovalError("bad_args")
    try:
        size = len(json.dumps(args, ensure_ascii=False))
    except (TypeError, ValueError) as e:
        raise ApprovalError("bad_args") from e
    if size > MAX_TOOL_ARGS:
        raise ApprovalError("args_too_large")
    return {"tool": tool, "args": args, "args_sha": args_sha(args), "workspace": str(payload.get("workspace") or "")[:64],
            "source": str(payload.get("source") or "")[:80], "side_effect": str(payload.get("side_effect") or "")[:20],
            "spec_sha": str(payload.get("spec_sha") or "")[:64]}


def validate_effect_review(payload: dict) -> dict:
    """An external action that was not repeated and needs the owner: what it was, what changed (field names only)."""
    if not payload.get("tool") or not payload.get("ledger") or payload.get("kind") not in ("replay_conflict", "in_doubt"):
        raise ApprovalError("bad_review")
    names = lambda xs: [str(x)[:120] for x in (xs or [])][:50]  # noqa: E731
    return {"tool": str(payload["tool"])[:200], "side_effect": str(payload.get("side_effect") or "")[:20],
            "kind": payload["kind"], "ledger": str(payload["ledger"])[:16], "chain": str(payload.get("chain") or "")[:64],
            "task": str(payload.get("task") or "")[:64], "first_run": str(payload.get("first_run") or "")[:64],
            "status": str(payload.get("status") or "")[:20], "changed": names(payload.get("changed")),
            "material": names(payload.get("material")), "known": bool(payload.get("known")),
            "previous_result": str(payload.get("previous_result") or "")[:2000]}


def create(kind: str, title: str, payload: dict, run_id: str = "", source: str = "agent") -> dict:
    if kind not in KINDS:
        raise ApprovalError("bad_kind")
    if kind == "mail.send":
        payload = validate_mail(payload)
    elif kind == "tool.call":
        payload = validate_tool_call(payload)
    elif kind == "effect.review":
        payload = validate_effect_review(payload)
    elif kind in _EXTERNAL_KINDS:  # checked by the module that owns the kind, installed at start-up (app/ports.py)
        h = ports.approval_kind(kind)
        if h is None:  # fail closed: nobody installed the check of this kind
            raise ApprovalError("kind_not_installed")
        payload = h["validate"](payload)
        if "title" in h:
            title = h["title"](payload)
    with _LOCKED():
        d = _load()
        pending = [r for r in d["requests"] if r["status"] == "pending"]
        if kind == "tool.call":  # the same call asked again by the same run is the same request
            same = next((r for r in pending if r["kind"] == kind and r.get("run_id") == run_id[:64]
                         and r["payload"].get("tool") == payload["tool"]
                         and r["payload"].get("args_sha") == payload["args_sha"]), None)
            if same:
                return dict(same, duplicate=True)
        if kind in ("account.register", "tool.promote"):  # one open decision per operation
            same = next((r for r in pending if r["kind"] == kind and r["payload"].get("op_id") == payload["op_id"]), None)
            if same:
                return dict(same, duplicate=True)
        if kind == "effect.review":  # one per ledger slot, however often it is reported, pending or decided
            same = next((r for r in d["requests"] if r["kind"] == kind
                         and r["payload"].get("ledger") == payload["ledger"]), None)
            if same:
                return dict(same, duplicate=True)
        if len(pending) >= MAX_PENDING:
            raise ApprovalError("queue_full")
        # a review never executes anything: the per-run cap (meant for actions) does not hide it from the owner
        if kind not in REVIEW_ONLY and run_id and sum(1 for r in pending if r.get("run_id") == run_id) >= MAX_PER_RUN:
            raise ApprovalError("run_limit")
        r = {"id": "req_" + secrets.token_hex(6), "kind": kind, "title": " ".join(str(title).split())[:200],
             "payload": payload, "run_id": run_id[:64], "source": source[:20], "status": "pending",
             "created": int(time.time()), "decided": None, "decided_by": "", "result": None}
        d["requests"].append(r)
        # Keep the newest KEEP entries, but drop only closed history (D-0061): never a request that is pending,
        # approved or executing (its effect is under way: finish() must find it) or in_doubt (the owner decides)
        if len(d["requests"]) > KEEP:
            done = [x for x in d["requests"] if x["status"] in _DROPPABLE]
            drop = {x["id"] for x in done[: len(d["requests"]) - KEEP]}
            d["requests"] = [x for x in d["requests"] if x["id"] not in drop]
        _save(d)
    for hook in list(HOOKS):  # Telegram: the owner hears about a new request at once
        try:
            hook(dict(r))
        except Exception:  # noqa: BLE001 - a notifier must never block filing the request
            pass
    return r


HOOKS: list = []  # callables(request) told about every new request


def listing(status: str = "") -> list[dict]:
    rs = _load()["requests"]
    return [r for r in reversed(rs) if not status or r["status"] == status]


def get(req_id: str) -> dict | None:
    return next((dict(r) for r in _load()["requests"] if r["id"] == req_id), None)


def counts() -> dict:
    out: dict[str, int] = {}
    for r in _load()["requests"]:
        out[r["status"]] = out.get(r["status"], 0) + 1
    return out


def claim(req_id: str, actor: str) -> dict:
    """pending → approved, atomically; the caller then executes and calls finish(). A second claim fails."""
    with _LOCKED():
        d = _load()
        r = next((x for x in d["requests"] if x["id"] == req_id), None)
        if not r:
            raise ApprovalError("not_found")
        if r["status"] != "pending":
            raise ApprovalError("not_pending")
        now = time.time()
        r.update(status="approved", decided=int(now), decided_by=actor[:20], claim_v=CLAIM_V,
                 lease_until=round(now + lease_seconds(), 3))
        _save(d)
        return dict(r)


def lease_seconds() -> float:
    """How long an approved/executing request may stay open before recover_stale() closes it. The executor's own
    timeout (admin.MAIL_EXEC_TIMEOUT) is well below it, so a live execution is never recovered under it."""
    try:
        return max(1.0, float(os.environ.get("AGOS_REQUEST_LEASE_S", "300")))
    except ValueError:
        return 300.0


def start(req_id: str, lease_s: float | None = None) -> dict:
    """approved → executing, durably, right before the external effect. Raises ApprovalError("not_approved") if the
    request is not (any more) approved: then nothing may be sent. `lease_s`: the execution budget of this request
    (above lease_seconds() for long tools, app/admin.py exec_budget), so a live execution is never recovered under
    it."""
    with _LOCKED():
        d = _load()
        r = next((x for x in d["requests"] if x["id"] == req_id), None)
        if not r:
            raise ApprovalError("not_found")
        if r["status"] != "approved":
            raise ApprovalError("not_approved")
        now = time.time()
        r.update(status="executing", started=round(now, 3),
                 lease_until=round(now + max(lease_seconds(), float(lease_s or 0)), 3))
        _save(d)
        return dict(r)


def finish(req_id: str, ok: bool, result: dict, *, in_doubt: bool = False) -> dict:
    """approved | executing → done | failed | in_doubt. `in_doubt` (with ok=False): the outcome is unknown, not a
    failure. If recover_stale() already closed the request, its status stays and the result is kept as late_result."""
    with _LOCKED():
        d = _load()
        r = next(x for x in d["requests"] if x["id"] == req_id)
        if r["status"] not in ("approved", "executing"):
            r["late_result"] = {"ok": ok, "in_doubt": in_doubt, "result": result, "at": int(time.time())}
            _save(d)
            return dict(r)
        r.update(status="done" if ok else ("in_doubt" if in_doubt else "failed"), result=result,
                 finished=int(time.time()))
        _save(d)
        return dict(r)


# claim_v: 2 = mail.send has a durable executing step (#511); 3 = every executing kind has one (approvals recovery for
# all kinds). An "approved" request of claim_v 3 was provably never started: nothing was executed.
CLAIM_V = 3
RECOVER_KINDS = tuple(KINDS)
# What a request left `executing` by a stopped process may have done, per kind (or per tool side effect for
# tool.call). "none": nothing outside AGOS can have changed (a read or a sandboxed computation) → failed;
# anything else → in_doubt (the owner decides; never re-executed automatically).
_NO_EXTERNAL_EFFECT = ("read", "compute")


def crash_effect(r: dict) -> str:
    """'none' if a stopped execution of this request cannot have changed anything outside AGOS, else 'possible'."""
    kind, p = r.get("kind"), r.get("payload") or {}
    if kind == "browser.session_read":  # one read-only render with the owner's session
        return "none"
    if kind == "tool.call" and p.get("side_effect") in _NO_EXTERNAL_EFFECT:
        try:  # the request's record AND the tool as registered now must both say so
            from . import tool_registry
            spec = tool_registry.get(str(p.get("tool") or ""))
        except Exception:  # noqa: BLE001 - cannot tell: assume it could have acted
            return "possible"
        if spec is not None and spec.side_effect in _NO_EXTERNAL_EFFECT:
            return "none"
    return "possible"


def _resolve(r: dict) -> tuple[str, dict] | None:
    """Kinds whose own durable record says what a stopped execution did (read-only): account.register reads its
    registration operation (app/accounts.py registration_outcome). None: decide by crash_effect()."""
    if r.get("kind") != "account.register":
        return None
    outcome = (ports.approval_kind("account.register") or {}).get("outcome")
    if outcome is None:  # fail closed: the registration record cannot be read, so the effect is unknown
        return "in_doubt", {"why": "registration unreadable: accounts not installed"}
    try:
        return outcome(str((r.get("payload") or {}).get("op_id") or ""))
    except Exception as e:  # noqa: BLE001
        return "in_doubt", {"why": f"registration unreadable: {type(e).__name__}"}


def _never_started(r: dict) -> bool:
    """approved (not executing) by code that always records `executing` before acting: nothing was executed."""
    v = r.get("claim_v") or 0
    return r["status"] == "approved" and (v >= 3 or (v == 2 and r.get("kind") == "mail.send"))


def recover_stale(now: float | None = None, kinds: tuple = RECOVER_KINDS) -> list[dict]:
    """Close the requests a stopped process left open (see the module doc). Never executes or resends anything.
    Returns the requests it changed. Per request whose lease has passed:
    - a review (effect.review): the owner's decision was recorded by the claim; nothing executes → done;
    - approved and provably never started (_never_started) → failed, executed: false;
    - executing (or approved by older code without an executing step for this kind): crash_effect() 'none' →
      failed (interrupted; no external effect by class); 'possible' → in_doubt."""
    now = time.time() if now is None else now
    changed, after = [], []
    with _LOCKED():
        d = _load()
        for r in d["requests"]:
            if r.get("kind") not in kinds or r["status"] not in ("approved", "executing"):
                continue
            lease = r.get("lease_until")
            if lease is None:  # approved by older code: no lease, measured from the decision
                lease = (r.get("decided") or 0) + lease_seconds()
            if lease > now:
                continue
            mail = r.get("kind") == "mail.send"
            if r.get("kind") in REVIEW_ONLY:
                r.update(status="done", finished=int(now), result={
                    "reviewed": True, "executed": False, "recovered": True,
                    "evidence": "a review executes nothing; the decision was recorded when it was claimed"})
            elif _never_started(r):
                res = {"error": "interrupted after approval, before execution started", "executed": False,
                       "recovered": True, "evidence": "no executing record: execution starts only after it"}
                if mail:
                    res.update(error="interrupted after approval, before the send was attempted", sent=False,
                               evidence="no executing record: the send is attempted only after it")
                r.update(status="failed", finished=int(now), result=res)
            elif (res := _resolve(r)) is not None:
                outcome, ev = res
                if outcome == "done":
                    r.update(status="done", finished=int(now), result={
                        "recovered": True, "executed": True, "evidence": ev,
                        "why": "the registration operation records the completed step (hand-off open)"})
                elif outcome in ("failed", "not_started"):
                    r.update(status="failed", finished=int(now), result={
                        "error": f"process stopped while {r['status']}", "recovered": True,
                        "executed": False if outcome == "not_started" else "failed", "evidence": ev})
                else:
                    r.update(status="in_doubt", finished=int(now), result={
                        "why": f"process stopped while {r['status']}: a registration step may have taken effect",
                        "recovered": True, "unclear_answer": "process stopped", "evidence": ev})
                    after.append(ev.get("op_id") or (r.get("payload") or {}).get("op_id", ""))
            elif crash_effect(r) == "none":
                r.update(status="failed", finished=int(now), result={
                    "error": f"process stopped while {r['status']}", "executed": "interrupted", "recovered": True,
                    "external_effect": False, "evidence": "read-only or sandboxed: no effect outside AGOS"})
            else:
                why = (f"process stopped while {r['status']}: the message may have been sent" if mail else
                       f"process stopped while {r['status']}: the action may have taken effect")
                r.update(status="in_doubt", finished=int(now), result={
                    "why": why, "recovered": True, "unclear_answer": "process stopped"})
            changed.append(dict(r))
        if changed:
            _save(d)
    for op_id in after:  # outside the requests lock: the operation is marked in_doubt too (best effort)
        if op_id:
            mark = (ports.approval_kind("account.register") or {}).get("mark_in_doubt")
            if mark is None:  # the request itself is already in_doubt; the operation record is unreachable
                continue
            mark(op_id, "approval request recovered as in_doubt")
    return changed


def reconcile(req_id: str, result: dict, actor: str) -> dict:
    """in_doubt → done for a mail.send settled afterwards by a verified Gmail proof (admin.reconcile_request). Nothing
    is executed. The earlier in_doubt result is kept beside the new receipt."""
    with _LOCKED():
        d = _load()
        r = next((x for x in d["requests"] if x["id"] == req_id), None)
        if not r:
            raise ApprovalError("not_found")
        if r.get("kind") != "mail.send" or r["status"] != "in_doubt":
            raise ApprovalError("not_in_doubt")
        r.update(status="done", reconciled=int(time.time()), reconciled_by=actor[:20],
                 result={**result, "in_doubt_result": r.get("result")})
        _save(d)
        return dict(r)


def reject(req_id: str, actor: str, reason: str = "") -> dict:
    with _LOCKED():
        d = _load()
        r = next((x for x in d["requests"] if x["id"] == req_id), None)
        if not r:
            raise ApprovalError("not_found")
        if r["status"] != "pending":
            raise ApprovalError("not_pending")
        r.update(status="rejected", decided=int(time.time()), decided_by=actor[:20],
                 result={"reason": " ".join(reason.split())[:300]})
        _save(d)
        return dict(r)


def status() -> dict:
    if not enabled():
        return {"enabled": False}
    try:
        return {"enabled": True, "counts": counts()}
    except ApprovalError as e:
        return {"enabled": True, "error": str(e)}


ERR_AR = {"bad_recipient": "عنوان المستلم غير صالح", "missing_subject_or_body": "الموضوع أو النص فارغ",
          "body_too_long": "النص أطول من 20 ألف حرف", "queue_full": "قائمة الطلبات ممتلئة (50 طلبًا بانتظار المالك)",
          "run_limit": "بلغت هذه المهمة حد 3 طلبات بانتظار الموافقة", "store_unreadable": "تعذّرت قراءة سجل الطلبات",
          "no_session": "لا توجد جلسة متصفح مصرّح بها وسارية لهذا النطاق",
          "domain_mismatch": "الرابط خارج نطاقات الجلسة المصرّح بها",
          "bad_tool": "اسم الأداة غير صالح", "bad_args": "مدخلات الأداة يجب أن تكون كائن JSON",
          "args_too_large": "مدخلات الأداة أكبر من 20 ألف حرف", "bad_review": "طلب مراجعة غير صالح",
          "not_approved": "تغيّرت حالة الطلب قبل التنفيذ؛ لم يُرسل شيء",
          "store_not_durable": "تعذّر حفظ سجل الطلبات على القرص بشكل دائم؛ لم يُنفَّذ شيء",
          "not_in_doubt": "الطلب ليس بنتيجة غير معروفة",
          "not_through_gateway": "تنفيذ مباشر خارج سجل الأدوات وعقدها وسجل الآثار مرفوض؛ لم يُنفَّذ شيء"}


async def request_email(spec) -> str:
    """Agent tool: files a mail.send request. It never sends anything."""
    try:
        d = json.loads(spec) if isinstance(spec, str) else dict(spec or {})
    except (ValueError, TypeError):
        return 'خطأ: المدخل يجب أن يكون {"to": "...", "subject": "...", "body": "..."}.'
    if not enabled():
        return "خطأ: مركز طلبات AGOS غير مفعّل على هذا الخادم؛ اكتب نص الرسالة في إجابتك فقط."
    try:
        r = create("mail.send", f"بريد إلى {d.get('to', '')}: {d.get('subject', '')}", d, RUN_ID.get())
    except ApprovalError as e:
        return f"خطأ: {ERR_AR.get(str(e), str(e))}."
    return (f"سُجّل الطلب {r['id']} في «طلبات AGOS» بانتظار موافقة المالك. لم يُرسل شيء بعد، "
            "ولا يُرسل إلا إذا وافق المالك. اذكر في إجابتك أن الرسالة بانتظار الموافقة، ولا تقل إنها أُرسلت.")
