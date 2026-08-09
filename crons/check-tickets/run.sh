#!/bin/bash
# Cron entrypoint. Cron runs with a minimal environment, so everything the
# script needs (a PATH that finds uv, Telegram secrets) is set up here.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$HERE"

# Covers uv from pacman (/usr/bin), the Astral installer (~/.local/bin) and
# Homebrew, so the same wrapper works on the Arch VPS and on macOS.
export PATH="${HOME:-/root}/.local/bin:/usr/local/bin:/usr/bin:/bin:/opt/homebrew/bin"

if [[ -f "$HERE/.env" ]]; then
  set -a
  # shellcheck disable=SC1091
  source "$HERE/.env"
  set +a
fi

mkdir -p "$HERE/logs"
LOG="$HERE/logs/check-tickets.log"

# Keep one rotation so an unattended cron job cannot fill the disk.
if [[ -f "$LOG" ]] && (( $(stat -c %s "$LOG" 2>/dev/null || stat -f %z "$LOG") > 1048576 )); then
  mv -f "$LOG" "$LOG.1"
fi

exec >>"$LOG" 2>&1

uv run --quiet "$HERE/check_tickets.py" "$@"
