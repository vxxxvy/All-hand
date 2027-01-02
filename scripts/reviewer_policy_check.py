#!/usr/bin/env python3
"""Preflight of the staging-eval `real` job (AUDIT_24 G-M3): the reviewer rule of the orchestrator, checked on the
evaluation's own configuration before any case runs and before any model is called.

    AGOS_ENV=staging AGOS_EVAL_MODEL=... AGOS_EVAL_VERIFIER_BASE_URL=https://... AGOS_EVAL_VERIFIER_MODEL=... \\
        python scripts/reviewer_policy_check.py

The agents' model is AGOS_EVAL_BASE_URL (default https://openrouter.ai/api/v1, as scripts/staging_eval.py) and
AGOS_EVAL_MODEL; the reviewer is AGOS_EVAL_VERIFIER_BASE_URL / _MODEL / _VENDOR. No key is read: independence does
not depend on one, and nothing is sent anywhere. Exit 0 and "reviewer policy: independent ..." when
app.orchestrator.reviewer_policy_error accepts the pair in staging; exit 1 with its reason otherwise; exit 2 when
AGOS_ENV is not a staging name (the check would prove nothing) or a variable is missing."""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def main() -> int:
    from app.bootstrap import production, staging
    from app.llm import LLM, LLMConfig
    from app.orchestrator import config_vendor, reviewer_independent, reviewer_policy_error

    if production() or not staging():
        print(f"reviewer policy: AGOS_ENV={os.environ.get('AGOS_ENV', '')!r} is not a staging name", file=sys.stderr)
        return 2
    base = (os.environ.get("AGOS_EVAL_BASE_URL") or "https://openrouter.ai/api/v1").strip().rstrip("/")
    model = (os.environ.get("AGOS_EVAL_MODEL") or "").strip()
    vbase = (os.environ.get("AGOS_EVAL_VERIFIER_BASE_URL") or "").strip().rstrip("/")
    vmodel = (os.environ.get("AGOS_EVAL_VERIFIER_MODEL") or "").strip()
    missing = [k for k, v in (("AGOS_EVAL_MODEL", model), ("AGOS_EVAL_VERIFIER_BASE_URL", vbase),
                              ("AGOS_EVAL_VERIFIER_MODEL", vmodel)) if not v]
    if missing:
        print(f"reviewer policy: {', '.join(missing)} not set", file=sys.stderr)
        return 2
    if not vbase.startswith("https://"):
        print("reviewer policy: AGOS_EVAL_VERIFIER_BASE_URL must be https", file=sys.stderr)
        return 1
    agents = LLM(LLMConfig("byok", base, model, None, concurrency=1))
    vcfg = LLMConfig("platform", vbase, vmodel, None, concurrency=1)
    vcfg.declared_vendor = (os.environ.get("AGOS_EVAL_VERIFIER_VENDOR") or "").strip().lower()
    reviewer = LLM(vcfg)
    why = reviewer_policy_error(agents, reviewer)
    va, vb = config_vendor(agents.cfg) or "unknown", config_vendor(reviewer.cfg) or "unknown"
    if why or not reviewer_independent(agents, reviewer):
        print(f"reviewer policy: refused (agents `{model}` vendor {va}, reviewer `{vmodel}` vendor {vb}): {why}",
              file=sys.stderr)
        return 1
    print(f"reviewer policy: independent (agents `{model}` vendor {va}, reviewer `{vmodel}` vendor {vb})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
