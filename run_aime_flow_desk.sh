#!/usr/bin/env bash
# run_aime_flow_desk.sh — cron wrapper for the AIME Flow Desk.
#   --digest : 30-min AInvest flow read  (cron: :00/:30 market hours)
#   --t0     : instant T0/T1 reaction (cron: every 5 min market hours)
# AInvest Data API key (no cookie, no AIME chat; DECISIONS R57). 9 calls paced at 3/min = about 3 min, so the timeout is 300 s.
set -uo pipefail

MODE="${1:---digest}"
SCRIPT="/home/itsju/05_AUTOMATION/scripts/aime_flow_desk.py"
LOG_DIR="/home/itsju/05_AUTOMATION/logs"
LOCK="/tmp/aime_flow_desk_${MODE#--}.lock"
mkdir -p "$LOG_DIR"
LOG="${LOG_DIR}/aime_flow_desk_$(date +%Y%m%d).log"

exec 9>"$LOCK"
flock -n 9 || { echo "[$(date -Is)] skip ${MODE}: still running" >>"$LOG"; exit 0; }

unset ANTHROPIC_API_KEY
echo "[$(date -Is)] aime_flow_desk ${MODE} start" >>"$LOG"
timeout 300 /usr/bin/python3 "$SCRIPT" "$MODE" --post >>"$LOG" 2>&1
RC=$?
echo "[$(date -Is)] aime_flow_desk ${MODE} exit=$RC" >>"$LOG"
exit "$RC"   # fail loud (script-standard #10, 2026-10-23): was always 0 (the echo's status), so hb-run never went red
