#!/bin/bash
# Should this try become a run? Exit 0 for yes. Windows are 2 hours long: 8-10 AM ... 10 PM-midnight.
#   due.sh schedule            yes if live and nothing has run in this window yet
#   due.sh workflow_dispatch   yes if live (someone pressed the button)
#   due.sh window              print the current window, e.g. 2026-12-16/4
set -euo pipefail
cd "$(dirname "$0")/../.."
read -r day hour <<< "${DUE_NOW:-$(date '+%Y-%m-%d %H')}"
hour=$((10#$hour)); window="$day/$((hour / 2))"
if [ "${1:-}" = window ]; then echo "$window"; exit 0; fi
[ -e state/LIVE ] || { echo "Trading is not switched to GitHub."; exit 1; }
[ "${1:-}" != workflow_dispatch ] || exit 0
[ "$hour" -ge 8 ] || { echo "Outside hours (8 AM to midnight)."; exit 1; }
if [ "$(cat state/LAST_WINDOW 2>/dev/null || true)" = "$window" ]; then echo "Already ran in this window."; exit 1; fi
echo "Run is due."
