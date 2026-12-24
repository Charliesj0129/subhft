#!/usr/bin/env bash
# Scheduled historical ingest (cron, Asia/Taipei). One job per broker, each under its own flock so a slow run never
# overlaps the next and at most one Shioaji session of this tool is open (broker cap: 5 per person_id).
#   fubon-kbars    Fubon 1-min K, 60 req/min (tool uses 50), no traffic quota; same-day data from ~17:30, so run
#                  after 18:00. First the free TAIFEX daily option list (recent months), then continuous 1!/2!
#                  futures from 2017-06, then every TXO series that list shows traded (HIST_FUBON_OPTIONS_FROM=range
#                  goes back to the strike-range guess), within HIST_FUBON_MAX_CALLS.
#   shioaji-ticks  Shioaji ticks in a market-closed window only (weekday 05:10-07:50 / 13:50-14:50, weekend):
#                  one session, options first, then the futures backlog, budgeted against limit_bytes with a reserve.
# Suggested crontab (CRON_TZ=Asia/Taipei): 40 18 * * 1-5 fubon-kbars; 0 10 * * 6,0 fubon-kbars;
#   20 5 * * 1-5 shioaji-ticks; 0 14 * * 1-5 shioaji-ticks; 0 6 * * 6 shioaji-ticks; 0 6 * * 0 shioaji-ticks
set -euo pipefail
JOB="${1:?usage: run_scheduled.sh fubon-kbars|shioaji-ticks}"
WT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
ENV_FILE="${HIST_ENV_FILE:-/home/charlie/hft_platform/.env}"
PY="$WT/.venv/bin/python"
LOG_DIR="${HIST_LOG_DIR:-$HOME/hft_data/hist_ingest/logs}"
RESERVE_MB="${HIST_RESERVE_MB:-150}"
RESERVE_FRACTION="${HIST_RESERVE_FRACTION:-0.3}"
MAX_TICK_CALLS="${HIST_MAX_TICK_CALLS:-400}"
FUBON_MAX_CALLS="${HIST_FUBON_MAX_CALLS:-2400}"
FUBON_OPTIONS_FROM="${HIST_FUBON_OPTIONS_FROM:-listed}"
mkdir -p "$LOG_DIR"
LOG="$LOG_DIR/$JOB-$(date +%Y%m%d).log"
exec 9>"$LOG_DIR/.$JOB.lock"
flock -n 9 || { echo "$(date -Is) $JOB already running" >>"$LOG"; exit 0; }
cd "$WT"
[ -f "$HOME/.claude/bin/ck-env.sh" ] && . "$HOME/.claude/bin/ck-env.sh" 2>/dev/null
docker ps --format '{{.Names}}' 2>/dev/null | grep -qx clickhouse || { docker start clickhouse >/dev/null 2>&1 || true; }
"$PY" -m research.data_pipeline.hist_ingest.readiness --env-file "$ENV_FILE" >>"$LOG" 2>&1 || exit 1

ingest() {
  "$PY" -m research.data_pipeline.hist_ingest "$@" --env-file "$ENV_FILE" 2>&1 | sed -E '/Response Code|Info:/d' |
    tee -a "$LOG"
  return "${PIPESTATUS[0]}"
}

echo "$(date -Is) start $JOB" >>"$LOG"
case "$JOB" in
  fubon-kbars)
    ingest taifex-daily || echo "$(date -Is) taifex-daily failed, the option list may lag a day" >>"$LOG"
    ingest fubon-plan --max-calls "$FUBON_MAX_CALLS" --options-from "$FUBON_OPTIONS_FROM"
    ;;
  shioaji-ticks)
    if ingest ticks-plan --reserve-mb "$RESERVE_MB" --reserve-fraction "$RESERVE_FRACTION" \
      --max-calls "$MAX_TICK_CALLS"; then
      :
    else
      status=$?
      case "$status" in
        2) echo "$(date -Is) stop: market open or about to open" >>"$LOG"; exit 0 ;;
        3) echo "$(date -Is) stop: too many Shioaji connections open" >>"$LOG"; exit 0 ;;
        *) echo "$(date -Is) stop: ingest failed (exit $status)" >>"$LOG"; exit "$status" ;;
      esac
    fi
    ;;
  *) echo "unknown job $JOB" >&2; exit 2 ;;
esac
echo "$(date -Is) end $JOB" >>"$LOG"
