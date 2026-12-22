"""Push the current Robinhood access token to the CMA vault, from outside the
cloud sandbox (which is not allowed to write vault credentials).

The committee's Bull/Bear/PM agents reach Robinhood through the vault
credential, which holds an access token only: the host is the sole refresher
because Robinhood refresh tokens are single use. This also clears any refresh
config the credential still carries, so the vault never refreshes on its own.

Run daily by run_reflection.sh. `--recreate` deletes and re-creates the credential
to drop a leftover refresh config (an update cannot remove it). Exits non-zero if the vault could not be updated
or the host token is already expired (pushing it would make things worse)."""
import sys
from datetime import datetime, timezone

from lab import (describe_vault_error, ensure_robinhood_credential,
                 get_or_create_vault, lab_env, recreate_robinhood_credential,
                 vault_token_status)


def _expired(iso: str) -> bool:
    try:
        when = datetime.fromisoformat(iso)
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return when <= datetime.now(timezone.utc)
    except ValueError:
        return False


def main(recreate: bool = False) -> int:
    exp = lab_env("ROBINHOOD_TOKEN_EXPIRES_AT")
    if exp and _expired(exp):
        print(f"[vault] host access token expired at {exp}; not pushing it. "
              "The cloud refresh step must run first.")
        return 1
    try:
        vault_id = get_or_create_vault()
        if recreate:
            recreate_robinhood_credential(vault_id)
        else:
            ensure_robinhood_credential(vault_id, force=True)
    except BaseException as e:  # noqa: BLE001 — ensure_ raises SystemExit when tokens are missing
        print(f"[vault] sync failed: {describe_vault_error(e)}")
        return 1
    status = vault_token_status() or {}
    print(f"[vault] synced; vault token expires {status.get('expires_at')}, "
          f"refresh config present: {status.get('has_refresh')}")
    return 0 if not status.get("has_refresh") else 1


if __name__ == "__main__":
    sys.exit(main(recreate="--recreate" in sys.argv))
