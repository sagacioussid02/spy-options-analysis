"""Refresh the Robinhood token and sync the CMA vault credential.

Run at the start of each scheduled run (see run_basket.sh) so the hosted agents
always hold the current, un-rotated token pair. Only the owner host
(ROBINHOOD_REFRESH_OWNER=1) refreshes; elsewhere this is a no-op that exits 0.
Exits non-zero if the owner's refresh fails.
"""
import sys

from lab import is_refresh_owner, refresh_robinhood_token

if not is_refresh_owner():
    print("[refresh] not the token owner; skipping")
    sys.exit(0)
sys.exit(0 if refresh_robinhood_token() else 1)
