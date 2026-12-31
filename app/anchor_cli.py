"""The rollback anchor's command line (ADR-0002), moved out of app/anchor.py: it drives the vault and the key
authority, which live outside the orchestrator set (review of #647, round 2: app/anchor.py imports only that set).
"""


def _cli(argv=None) -> int:
    """python -m app.anchor_cli --status | --init vault | --accept-restore vault --actor A --reason R
    --init seals an existing vault now (otherwise the first change does), so that an older copy is detected from
    this point on. A replayed closure certificate is not "accepted": run the inventory again
    (python -m app.key_migration --close-check --attest), which issues a new one chained to the anchor."""
    import argparse
    import json
    import sys
    p = argparse.ArgumentParser(prog="python -m app.anchor_cli")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--status", action="store_true")
    g.add_argument("--init", choices=["vault"])
    g.add_argument("--accept-restore", choices=["vault"])
    p.add_argument("--actor", default="")
    p.add_argument("--reason", default="")
    a = p.parse_args(argv)
    from . import key_authority, vault  # noqa: PLC0415
    from .anchor import AnchorError, current, enforced, status  # noqa: PLC0415
    try:
        if a.status:
            out = status()
            if enforced():
                out["streams"] = {s: current(s) for s in ("vault", key_authority.CLOSURE_STREAM)}
        elif a.init:
            out = vault.anchor_init()
        else:
            out = vault.accept_restore(a.actor, a.reason)
    except (AnchorError, vault.VaultError, ValueError) as e:
        print(json.dumps({"error": str(e)}), file=sys.stderr)
        return 2
    print(json.dumps(out, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
