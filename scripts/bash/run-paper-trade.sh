#!/bin/bash
# One paper-trading run (settle, exit rules, then at most one paper buy).
# Used by the launchd schedule; safe to run by hand.
set -euo pipefail
cd "$(dirname "$0")/../.."
unset POLYGON_WALLET_PRIVATE_KEY   # never trade with a wallet
echo "=== $(date '+%Y-%m-%d %H:%M:%S') paper run ==="
PYTHONPATH=. exec .venv/bin/python -W ignore agents/application/trade.py
