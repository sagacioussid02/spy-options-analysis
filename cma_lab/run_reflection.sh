#!/bin/bash
# Daily post-close reflection (--if-needed skips days with no new outcomes). Reads the trade journal, updates lessons.md, and (only with
# enough closed trades) records bounded risk suggestions for you to review.
# Disable: launchctl unload ~/Library/LaunchAgents/com.sidd.spy.reflection.plist
set -euo pipefail

REPO="/Users/siddharthshankar/workspace/spy"
cd "$REPO"
mkdir -p cma_lab/briefings
LOG="cma_lab/briefings/reflection-$(date +%Y-%m-%d).txt"
PYTHON="$REPO/.venv/bin/python"
if [[ "${SPY_NTFY_ENV_LOADED:-}" != "1" ]]; then
  exec "$PYTHON" "$REPO/cma_lab/launch_env.py" /bin/bash "$0" "$@"
fi

{
  # No check-stale here: trading runs in the cloud desk-briefing task now, not
  # in the Mac basket, so the Mac's run_health would always look stale.
  echo "===== reflection @ $(date '+%Y-%m-%d %H:%M:%S %Z') ====="
  # The cloud sandbox cannot write vault credentials, so the Mac pushes the
  # token the cloud run refreshed this morning. Never blocks reflection.
  "$PYTHON" cma_lab/sync_vault.py || echo "[vault] sync failed; see above"
  # Let the reflection agent open guarded self-improvement PRs (never merges;
  # see scripts/agent_guard.py). gh must use its keyring login, so drop any
  # stale token from the environment.
  unset GITHUB_TOKEN GH_TOKEN
  SPY_SELF_IMPROVE=1 "$PYTHON" cma_lab/reflect.py --if-needed
  echo
} >> "$LOG" 2>&1
