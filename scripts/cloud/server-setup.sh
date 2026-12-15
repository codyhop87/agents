#!/bin/bash
# Runs ON the server, as root. Called by deploy.sh; safe to run again.
# Installs the agent and the dashboard (localhost only). Does NOT start paper runs:
# "deploy.sh switch" does that.
#   server-setup.sh <timezone>
set -euo pipefail
APP=/opt/polymarket-agents
TZ_NAME="${1:?timezone needed, e.g. America/New_York}"
cd "$APP"
export DEBIAN_FRONTEND=noninteractive

echo "Installing system packages..."
apt-get update -qq
apt-get install -y -qq python3 python3-venv python3-dev build-essential curl ufw >/dev/null
python3 -c 'import sys; v = sys.version_info[:2]; sys.exit(0 if (3, 11) <= v <= (3, 12) else f"Python {v[0]}.{v[1]} found, but 3.11 or 3.12 is needed. Use Ubuntu 24.04.")'

# Local time sets the run hours and when the daily limits reset
timedatectl set-timezone "$TZ_NAME"
ufw allow OpenSSH >/dev/null && ufw --force enable >/dev/null   # only SSH is reachable

id paper >/dev/null 2>&1 || useradd --system --home-dir "$APP" --shell /usr/sbin/nologin paper
mkdir -p logs
chown -R paper:paper "$APP"
[ ! -f .env ] || chmod 600 .env

echo "Installing Python packages (a few minutes the first time)..."
as_paper() { runuser -u paper -- env HOME="$APP" "$@"; }
[ -x .venv/bin/python ] || as_paper python3 -m venv .venv
as_paper .venv/bin/pip install -q --no-cache-dir --disable-pip-version-check -r requirements.txt

HOURS="$(sed -n 's/^HOURS="\(.*\)"$/\1/p' scripts/bash/schedule-paper-trading.sh)"   # same hours as the Mac
[ -n "$HOURS" ] || { echo "Could not read the run hours" >&2; exit 1; }

cat > /etc/systemd/system/polymarket-paper-trade.service <<UNIT
[Unit]
Description=Polymarket paper-trading run
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
User=paper
WorkingDirectory=$APP
Environment=HOME=$APP
ExecStart=/bin/bash $APP/scripts/bash/run-paper-trade.sh
TimeoutStartSec=30min
NoNewPrivileges=true
UNIT

cat > /etc/systemd/system/polymarket-paper-trade.timer <<UNIT
[Unit]
Description=Polymarket paper-trading schedule

[Timer]
OnCalendar=*-*-* ${HOURS// /,}:00:00
AccuracySec=1s

[Install]
WantedBy=timers.target
UNIT

cat > /etc/systemd/system/polymarket-dashboard.service <<UNIT
[Unit]
Description=Polymarket paper dashboard (localhost only)
After=network.target

[Service]
User=paper
WorkingDirectory=$APP
Environment=HOME=$APP PYTHONPATH=$APP
ExecStart=$APP/.venv/bin/python -m agents.application.dashboard
Restart=always
RestartSec=10
NoNewPrivileges=true

[Install]
WantedBy=multi-user.target
UNIT

systemctl daemon-reload
systemctl enable -q polymarket-dashboard.service
systemctl restart polymarket-dashboard.service
echo "Installed."
