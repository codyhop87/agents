#!/bin/bash
# Install / remove a launchd job that runs a paper trade every 2 hours, 8:00-22:00.
#   scripts/bash/schedule-paper-trading.sh install
#   scripts/bash/schedule-paper-trading.sh uninstall
#   scripts/bash/schedule-paper-trading.sh status
set -euo pipefail
LABEL="local.polymarket-agents.paper-trade"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
HOURS="8 10 12 14 16 18 20 22"

case "${1:-}" in
install)
  if [ -e "$REPO/remote-state/LIVE" ]; then echo "GitHub does the trading now; run scripts/github/private-repo.sh back first." >&2; exit 1; fi
  mkdir -p "$REPO/logs" "$HOME/Library/LaunchAgents"
  chmod +x "$REPO/scripts/bash/run-paper-trade.sh"
  {
    echo '<?xml version="1.0" encoding="UTF-8"?>'
    echo '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">'
    echo '<plist version="1.0"><dict>'
    echo "  <key>Label</key><string>$LABEL</string>"
    echo "  <key>ProgramArguments</key><array><string>$REPO/scripts/bash/run-paper-trade.sh</string></array>"
    echo "  <key>WorkingDirectory</key><string>$REPO</string>"
    echo "  <key>StandardOutPath</key><string>$REPO/logs/paper-trade.log</string>"
    echo "  <key>StandardErrorPath</key><string>$REPO/logs/paper-trade.log</string>"
    echo '  <key>StartCalendarInterval</key><array>'
    for h in $HOURS; do echo "    <dict><key>Hour</key><integer>$h</integer><key>Minute</key><integer>0</integer></dict>"; done
    echo '  </array>'
    echo '</dict></plist>'
  } > "$PLIST"
  plutil -lint "$PLIST" >/dev/null
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  launchctl bootstrap "gui/$(id -u)" "$PLIST"
  echo "Installed: paper trade at ${HOURS// /:00, }:00. Log: $REPO/logs/paper-trade.log"
  ;;
uninstall)
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  rm -f "$PLIST"
  echo "Removed."
  ;;
status)
  launchctl print "gui/$(id -u)/$LABEL" 2>/dev/null | grep -E "state|last exit|runs" || echo "Not installed."
  ;;
*)
  echo "usage: $0 install|uninstall|status" >&2; exit 2 ;;
esac
