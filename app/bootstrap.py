"""Start-up infrastructure: the tools directory and the integrity key, so a fresh checkout runs its tools.

Two things used to make a local run refuse every tool (fail closed, by design):

1. no writable data directory: the tool policy, the tool audit, the usage log and the receipt ledgers live next to
   the vault (AGOS_VAULT_PATH, default /data/vault/vault.json), and /data does not exist on a developer machine;
2. no integrity key: every durable receipt is HMAC-signed (app/receipts.py signer(), app/key_authority.py); with
   neither AGOS_BYOK_KEK nor an external authority there is no key, and nothing is written unsigned.

ensure() fixes both, and only where it is safe:

- the tools directory (AGOS_TOOLS_DIR, else the vault directory, exactly as app/tool_registry.py reads it) is created
  with mode 700 when missing, with its sub-directories (local/, oss/) and default files: tool_policy.json (no
  override: every tool keeps its reviewed default tier), tool_audit.json (empty) and tool_discovery.json (the runtime
  admission list of discovered tools, app/tool_loader.py). An existing file is never rewritten. tool_manifest.json
  (every tool with its description, schema, source and contract) is written right after, by discovery and by the
  start-up snapshot (app/tool_contract.py snapshot()).
- outside production (AGOS_ENV not production/prod), when the default /data/vault cannot be created, the data
  directory moves into the checkout: <repo>/data/vault (ignored by git). Production never moves: its volume is
  mounted at /data/vault.
- outside production, in the legacy key mode, without AGOS_BYOK_KEK: a development KEK is generated once
  (secrets.token_urlsafe(48)), kept in <data dir>/dev_kek (mode 600, outside git) and put in the process
  environment. Every key is then derived from it with HKDF exactly as from a real KEK (app/key_authority.py
  legacy_subkey). The log says loudly that it is a development key. In production nothing is generated: a missing
  KEK stays a refusal, and the external authority (AGOS_KEY_AUTHORITY=vault-transit, Vault/OpenBao Transit) is
  untouched.

ensure() runs in the app's start-up (app/main.py lifespan), never on import and never inside the test suite unless a
test calls it with its own paths. `python -m app.bootstrap` runs it by hand and prints the result.
"""
from __future__ import annotations

import json
import os
import secrets
import sys
import time

PROD_ENVS = ("production", "prod")
DEV_KEK_FILE = "dev_kek"
DEFAULT_VAULT = "/data/vault/vault.json"
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SUBDIRS = ("local", "oss")


def production() -> bool:
    """Fail-safe (independent review 2026-12-29, high): an UNSET or empty AGOS_ENV is production. Every production
    guarantee (independent verifier, no ephemeral stores, no generated keys, secure cookies ...) used to hang on a
    variable whose default was "dev" and that no deploy file set, so a server started without it ran unprotected.
    Only an explicit non-production name (dev, test, staging, ...) turns the guarantees off."""
    v = os.environ.get("AGOS_ENV", "").strip().lower()
    return not v or v in PROD_ENVS


STAGING_ENVS = ("staging", "stage")


def staging() -> bool:
    """AGOS_ENV names a staging environment (staging, stage, staging-eval, staging-…). AUDIT_24 G-M3: the reviewer rule
    (app.orchestrator.reviewer_policy_error) holds there as in production, since staging is where the system is
    measured; every other production guarantee keeps its own switch (production())."""
    v = os.environ.get("AGOS_ENV", "").strip().lower()
    return v in STAGING_ENVS or v.startswith("staging-") or v.startswith("staging_")


def env_explicit() -> bool:
    """/health reports whether the environment was named explicitly (the server .env sets AGOS_ENV=production, and
    scripts/deploy.sh refuses to deploy without it)."""
    return bool(os.environ.get("AGOS_ENV", "").strip())


def _can_use(d: str) -> bool:
    try:
        os.makedirs(d, mode=0o700, exist_ok=True)
    except OSError:
        return False
    return os.path.isdir(d) and os.access(d, os.W_OK)


def data_dir() -> str:
    return os.path.dirname(os.environ.get("AGOS_VAULT_PATH", DEFAULT_VAULT))


def tools_dir() -> str:
    from . import tool_registry  # noqa: PLC0415
    return tool_registry._dir()


def _ensure_data_dir(report: dict) -> None:
    if _can_use(data_dir()):
        return
    if production() or "AGOS_VAULT_PATH" in os.environ:
        report["warnings"].append(f"data directory {data_dir()} is not writable (left as configured: fail closed)")
        return
    local = os.path.join(REPO, "data", "vault")
    if _can_use(local):
        os.environ["AGOS_VAULT_PATH"] = os.path.join(local, "vault.json")
        report["moved_data_dir"] = local
        report["warnings"].append(f"{DEFAULT_VAULT} is not writable here: development data directory {local}")


def _write_default(path: str, doc: dict, report: dict) -> None:
    if os.path.exists(path):
        return
    from . import tool_registry  # noqa: PLC0415
    tool_registry.write_json(path, doc)
    report["created"].append(path)


def ensure_tools_dir(report: dict | None = None) -> dict:
    report = report if report is not None else {"created": [], "warnings": []}
    d = tools_dir()
    if not _can_use(d):
        report["warnings"].append(f"tools directory {d} is not writable: tools stay refused (fail closed)")
        report["tools_dir"] = d
        return report
    for sub in SUBDIRS:
        p = os.path.join(d, sub)
        if not os.path.isdir(p):
            os.makedirs(p, mode=0o755, exist_ok=True)
            report["created"].append(p)
    from . import tool_loader  # noqa: PLC0415
    _write_default(os.path.join(d, "tool_policy.json"), {"overrides": {}}, report)
    _write_default(os.path.join(d, "tool_audit.json"), {"audit": []}, report)
    _write_default(tool_loader.manifest_path(), tool_loader.empty_manifest(), report)
    report["tools_dir"] = d
    return report


def ensure_dev_key(report: dict | None = None) -> dict:
    report = report if report is not None else {"created": [], "warnings": []}
    from . import key_authority  # noqa: PLC0415
    try:
        external = key_authority.external()
    except key_authority.KeyAuthorityError:
        report["warnings"].append("AGOS_KEY_AUTHORITY is invalid: no key generated")
        return report
    if external:
        report["key"] = "external"  # Vault/OpenBao Transit: never replaced or shadowed
        return report
    if key_authority.legacy_kek():
        report["key"] = "kek"
        return report
    if production():
        report["key"] = "missing"
        report["warnings"].append("production without AGOS_BYOK_KEK: receipts and tools stay refused (fail closed)")
        return report
    p = os.path.join(data_dir(), DEV_KEK_FILE)
    kek = ""
    try:
        with open(p, encoding="utf-8") as f:
            kek = f.read().strip()
    except OSError:
        pass
    if len(kek) < 32:
        kek = secrets.token_urlsafe(48)
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(kek + "\n")
        report["created"].append(p)
    key_authority.install_dev_kek(kek)
    report["key"] = "dev"
    report["warnings"].append(f"DEVELOPMENT KEY in use ({p}): not a production key. Set AGOS_BYOK_KEK or "
                              "AGOS_KEY_AUTHORITY=vault-transit in production.")
    return report


def ensure() -> dict:
    """The whole start-up check; returns what it found and did (also printed to the log by the caller)."""
    report: dict = {"at": int(time.time()), "created": [], "warnings": [], "production": production()}
    _ensure_data_dir(report)
    ensure_dev_key(report)
    ensure_tools_dir(report)
    return report


def log(report: dict) -> None:
    for w in report.get("warnings", []):
        print(f"[bootstrap] WARNING: {w}", flush=True)
    if report.get("created"):
        print(f"[bootstrap] created: {', '.join(report['created'])}", flush=True)


def should_run() -> bool:
    """In the server, yes; inside pytest only when a test asks (it calls ensure() with its own paths)."""
    if os.environ.get("AGOS_BOOTSTRAP") == "0":
        return False
    return "pytest" not in sys.modules or os.environ.get("AGOS_BOOTSTRAP") == "1"


if __name__ == "__main__":
    r = ensure()
    print(json.dumps(r, ensure_ascii=False, indent=1))
