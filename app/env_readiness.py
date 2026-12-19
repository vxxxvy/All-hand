"""Environment readiness gate, A–H (directive section 12, docs/environment/READINESS.md).

Reads ``docs/environment/readiness/gates.json`` (one entry per checklist item: PASS / FAIL / UNVERIFIED, evidence
references) and ``docs/environment/readiness/owner-approval.json`` (absent until the owner signs off) and returns
exactly one verdict:

  ENVIRONMENT_READY      every item PASS with at least one evidence reference, AND a valid owner approval that names
                         the gates file's SHA-256 (so an approval cannot be reused after the evidence changes);
  ENVIRONMENT_NOT_READY  anything else. A FAIL or UNVERIFIED anywhere, a PASS without evidence, or a missing,
                         stale or self-approved owner approval.

Deterministic, offline, no model. UNVERIFIED is never promoted. Exit code: 0 READY, 1 NOT READY, 2 invalid file.
The worker (app/oss_controller.py) refuses every real import unless this returns ENVIRONMENT_READY.
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GATES = ROOT / "docs/environment/readiness/gates.json"
APPROVAL = ROOT / "docs/environment/readiness/owner-approval.json"
OWNER = "reeveero-tech"
STATUSES = ("PASS", "FAIL", "UNVERIFIED")
REQUIRED_GATES = tuple("ABCDEFGH")
CRITICAL_GATES = ("B", "C", "D")
READY, NOT_READY = "ENVIRONMENT_READY", "ENVIRONMENT_NOT_READY"


class ReadinessInputError(ValueError):
    pass


def load_gates(path: Path = GATES) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    gates = data.get("gates") if isinstance(data, dict) else None
    if not isinstance(gates, dict):
        raise ReadinessInputError("gates.json must have a 'gates' object")
    missing = [g for g in REQUIRED_GATES if g not in gates]
    if missing:
        raise ReadinessInputError(f"gates missing: {missing}")
    for g, items in gates.items():
        if not isinstance(items, list) or not items:
            raise ReadinessInputError(f"gate {g} must list its items")
        for it in items:
            if not isinstance(it, dict) or it.get("status") not in STATUSES or not it.get("item"):
                raise ReadinessInputError(f"gate {g}: every item needs 'item' and a status in {STATUSES}")
            if not isinstance(it.get("evidence", []), list):
                raise ReadinessInputError(f"gate {g}: 'evidence' must be a list")
    return data


def evaluate(gates_data: dict, approval: dict | None, gates_sha256: str) -> dict:
    problems: list[str] = []
    per_gate = {}
    for g in REQUIRED_GATES:
        items = gates_data["gates"][g]
        counts = {s: 0 for s in STATUSES}
        for it in items:
            counts[it["status"]] += 1
            if it["status"] == "PASS" and not it.get("evidence"):
                problems.append(f"{g}: PASS without evidence: {it['item']}")
            elif it["status"] != "PASS":
                problems.append(f"{g}: {it['status']}: {it['item']}")
        per_gate[g] = {**counts, "pass": counts["PASS"] == len(items) and not any(
            p.startswith(f"{g}: PASS without") for p in problems), "critical": g in CRITICAL_GATES}
    if approval is None:
        problems.append("owner approval: absent")
    else:
        if approval.get("approved_by") != OWNER:
            problems.append(f"owner approval: approved_by must be {OWNER}")
        if approval.get("gates_sha256") != gates_sha256:
            problems.append("owner approval: stale (gates.json changed after approval)")
        if not str(approval.get("approval_ref", "")).strip():
            problems.append("owner approval: approval_ref missing")
        if approval.get("decision") != "approve-first-real-import":
            problems.append("owner approval: decision must be approve-first-real-import")
    return {"verdict": READY if not problems else NOT_READY, "gates": per_gate, "problems": problems,
            "gates_sha256": gates_sha256}


def current(gates_path: Path = GATES, approval_path: Path = APPROVAL) -> dict:
    raw = gates_path.read_bytes()
    approval = json.loads(approval_path.read_text(encoding="utf-8")) if approval_path.exists() else None
    return evaluate(load_gates(gates_path), approval, hashlib.sha256(raw).hexdigest())


def is_ready(gates_path: Path = GATES, approval_path: Path = APPROVAL) -> bool:
    try:
        return current(gates_path, approval_path)["verdict"] == READY
    except Exception:
        return False  # any doubt is NOT READY


def main(argv=None) -> int:
    try:
        r = current()
    except (ReadinessInputError, OSError, json.JSONDecodeError) as e:
        print(f"env_readiness: invalid input: {e}", file=sys.stderr)
        return 2
    print(r["verdict"])
    for g, s in r["gates"].items():
        print(f"  Gate {g}: PASS {s['PASS']}  FAIL {s['FAIL']}  UNVERIFIED {s['UNVERIFIED']}"
              f"{'  (critical)' if s['critical'] else ''}")
    print(f"  open items: {len(r['problems'])}")
    return 0 if r["verdict"] == READY else 1


if __name__ == "__main__":
    sys.exit(main())
