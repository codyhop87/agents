#!/bin/bash
# One paper-trading run (settle, exit rules, then at most one paper buy).
# Used by the launchd schedule (Mac) and the systemd timer (server); safe to run by hand.
set -euo pipefail
cd "$(dirname "$0")/../.."
unset POLYGON_WALLET_PRIVATE_KEY   # never trade with a wallet

if [ -e remote-state/LIVE ]; then
  echo "Not running: GitHub does the trading now (scripts/github/private-repo.sh back undoes that)."
  exit 1
fi

# A Mac often starts a run while waking, before Wi-Fi is back, and can doze off again
# mid-run. Keep it awake until this run ends.
if [ "$(uname)" = Darwin ] && [ -z "${PAPER_RUN_AWAKE:-}" ]; then
  PAPER_RUN_AWAKE=1 exec caffeinate -i "$0" "$@"
fi

echo "=== $(date '+%Y-%m-%d %H:%M:%S') paper run ==="
CHECK_URL="${NETWORK_CHECK_URL:-https://gamma-api.polymarket.com/markets?limit=1}"
WAIT="${NETWORK_WAIT_SECONDS:-300}"
SECONDS=0
until curl -s -o /dev/null --connect-timeout 5 --max-time 10 "$CHECK_URL"; do   # any HTTP reply counts
  if [ "$SECONDS" -ge "$WAIT" ]; then
    echo "Skipped: could not reach Polymarket within ${WAIT}s. Trying again at the next scheduled run."
    exit 0
  fi
  sleep 5
done
[ "$SECONDS" -lt 5 ] || echo "Waited ${SECONDS}s for the internet."
PYTHONPATH=. exec .venv/bin/python -W ignore agents/application/trade.py
