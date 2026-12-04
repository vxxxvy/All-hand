# Rollback anchor — operator runbook (ADR-0002)

Status: not enabled in production. Enabling it needs the owner's Vault/OpenBao (the same service as the key
authority, ADR-0001, or another one) and the owner's approval: it is a production setting change.

## 1. Anchor mount and identity (run by the authority's operator, not by the app)
```sh
vault secrets enable -path=agos-anchor -version=2 kv
vault write agos-anchor/config cas_required=true
cat > agos-anchor.hcl <<'HCL'
path "agos-anchor/data/*" { capabilities = ["create", "update", "read"] }
HCL
vault policy write agos-anchor agos-anchor.hcl
vault token create -policy=agos-anchor -no-default-policy -period=768h   # or AppRole; store as a file, 0600
```
Do not grant delete, destroy, undelete, metadata or config on this mount to the app. Keep the authority's
backups separate from the app's. Restoring the anchor together with the app defeats the protection.

## 2. App configuration
```
AGOS_ANCHOR=vault-kv
AGOS_KMS_ADDR=https://<authority>            # https required (http only for loopback)
AGOS_KMS_CACERT=/run/secrets/kms_ca.pem       # optional
AGOS_ANCHOR_MOUNT=agos-anchor
AGOS_ANCHOR_TOKEN_FILE=/run/secrets/agos_anchor.token
```
Then seal the existing vault right away (otherwise the first change does it):
`docker compose -p agos exec app python -m app.anchor --init vault`
In external key mode, issue the closure certificate again so that it is chained to the anchor:
`python -m app.key_migration --close-check --attest`.

## 3. When the app refuses with `vault_rollback` / `vault_fork` / `vault_unsealed`
Something put an older or foreign copy of `vault.json` in place. First investigate: which backup, and who restored
it. Do not "fix" the error by turning the anchor off.
- If the newer file still exists, put it back. It loads.
- If the restore is intended (the newer copy is lost), accept it explicitly, then revoke or rotate anything that was
  revoked after the backup date (it is back in the restored file):
  `python -m app.anchor --accept-restore vault --actor owner --reason "<what, when, why>"`
  The command prints a signed receipt. Keep it with the incident notes.

`legacy_closure_rollback`: an older closure certificate was put back. Run the inventory again
(`--close-check --attest`). Never copy a certificate between instances.

`*_anchor_unavailable`: the anchor service is unreachable. The app fails closed. Restore connectivity; nothing to
accept.
