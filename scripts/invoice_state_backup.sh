#!/bin/bash
# Daily backup of the invoice agent state (history.json, state.json) to /home/ami/backups/invoice-state/.
# Keeps the newest 30 copies of each. Waits for a running invoice agent (same lock) so it never copies mid-run.
# Cron: 47 3 * * * /home/ami/Ami/scripts/invoice_state_backup.sh
set -u
SRC=/home/ami/invoices/state; DST=/home/ami/backups/invoice-state; KEEP=30
mkdir -p "$DST"
exec 200>/tmp/invoice-agent.lock
flock -w 1800 200 || { echo "$(date '+%F %T') backup skipped: lock busy" >> "$DST/backup.log"; exit 0; }
D=$(date +%Y%m%d)
for f in history state; do
  [ -s "$SRC/$f.json" ] && cp -p "$SRC/$f.json" "$DST/$f.json.$D"
  ls -1t "$DST/$f.json."2* 2>/dev/null | tail -n +$((KEEP+1)) | xargs -r rm -f
done
