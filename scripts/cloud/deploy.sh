#!/bin/bash
# Run the paper agent on an always-on Ubuntu 24.04 server. Run this ON YOUR MAC.
#   scripts/cloud/deploy.sh setup     root@SERVER_IP   install or update; the Mac keeps trading
#   scripts/cloud/deploy.sh switch    root@SERVER_IP   move trade history over, stop the Mac, start the server
#   scripts/cloud/deploy.sh dashboard root@SERVER_IP   open the server's dashboard privately
#   scripts/cloud/deploy.sh status    root@SERVER_IP   next run and latest log lines
#   scripts/cloud/deploy.sh backup    root@SERVER_IP   copy the server's trade history to this Mac
set -euo pipefail
cd "$(dirname "$0")/../.."
APP=/opt/polymarket-agents
TIMER=polymarket-paper-trade.timer
CMD="${1:-}"; HOST="${2:-}"
if [ -z "$CMD" ] || [ -z "$HOST" ] || [ "${HOST#-}" != "$HOST" ]; then sed -n '2,7s/^# \{0,1\}//p' "$0"; exit 2; fi

remote() { ssh -o ConnectTimeout=15 "$HOST" "$@"; }
check() { remote "cd $APP && sudo runuser -u paper -- .venv/bin/python scripts/cloud/check.py"; }
is_live() { remote "if sudo test -e $APP/.live; then echo live; else echo idle; fi"; }

rollback() {
  trap - EXIT
  echo "The switch failed. Undoing it..." >&2
  if remote "sudo systemctl disable --now $TIMER && sudo rm -f $APP/.live"; then
    scripts/bash/schedule-paper-trading.sh install
    scripts/bash/dashboard-service.sh install
    echo "The Mac is trading again and the server is not." >&2
  else
    echo "Could not reach the server, so the Mac's schedule stays OFF to avoid two copies trading." >&2
    echo "Check with: scripts/cloud/deploy.sh status $HOST" >&2
  fi
  exit 1
}

case "$CMD" in
setup)
  [ -f .env ] || { echo "No .env file here" >&2; exit 1; }
  [ -z "$(git status --porcelain)" ] || echo "Note: uncommitted changes are not sent."
  zone="$(readlink /etc/localtime | sed 's|.*/zoneinfo/||')"
  echo "Copying the code..."
  git archive HEAD | remote "sudo mkdir -p $APP && sudo tar -x -C $APP"
  echo "Copying .env (without any wallet key)..."
  grep -vi 'PRIVATE_KEY' .env | remote "sudo install -m 600 /dev/null $APP/.env && sudo tee $APP/.env >/dev/null"
  remote "sudo bash $APP/scripts/cloud/server-setup.sh '$zone'"
  echo "Checking connections from the server:"
  if check; then echo "Ready. Next: scripts/cloud/deploy.sh switch $HOST"
  else echo "Fix the failed checks before switching." >&2; exit 1; fi
  ;;
switch)
  if [ -e remote-state/LIVE ]; then echo "GitHub does the trading now; run scripts/github/private-repo.sh back first." >&2; exit 1; fi
  state="$(is_live)"
  [ "$state" = idle ] || { echo "The server is already the live copy; its history won't be overwritten." >&2; exit 1; }
  if [ -z "${SKIP_CHECK:-}" ]; then
    echo "Checking connections from the server:"
    check || { echo "Not switching. The Mac is still trading." >&2; exit 1; }
  fi
  if pgrep -f agents/application/trade.py >/dev/null; then echo "A paper run is in progress. Try again in a few minutes." >&2; exit 1; fi

  trap rollback EXIT   # any early exit, including Control-C
  echo "Stopping the Mac's schedule and dashboard..."
  scripts/bash/schedule-paper-trading.sh uninstall
  scripts/bash/dashboard-service.sh uninstall
  echo "Copying trade history..."
  for f in paper_trades.jsonl decisions.jsonl; do
    if [ -f "$f" ]; then remote "sudo tee $APP/$f >/dev/null" < "$f"; fi
  done
  if [ -e KILL ]; then remote "sudo touch $APP/KILL"; echo "Trading was halted here, so it stays halted there."; fi
  echo "Starting the server's schedule..."
  remote "sudo chown -R paper:paper $APP && sudo touch $APP/.live && sudo systemctl enable --now $TIMER"
  trap - EXIT
  echo "Done: the server is trading (paper only) and this Mac can be off."
  echo "See it with: scripts/cloud/deploy.sh dashboard $HOST"
  ;;
dashboard)
  echo "Opening http://127.0.0.1:8765. Keep this window open; press Control-C to disconnect."
  (sleep 4; open http://127.0.0.1:8765) &
  ssh -o ConnectTimeout=15 -o ExitOnForwardFailure=yes -N -L 8765:127.0.0.1:8765 "$HOST" \
    || { kill $! 2>/dev/null || true; echo "Disconnected. If port 8765 was in use, the Mac's own dashboard is still running (it stops when you switch)." >&2; }
  ;;
status)
  echo "Server copy: $(is_live)"
  remote "sudo systemctl list-timers --all --no-pager $TIMER; sudo journalctl -u polymarket-paper-trade.service -n 20 --no-pager"
  ;;
backup)
  dir="logs/server-backup-$(date +%Y%m%d-%H%M%S)"; mkdir -p "$dir"
  for f in paper_trades.jsonl decisions.jsonl; do remote "sudo cat $APP/$f" > "$dir/$f"; done
  echo "Saved to $dir"
  ;;
*) sed -n '2,7s/^# \{0,1\}//p' "$0"; exit 2 ;;
esac
