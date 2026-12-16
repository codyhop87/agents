#!/bin/bash
# Run the paper agent free on GitHub, from a PRIVATE repo. Run this ON YOUR MAC.
#   scripts/github/private-repo.sh setup    upload code, settings and a copy of the history (also updates)
#   scripts/github/private-repo.sh test     trial run on GitHub; saves no trades
#   scripts/github/private-repo.sh switch   stop the Mac's schedule, let GitHub trade
#   scripts/github/private-repo.sh status   latest activity on GitHub
#   scripts/github/private-repo.sh back     stop GitHub, let this Mac trade again
# First: create an empty private repo named paper-agent, and add OPENAI_API_KEY under
# Settings > Secrets and variables > Actions.
set -euo pipefail
cd "$(dirname "$0")/../.."
export GIT_TERMINAL_PROMPT=0
export GIT_AUTHOR_NAME=paper-agent GIT_AUTHOR_EMAIL=paper-agent@localhost
export GIT_COMMITTER_NAME=paper-agent GIT_COMMITTER_EMAIL=paper-agent@localhost
D=remote-state
OWNER="$(git remote get-url fork 2>/dev/null | sed -E 's|.*github\.com[:/]([^/]+)/.*|\1|' || true)"
URL="${PAPER_REPO_URL:-https://github.com/$OWNER/paper-agent.git}"
die() { echo "$*" >&2; exit 1; }
g() { git -C "$D" "$@"; }

must_be_private() {
  case "$URL" in https://github.com/*)
    # anonymous visitors get 404 for a private repo
    code="$(curl -s -o /dev/null -w '%{http_code}' "https://api.github.com/repos/$OWNER/paper-agent" || true)"
    [ "$code" != 200 ] || die "That repo is PUBLIC. Make it private first (Settings > General > Danger Zone)."
    [ "$code" = 404 ] || die "Could not confirm that the repo is private (HTTP $code). Nothing was uploaded."
  esac
  git ls-remote "$URL" >/dev/null 2>&1 || die "Can't open $URL
Check that the repo exists and that your GitHub token has access to it (Contents and Workflows: read and write)."
}
sync() { [ -d "$D/.git" ] || die "Run setup first."; g fetch -q origin data && g reset -q --hard FETCH_HEAD && g clean -qfd; }
upload() { g add -A; g diff --cached --quiet || g commit -q -m "$1"; g push -q origin HEAD:data; }
copy_history() {
  for f in paper_trades.jsonl decisions.jsonl; do if [ -f "$f" ]; then cp "$f" "$D/$f"; else : > "$D/$f"; fi; done
  rm -f "$D/KILL"; if [ -e KILL ]; then touch "$D/KILL"; fi
}
copy_settings() {  # limits and topics only: nothing named like a key ever leaves this Mac
  { grep -E '^[A-Z_]+=' .env || true; } | { grep -viE '^[^=]*(KEY|SECRET|TOKEN|PASS)|^(PAPER_TRADES_LOG|DECISIONS_LOG)=' || true; } > "$D/settings.env"
}

rollback() {
  trap - EXIT
  echo "The switch did not finish. Checking GitHub..." >&2
  if ! g fetch -q origin data; then
    die "GitHub can't be reached, so the Mac's schedule stays OFF to avoid two copies trading. Run 'switch' again when you're online."
  fi
  g reset -q --hard FETCH_HEAD && g clean -qfd
  if [ -e "$D/LIVE" ]; then echo "The switch did reach GitHub, which is now trading." >&2; exit 0; fi
  scripts/bash/schedule-paper-trading.sh install
  die "Undone: the Mac is still trading and GitHub is not."
}

case "${1:-}" in
setup)
  [ -f .env ] || die "No .env file here"
  must_be_private
  [ -z "$(git status --porcelain)" ] || echo "Note: uncommitted changes are not uploaded."
  echo "Uploading the code..."
  git push -q "$URL" HEAD:refs/heads/main
  if git ls-remote --exit-code "$URL" refs/heads/data >/dev/null; then
    [ -d "$D/.git" ] || git clone -q --branch data --single-branch "$URL" "$D"
    sync
  else
    [ ! -e "$D" ] || die "$D exists but GitHub has no data branch. Move $D away and try again."
    git init -q "$D" && g checkout -q -b data && g remote add origin "$URL"
    echo '*.jsonl merge=union' > "$D/.gitattributes"
  fi
  copy_settings
  [ -e "$D/LIVE" ] || copy_history
  upload "Settings"
  if [ -e "$D/LIVE" ]; then echo "Updated. GitHub uses this from the next run."
  else echo "Uploaded. The Mac is still trading. Next: scripts/github/private-repo.sh test"; fi
  ;;
test)
  must_be_private
  old="$(git ls-remote "$URL" refs/heads/test-result)"
  # a fresh commit each time, so pushing always starts a run
  git push -qf "$URL" "$(git commit-tree 'HEAD^{tree}' -p HEAD -m 'Test run'):refs/heads/test-run"
  echo "Trial run started on GitHub (usually 3 to 10 minutes)..."
  for _ in $(seq "${TEST_POLLS:-80}"); do
    sleep "${TEST_POLL_SECONDS:-15}"
    new="$(git ls-remote "$URL" refs/heads/test-result || true)"
    if [ -n "$new" ] && [ "$new" != "$old" ]; then
      git fetch -q "$URL" refs/heads/test-result
      git show FETCH_HEAD:result.txt | tail -n 40
      git show FETCH_HEAD:result.txt | head -n 1 | grep -q '^RESULT pass$' || die "The trial run FAILED. The Mac is still trading."
      echo "The trial run passed. Next: scripts/github/private-repo.sh switch"; exit 0
    fi
  done
  die "No result yet. Look at the repo's Actions tab on GitHub."
  ;;
switch)
  must_be_private
  sync
  [ ! -e "$D/LIVE" ] || die "GitHub is already trading."
  git fetch -q "$URL" refs/heads/test-result 2>/dev/null && git show FETCH_HEAD:result.txt | head -n 1 | grep -q '^RESULT pass$' \
    || die "Run the test first: scripts/github/private-repo.sh test"
  if pgrep -f agents/application/trade.py >/dev/null; then die "A paper run is in progress here. Try again in a few minutes."; fi
  trap rollback EXIT   # any early exit, including Control-C
  scripts/bash/schedule-paper-trading.sh uninstall
  copy_history; copy_settings
  touch "$D/LIVE"
  upload "GitHub takes over"
  trap - EXIT
  echo "Done: GitHub is trading (paper only) and this Mac can be off. The dashboard is still http://127.0.0.1:8765"
  ;;
status)
  sync
  if [ -e "$D/LIVE" ]; then echo "GitHub is trading."; else echo "The Mac is trading; GitHub is only set up."; fi
  g log -8 --date=format-local:'%a %b %d %I:%M %p' --format='%ad  %s'
  if [ -f "$D/last-run.log" ]; then echo "--- end of the last run"; tail -n 5 "$D/last-run.log"; fi
  ;;
back)
  sync
  [ -e "$D/LIVE" ] || die "GitHub isn't trading."
  [ ! -e "$D/RUNNING" ] || echo "Note: a run may be in progress on GitHub."
  if [ -e "$D/RUNNING" ] && [ $(($(date +%s) - $(cat "$D/RUNNING"))) -lt 2400 ]; then die "Try again in a few minutes."; fi
  rm -f "$D/LIVE" "$D/RUNNING"
  upload "The Mac takes over"
  keep="logs/before-back-$(date +%Y%m%d-%H%M%S)"; mkdir -p "$keep"
  for f in paper_trades.jsonl decisions.jsonl; do if [ -f "$f" ]; then mv "$f" "$keep/"; fi; cp "$D/$f" "$f"; done
  rm -f KILL; if [ -e "$D/KILL" ]; then touch KILL; fi
  scripts/bash/schedule-paper-trading.sh install
  echo "This Mac is trading again, with the full history. GitHub is not."
  ;;
*) sed -n '2,9s/^# \{0,1\}//p' "$0"; exit 2 ;;
esac
