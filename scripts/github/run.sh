#!/bin/bash
# One paper run on GitHub. state/ is a checkout of the private repo's data branch.
#   run.sh live   trade and save the history
#   run.sh test   same run on a copy; only a pass/fail report is uploaded
set -euo pipefail
cd "$(dirname "$0")/../.."
MODE="${1:?live or test}"
LOG="$(mktemp)"
export PAPER_TRADES_LOG=state/paper_trades.jsonl DECISIONS_LOG=state/decisions.jsonl
export GIT_AUTHOR_NAME=paper-agent GIT_AUTHOR_EMAIL=paper-agent@localhost
export GIT_COMMITTER_NAME=paper-agent GIT_COMMITTER_EMAIL=paper-agent@localhost
unset POLYGON_WALLET_PRIVATE_KEY
st() { git -C state "$@"; }
trade() { timeout 15m scripts/bash/run-paper-trade.sh 2>&1 | tee "$LOG"; }

prepare() {
  cp state/settings.env .env
  rm -f KILL; if [ -e state/KILL ]; then touch KILL; fi
}

if [ "$MODE" = test ]; then
  prepare
  before=$(wc -l < "$DECISIONS_LOG")
  result=fail
  if .venv/bin/python scripts/cloud/check.py > "$LOG.check" 2>&1 && trade; then
    # a run that could not work still exits 0, so look at what it recorded
    if tail -n "+$((before + 1))" "$DECISIONS_LOG" | tail -n 1 | grep -Eq '"status": "(filled|skipped|refused|sold|settled)"'; then result=pass; fi
  fi
  { echo "RESULT $result"; cat "$LOG.check"; tail -c 4000 "$LOG"; } > "$LOG.report"
  blob=$(git hash-object -w "$LOG.report")
  tree=$(printf '100644 blob %s\tresult.txt\n' "$blob" | git mktree)
  git push -qf origin "$(git commit-tree "$tree" -m "Test run: $result"):refs/heads/test-result"
  [ "$result" = pass ]
  exit
fi

# Claim the history, so the dashboard can't sell while this run is deciding
claimed=
for _ in 1 2 3 4 5; do
  st fetch -q origin data && st reset -q --hard FETCH_HEAD
  [ -e state/LIVE ] || { echo "Trading is not switched to GitHub."; exit 0; }
  date +%s > state/RUNNING
  scripts/github/due.sh window > state/LAST_WINDOW
  st add -A && st commit -q --allow-empty -m "Run started"
  if st push -q origin HEAD:data; then claimed=yes; break; fi
  sleep 3
done
[ -n "$claimed" ] || { echo "Could not claim the trade history" >&2; exit 1; }

save() {
  rm -f state/RUNNING
  # it broke, or ended on an error (those still exit 0), so let the next try have a go
  if [ "$status" != 0 ] || tail -n 1 "$DECISIONS_LOG" | grep -Eq '"status": "(error|gave_up)"'; then rm -f state/LAST_WINDOW; fi
  tail -c 20000 "$LOG" > state/last-run.log
  st add -A && st commit -q -m "Run finished"
  for _ in 1 2 3 4 5 6; do
    # only a halt/resume can have landed meanwhile; .gitattributes keeps both sides' log lines
    if st pull -q --rebase origin data && st push -q origin HEAD:data; then return 0; fi
    st rebase --abort 2>/dev/null || true
    sleep 5
  done
  echo "Could not save this run's history" >&2
  return 1
}
prepare
# A late start still searches the topic this window was meant to have
h=$((10#$(date +%H))); export PAPER_TOPIC_TS=$(( $(date +%s) - (h % 2) * 3600 - 10#$(date +%M) * 60 ))
status=0; trade || status=$?
save
exit "$status"
