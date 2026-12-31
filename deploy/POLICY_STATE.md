# Tool policy state directory (`AGOS_POLICY_STATE_DIR`)

Audit 22, H-2 (ledger D-0093), directive 5 §1.2.

Each owner decision on the tool policy also writes a signed seal **outside the vault folder**. The seal lets the
app tell «the vault folder was deleted» apart from «fresh install». In production (unset `AGOS_ENV`, or `production`)
the directory is **required**, and there is no fallback to `~`: the image runs as uid 10001 with
`HOME=/nonexistent` (Dockerfile:39), so the old fallback was never writable.

`/ready` answers 503 in production in three cases:
- `AGOS_POLICY_STATE_DIR` is unset;
- it is not writable by uid 10001;
- it is inside `dirname(AGOS_VAULT_PATH)` or the tools folder.

## Compose (app service; separate volume, not under `data/vault`)

```yaml
services:
  app:
    environment:
      AGOS_POLICY_STATE_DIR: /policy-state
    volumes:
      - ./data/vault:/data/vault
      - ./data/policy-state:/policy-state   # separate from the vault folder
```

On the host, once:

```bash
cd /opt/agos-project
sudo install -d -m 700 -o 10001 -g 10001 data/policy-state
```

## First start after this change (owner, once per install)

```bash
sudo docker compose -p agos exec app python -m app.cli policy status
sudo docker compose -p agos exec app python -m app.cli policy init --force
```

Until the owner runs the init, every tool that is not `read` is forbidden. That includes admin tools such as the
Telegram setup. In production, `policy init` over «uninitialised» is refused without `--force`, and `--force` is
audited as `policy_init_forced`. Declaring a fresh install is never easier than deleting the folder.

## Limit (open)

Code running as the app's uid can delete this directory too, because it is the same uid. Production then falls to
«uninitialised», where everything but `read` is forbidden: a fail-closed outcome, but not a lasting protection. A
seal that no uid of the app can write needs a separate signer (D-0088, OT-2). That is not part of this change.
