#!/usr/bin/env bash
# Start/stop the NetOps360 API or worker on the host (both need docker exec
# access to the lab, so neither runs in a container -- threat T8).
#   scripts/netops-ctl.sh start|stop|restart|status api|worker
# Env: PROFILE (default lab), ENV (default full), LISTEN (API; default 127.0.0.1:8000;
#      use 172.31.250.1:8000 so Prometheus/Alertmanager containers can reach it),
#      NETOPS360_ALLOW_FAULTS (worker; only for authorized fault-injection drills).
set -euo pipefail
cd "$(dirname "$0")/.."
ACTION="${1:-status}"
WHAT="${2:-}"
PROFILE="${PROFILE:-lab}"
ENV="${ENV:-full}"
LISTEN="${LISTEN:-127.0.0.1:8000}"
UV="${UV:-$(command -v uv || echo "$HOME/.local/bin/uv")}"
DIR=tmp/run
mkdir -p "$DIR"
case "$WHAT" in
  api)    CMD=(.venv/bin/netops api serve --listen "$LISTEN" --env "$ENV" --profile "$PROFILE") ;;
  worker) CMD=(.venv/bin/netops worker run --profile "$PROFILE") ;;
  *) echo "usage: $0 start|stop|restart|status api|worker" >&2; exit 2 ;;
esac
PIDFILE="$DIR/$WHAT.pid"
LOG="$DIR/$WHAT.log"
running() { [[ -f "$PIDFILE" ]] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; }

case "$ACTION" in
  start)
    if running; then echo "$WHAT already running (pid $(cat "$PIDFILE"))"; exit 0; fi
    "$UV" sync --locked --quiet
    nohup "${CMD[@]}" >>"$LOG" 2>&1 </dev/null &
    echo $! >"$PIDFILE"
    sleep 3
    if running; then echo "$WHAT started (pid $(cat "$PIDFILE"), profile $PROFILE, log $LOG)"
    else echo "$WHAT failed to start; see $LOG" >&2; tail -5 "$LOG" >&2; exit 1; fi
    ;;
  stop)
    if running; then
      pid="$(cat "$PIDFILE")"
      kill -TERM "$pid"
      # the worker finishes its current job before exiting (cooperative stop)
      for _ in $(seq 1 1200); do kill -0 "$pid" 2>/dev/null || break; sleep 0.5; done
      if kill -0 "$pid" 2>/dev/null; then echo "$WHAT did not stop (pid $pid)" >&2; exit 1; fi
      echo "$WHAT stopped (pid $pid)"
    else
      echo "$WHAT not running"
    fi
    rm -f "$PIDFILE"
    ;;
  restart) "$0" stop "$WHAT"; "$0" start "$WHAT" ;;
  status)
    if running; then echo "$WHAT running (pid $(cat "$PIDFILE"))"; else echo "$WHAT not running"; exit 1; fi
    ;;
  *) echo "usage: $0 start|stop|restart|status api|worker" >&2; exit 2 ;;
esac
