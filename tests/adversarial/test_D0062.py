"""D-0062: add_secret refused every new secret once an account held MAX_SECRETS (60) entries, counting the spent ones
(replaced, consumed, revoked, expired) that can never be used again and that nothing can delete (there is no secret
or account deletion). Every password rotation and every one-time code leaves one: after 60 of them the account refused
new secrets for good. Secrets sent over Telegram without a recognised site all go to the one "unsorted.agos" account,
and their message is deleted from Telegram before they are stored, so from then on each one was lost."""
import pytest

from app import accounts, vault
from tests.test_accounts import env  # noqa: F401


@pytest.mark.parametrize("kind", ["otp", "password"])
def test_spent_secrets_do_not_block_new_ones(env, kind):  # noqa: F811
    aid = ""
    for i in range(accounts.MAX_SECRETS):
        out = accounts.add_secret(accounts.UNSORTED, kind, f"value-{i:04d}-xyz", label="code" if kind == "otp" else "")
        aid = out["account"]["id"]
        if i == 0:
            first_vault = accounts._load()["accounts"][aid]["secrets"][0]["vault"]
        if kind == "otp":  # used once: consumed
            accounts.secret_value(aid, out["secret"]["n"], "login", "owner")
    # password: each new one replaced the previous one; otp: each was consumed. One live secret at most.
    live = [s for s in accounts._load()["accounts"][aid]["secrets"] if s["state"] in accounts.LIVE]
    assert len(live) <= 1
    out = accounts.add_secret(accounts.UNSORTED, kind, "the-new-one-9999", label="code" if kind == "otp" else "")
    assert out["secret"]["state"] in accounts.LIVE  # was AccountError("too_many_secrets"), forever
    assert accounts.secret_value(aid, out["secret"]["n"], "login", "owner") == "the-new-one-9999"
    secs = accounts._load()["accounts"][aid]["secrets"]
    assert len(secs) <= accounts.MAX_SECRETS and 1 not in {x["n"] for x in secs}  # the oldest spent one made room
    assert vault.read(first_vault, "server:accounts", "check") is None  # and its value is not kept in the vault


def test_live_secrets_are_still_capped(env):  # noqa: F811
    for i in range(accounts.MAX_SECRETS):
        accounts.add_secret(accounts.UNSORTED, "api_key", f"key-{i:04d}-xyz", label=f"k{i}")
    with pytest.raises(accounts.AccountError, match="too_many_secrets"):
        accounts.add_secret(accounts.UNSORTED, "api_key", "key-extra-xyz", label="extra")
