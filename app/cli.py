"""`agos` command line (owner operations on the server). `agos policy init` declares a fresh install of the tool
policy (audit 22, H-2: a fresh install is declared, not inferred from missing files); `agos policy status` prints the
policy's state. Run as `python -m app.cli ...` or `scripts/agos ...`."""
import argparse
import json
import sys


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="agos")
    sub = ap.add_subparsers(dest="cmd", required=True)
    pol = sub.add_parser("policy", help="the tool policy")
    psub = pol.add_subparsers(dest="action", required=True)
    init = psub.add_parser("init", help="declare a fresh install (an empty, signed policy)")
    init.add_argument("--force", action="store_true", help="declare it over an existing or lost policy")
    psub.add_parser("status", help="print the policy state")
    a = ap.parse_args(argv)
    from . import tool_registry  # noqa: PLC0415
    if a.action == "init":
        ok, msg = tool_registry.policy_init("owner", force=a.force)
        print(msg)
        return 0 if ok else 1
    print(json.dumps(tool_registry.policy_state(), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
