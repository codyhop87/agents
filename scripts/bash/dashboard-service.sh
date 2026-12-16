#!/bin/bash
# Run the dashboard (http://127.0.0.1:8765) as a login service: starts at login,
# restarts if it crashes, keeps running without a terminal.
#   scripts/bash/dashboard-service.sh install | uninstall | status | restart
set -euo pipefail
LABEL="local.polymarket-agents.dashboard"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
DOMAIN="gui/$(id -u)"

case "${1:-}" in
install)
  mkdir -p "$REPO/logs" "$HOME/Library/LaunchAgents"
  cat > "$PLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array>
    <string>$REPO/.venv/bin/python</string><string>-m</string><string>agents.application.dashboard</string>
  </array>
  <key>WorkingDirectory</key><string>$REPO</string>
  <key>EnvironmentVariables</key><dict><key>PYTHONPATH</key><string>$REPO</string></dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>StandardOutPath</key><string>$REPO/logs/dashboard.log</string>
  <key>StandardErrorPath</key><string>$REPO/logs/dashboard.log</string>
</dict></plist>
PLIST
  plutil -lint "$PLIST" >/dev/null
  launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
  # an old copy can take a few seconds to stop, and macOS refuses to start a second one
  for try in 1 2 3 4 5 6; do
    if launchctl bootstrap "$DOMAIN" "$PLIST" 2>/dev/null; then break; fi
    [ "$try" -lt 6 ] || { echo "macOS would not start the dashboard. Try again in a minute." >&2; exit 1; }
    sleep 2
  done
  echo "Dashboard service installed: http://127.0.0.1:8765  (log: $REPO/logs/dashboard.log)"
  ;;
restart)
  launchctl kickstart -k "$DOMAIN/$LABEL" && echo "Restarted."
  ;;
uninstall)
  launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
  rm -f "$PLIST"
  echo "Removed."
  ;;
status)
  launchctl print "$DOMAIN/$LABEL" 2>/dev/null | grep -E "^\s*(state|pid|last exit code) =" || echo "Not installed."
  ;;
*)
  echo "usage: $0 install|uninstall|status|restart" >&2; exit 2 ;;
esac
