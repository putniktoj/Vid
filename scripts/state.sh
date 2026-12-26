#!/usr/bin/env bash
# Persists the SQLite DB between GitHub Actions runs in an encrypted file on the `state` branch.
set -e
if [ -z "$STATE_KEY" ]; then echo "STATE_KEY secret is missing - refusing to save/restore state"; exit 0; fi
case "$1" in
restore)
  git fetch origin state --depth=1 2>/dev/null || exit 0
  git show origin/state:state.enc > /tmp/state.enc 2>/dev/null || exit 0
  mkdir -p data
  openssl enc -d -aes-256-cbc -pbkdf2 -pass env:STATE_KEY -in /tmp/state.enc -out data/bot.db || rm -f data/bot.db
  ;;
save)
  [ -f data/bot.db ] || exit 0
  rm -f /tmp/snap.db
  python - <<'PY'
import sqlite3
s = sqlite3.connect("data/bot.db"); d = sqlite3.connect("/tmp/snap.db"); s.backup(d); d.close()
PY
  openssl enc -aes-256-cbc -pbkdf2 -salt -pass env:STATE_KEY -in /tmp/snap.db -out /tmp/state.enc
  rm -rf /tmp/st && mkdir /tmp/st && cp /tmp/state.enc /tmp/st/ && cd /tmp/st
  git init -q -b state
  git config user.name bot && git config user.email bot@users.noreply.github.com
  git add state.enc && git commit -qm "state $(date -u +%FT%TZ)"
  git push -qf "https://x-access-token:${GH_TOKEN}@github.com/${GITHUB_REPOSITORY}.git" state
  ;;
esac
